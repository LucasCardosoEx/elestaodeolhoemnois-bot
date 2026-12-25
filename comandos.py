import asyncio
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from db import PADRAO_ATIVIDADES, PADRAO_FAMILIA, TIPOS, quem
from embeds import texto_family
from steam_api import LOJA, SteamError, extrair_appid, header_padrao

ADMIN = discord.Permissions(manage_guild=True)
ESCOLHA_TIPOS = [app_commands.Choice(name=v, value=k) for k, v in TIPOS.items()]
EMOJI = {"jogo_novo": "🛒", "jogando": "🎮", "conquista": "🏆", "screenshot": "📸", "wishlist": "⭐",
         "sessao": "⏱️", "promocao": "🔻"}


async def responder(it: discord.Interaction, texto=None, **kw):
    kw.setdefault("ephemeral", True)
    if it.response.is_done():
        await it.followup.send(texto, **kw)
    else:
        await it.response.send_message(texto, **kw)


class Comandos(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    familia = app_commands.Group(name="familia", description="Famílias Steam e seus canais",
                                 default_permissions=ADMIN, guild_only=True)
    steam = app_commands.Group(name="steam", description="Membros acompanhados pelo bot",
                               default_permissions=ADMIN, guild_only=True)
    config = app_commands.Group(name="config", description="Configurações do bot",
                                default_permissions=ADMIN, guild_only=True)
    familyshare = app_commands.Group(name="familyshare", description="Compartilhamento em família de um jogo",
                                     guild_only=True)
    jogos = app_commands.Group(name="jogos", description="Quem está jogando, resumo da semana e promoções",
                               guild_only=True)

    async def ac_familia(self, it: discord.Interaction, atual: str):
        return [app_commands.Choice(name=f["nome"], value=f["nome"])
                for f in self.db.familias() if atual.lower() in f["nome"].lower()][:25]

    # ======================= /familia =======================
    @familia.command(name="criar", description="Cria uma família e liga ao canal dela")
    @app_commands.describe(nome="Ex.: Família 1", canal="Canal onde a família recebe os avisos")
    async def familia_criar(self, it, nome: str, canal: discord.TextChannel):
        try:
            self.db.criar_familia(nome.strip(), canal.id)
        except sqlite3.IntegrityError:
            return await responder(it, f"Já existe uma família chamada **{nome}**.")
        await responder(it, f"✅ Família **{nome}** criada. Avisos vão em {canal.mention}.")

    @familia.command(name="canal", description="Troca o canal de uma família")
    @app_commands.autocomplete(nome=ac_familia)
    async def familia_canal(self, it, nome: str, canal: discord.TextChannel):
        if not self.db.editar_familia(nome, canal.id):
            return await responder(it, "Família não encontrada.")
        await responder(it, f"✅ **{nome}** agora avisa em {canal.mention}.")

    @familia.command(name="remover", description="Apaga uma família (os membros ficam sem família)")
    @app_commands.autocomplete(nome=ac_familia)
    async def familia_remover(self, it, nome: str):
        if not self.db.remover_familia(nome):
            return await responder(it, "Família não encontrada.")
        await responder(it, f"🗑️ Família **{nome}** removida.")

    @familia.command(name="listar", description="Mostra as famílias e quem está em cada uma")
    async def familia_listar(self, it):
        usuarios = self.db.usuarios()
        e = discord.Embed(title="👨‍👩‍👧 Famílias Steam", color=0x1B9AF5)
        for f in self.db.familias():
            membros = [quem(u) for u in usuarios if u["familia_id"] == f["id"]]
            e.add_field(name=f["nome"], value=f"Canal: <#{f['canal_id']}>\n" + (", ".join(membros) or "*sem membros*"),
                        inline=False)
        sem = [quem(u) for u in usuarios if u["familia_id"] is None]
        if sem:
            e.add_field(name="Sem família", value=", ".join(sem), inline=False)
        if not e.fields:
            e.description = "Nenhuma família ainda. Use `/familia criar`."
        await responder(it, embed=e)

    # ======================= /steam =======================
    def _nome_exibicao(self, u, guild=None) -> str:
        if u["discord_id"]:
            m = guild.get_member(u["discord_id"]) if guild else None
            nome = m.display_name if m else (u["nome"] or f"Discord {u['discord_id']}")
        else:
            nome = u["nome"] or "?"
        # Sempre mostra a conta Steam junto, pra diferenciar quem tem mais de uma
        persona = self.bot.tracker.perfis.get(u["steamid"], {}).get("nome") or f"Steam …{u['steamid'][-4:]}"
        return f"{nome} ({persona})"

    async def ac_pessoa(self, it: discord.Interaction, atual: str):
        opcoes = []
        for u in self.db.usuarios():
            nome = self._nome_exibicao(u, it.guild)
            if atual.lower() in nome.lower():
                opcoes.append(app_commands.Choice(name=nome[:100], value=u["steamid"]))
        return opcoes[:25]

    @steam.command(name="registrar", description="Começa a acompanhar a Steam de alguém (com ou sem Discord)")
    @app_commands.describe(perfil="Link do perfil Steam, SteamID64 ou nome personalizado",
                           membro="Membro do Discord (se a pessoa estiver no servidor)",
                           nome="Nome pra mostrar (pra quem não está no Discord)",
                           familia="Família Steam dela (opcional)")
    @app_commands.autocomplete(familia=ac_familia)
    async def steam_registrar(self, it, perfil: str, membro: discord.Member | None = None,
                              nome: str | None = None, familia: str | None = None):
        if not membro and not nome:
            return await responder(it, "Informe o `membro` do Discord ou um `nome`.")
        await it.response.defer(ephemeral=True)
        fam = None
        if familia:
            fam = self.db.familia(familia)
            if not fam:
                return await responder(it, "Família não encontrada. Crie com `/familia criar`.")
        try:
            steamid = await self.bot.steam.resolver_perfil(perfil)
            jogadores = await self.bot.steam.resumos([steamid]) if steamid else []
        except SteamError as e:
            return await responder(it, f"A Steam não respondeu ({e}). Tenta de novo daqui a pouco.")
        if not jogadores:
            return await responder(it, "Não achei esse perfil na Steam.")

        # Cada conta Steam é um registro; a mesma pessoa pode ter várias contas.
        # Registrar de novo uma conta já cadastrada só atualiza dono/nome/família.
        existente = self.db.usuario_por_steam(steamid)
        if existente and membro and existente["discord_id"] not in (None, membro.id):
            return await responder(it, f"Essa conta Steam já está registrada para <@{existente['discord_id']}>.")
        nome_final = nome or (existente["nome"] if existente else None) or (membro.display_name if membro else None)
        self.db.salvar_usuario(existente["id"] if existente else None, membro.id if membro else None,
                               nome_final, steamid, fam["id"] if fam else None)
        outras = [c for c in (self.db.contas_do_discord(membro.id) if membro else []) if c["steamid"] != steamid]

        p = jogadores[0]
        avisos = []
        if p.get("communityvisibilitystate") != 3:
            avisos.append("⚠️ O perfil não está público; quase nada vai aparecer.")
        else:
            try:
                if await self.bot.steam.jogos(steamid) is None:
                    avisos.append("⚠️ **Detalhes de jogos** estão privados: sem jogos novos e conquistas. "
                                  "Em Steam → Editar perfil → Privacidade, deixe *Detalhes de jogos* como Público.")
            except SteamError:
                pass
        u = self.db.usuario_por_steam(steamid)
        asyncio.create_task(self.bot.tracker.checar_usuario(u))  # primeira leitura, sem anunciar
        await responder(
            it,
            f"✅ {quem(u)} → **{p.get('personaname')}** ({p.get('profileurl')})\n"
            f"Família: **{fam['nome'] if fam else 'nenhuma'}**\n"
            + (f"Essa pessoa agora tem {len(outras) + 1} contas Steam registradas.\n" if outras else "")
            + "\n".join(avisos),
        )

    @steam.command(name="familia", description="Muda a família de alguém registrado")
    @app_commands.autocomplete(pessoa=ac_pessoa, familia=ac_familia)
    async def steam_familia(self, it, pessoa: str, familia: str | None = None):
        fam = self.db.familia(familia) if familia else None
        if familia and not fam:
            return await responder(it, "Família não encontrada.")
        if not self.db.mover(pessoa, fam["id"] if fam else None):
            return await responder(it, "Pessoa não encontrada. Escolha da lista.")
        u = self.db.usuario_por_steam(pessoa)
        await responder(it, f"✅ {quem(u)} agora está em **{fam['nome'] if fam else 'nenhuma família'}**.")

    @steam.command(name="remover", description="Para de acompanhar alguém")
    @app_commands.autocomplete(pessoa=ac_pessoa)
    async def steam_remover(self, it, pessoa: str):
        u = self.db.usuario_por_steam(pessoa)
        if not u or not self.db.remover_usuario(pessoa):
            return await responder(it, "Pessoa não encontrada. Escolha da lista.")
        await responder(it, f"🗑️ {quem(u)} removido(a).")

    @steam.command(name="listar", description="Pessoas registradas e situação de cada uma")
    async def steam_listar(self, it):
        usuarios = self.db.usuarios()
        if not usuarios:
            return await responder(it, "Ninguém registrado ainda. Use `/steam registrar`.")
        tr = self.bot.tracker
        linhas = []
        for u in usuarios:
            p = tr.perfis.get(u["steamid"], {})
            steam_nome = f"[{p['nome']}]({p.get('url', '')})" if p.get("nome") else f"`{u['steamid']}`"
            situacao = tr.erros.get(u["steamid"], "ok")
            linhas.append(f"{quem(u)} · {steam_nome} · {u['familia_nome'] or 'sem família'} · {situacao}")
        e = discord.Embed(title="🎮 Pessoas acompanhadas", description="\n".join(linhas)[:4000], color=0x1B9AF5)
        if tr.ultima_atividade:
            e.set_footer(text="Última checagem completa")
            e.timestamp = datetime.fromtimestamp(tr.ultima_atividade, tz=timezone.utc)
        await responder(it, embed=e, ephemeral=False)
    @steam.command(name="checar-agora", description="Força uma checagem de tudo agora")
    async def steam_checar(self, it):
        await it.response.defer(ephemeral=True)
        await self.bot.tracker.checar_presenca()
        await self.bot.tracker.checar_atividades()
        erros = self.bot.tracker.erros
        extra = "\n".join(f"• `{s}`: {m}" for s, m in erros.items())
        await responder(it, "✅ Checagem feita." + (f"\nProblemas:\n{extra}" if extra else ""))

    # ======================= /config =======================
    @config.command(name="canal-atividades", description="Canal que recebe TODAS as atividades")
    async def config_canal(self, it, canal: discord.TextChannel):
        self.db.set_config("canal_atividades", canal.id)
        await responder(it, f"✅ Atividades vão em {canal.mention}.")

    @config.command(name="canal-strava", description="Canal que recebe as atividades do Strava")
    async def config_canal_strava(self, it, canal: discord.TextChannel):
        self.db.set_config("canal_strava", canal.id)
        await responder(it, f"✅ Atividades do Strava vão em {canal.mention}.")

    @config.command(name="eventos", description="Liga/desliga um tipo de aviso no canal de atividades ou nas famílias")
    @app_commands.describe(destino="Onde", tipo="Tipo de atividade", ativo="Ligado?")
    @app_commands.choices(destino=[app_commands.Choice(name="Canal de atividades", value="atividades"),
                                   app_commands.Choice(name="Canais das famílias", value="familia")],
                          tipo=ESCOLHA_TIPOS)
    async def config_eventos(self, it, destino: app_commands.Choice[str], tipo: app_commands.Choice[str], ativo: bool):
        chave = f"eventos_{destino.value}"
        atual = set(self.db.get_config(chave, PADRAO_ATIVIDADES if destino.value == "atividades" else PADRAO_FAMILIA))
        (atual.add if ativo else atual.discard)(tipo.value)
        self.db.set_config(chave, sorted(atual))
        await responder(it, f"✅ {tipo.name} {'ligado' if ativo else 'desligado'} em: {destino.name}.")

    @config.command(name="ver", description="Mostra as configurações atuais")
    async def config_ver(self, it):
        canal = self.db.get_config("canal_atividades")
        ativ = self.db.get_config("eventos_atividades", PADRAO_ATIVIDADES)
        fam = self.db.get_config("eventos_familia", PADRAO_FAMILIA)
        linha = lambda lst: "\n".join(f"{'✅' if k in lst else '⬜'} {v}" for k, v in TIPOS.items())
        e = discord.Embed(title="⚙️ Configurações", color=0x5865F2)
        e.add_field(name="Canal de atividades", value=f"<#{canal}>" if canal else "*não definido*", inline=False)
        e.add_field(name="No canal de atividades", value=linha(ativ))
        e.add_field(name="Nos canais das famílias*", value=linha(fam))
        e.set_footer(text="* só quando o jogo tem Family Share")
        await responder(it, embed=e)

    @config.command(name="backup", description="Manda o banco de dados do bot (só pra você)")
    async def config_backup(self, it):
        caminho = os.path.join(tempfile.gettempdir(), f"backup-{int(time.time())}.db")
        self.db.backup(caminho)
        await responder(it, "📦 Backup do banco:", file=discord.File(caminho, filename="bot.db"))
        os.remove(caminho)

    # ======================= /familyshare =======================
    async def _achar_appid(self, texto):
        appid = extrair_appid(texto)
        if appid:
            return appid
        try:
            return await self.bot.steam.buscar_jogo(texto)
        except SteamError:
            return None

    @familyshare.command(name="checar", description="Vê se um jogo tem compartilhamento em família")
    @app_commands.describe(jogo="Nome, link da loja ou appid")
    async def fs_checar(self, it, jogo: str):
        await it.response.defer(ephemeral=False)
        appid = await self._achar_appid(jogo)
        if not appid:
            return await responder(it, "Não achei esse jogo na loja.")
        tr = self.bot.tracker
        app = await tr.info_jogo(appid, forcar=True)
        e = discord.Embed(title=app["nome"] or f"App {appid}", url=f"{LOJA}/app/{appid}", color=0x1B9AF5,
                          description=texto_family(tr.family_efetivo(app), app["override"] is not None))
        e.set_image(url=app["header"] or header_padrao(appid))
        if app["preco"]:
            e.add_field(name="💰 Preço", value=app["preco"])
        await responder(it, embed=e, ephemeral=False)

    @familyshare.command(name="quem-tem", description="Quem das famílias já tem um jogo")
    @app_commands.describe(jogo="Nome, link da loja ou appid")
    async def fs_quem_tem(self, it, jogo: str):
        await it.response.defer(ephemeral=False)
        appid = await self._achar_appid(jogo)
        if not appid:
            return await responder(it, "Não achei esse jogo na loja.", ephemeral=False)
        tr = self.bot.tracker
        app = await tr.info_jogo(appid)
        donos = self.db.donos(appid)
        e = discord.Embed(title=app["nome"] or f"App {appid}", url=f"{LOJA}/app/{appid}", color=0x1B9AF5,
                          description=texto_family(tr.family_efetivo(app), app["override"] is not None))
        e.set_thumbnail(url=app["header"] or header_padrao(appid))
        if not donos:
            e.add_field(name="Quem tem", value="Ninguém registrado tem esse jogo.", inline=False)
        else:
            grupos: dict = {}
            for d in donos:
                chave = d["familia_nome"] or "Sem família"
                if quem(d) not in grupos.setdefault(chave, []):
                    grupos[chave].append(quem(d))
            for familia_nome, pessoas in grupos.items():
                titulo = familia_nome if familia_nome == "Sem família" else f"Família {familia_nome}"
                e.add_field(name=titulo, value=", ".join(pessoas)[:1024], inline=False)
        e.set_footer(text="Com base na última leitura das bibliotecas pelo bot")
        await responder(it, embed=e, ephemeral=False)

    @familyshare.command(name="definir", description="Corrige na mão se um jogo tem family share (admins)")
    @app_commands.describe(jogo="Nome, link da loja ou appid")
    @app_commands.choices(valor=[app_commands.Choice(name="Tem family share", value="sim"),
                                 app_commands.Choice(name="Não tem", value="nao"),
                                 app_commands.Choice(name="Automático (usar a loja)", value="auto")])
    async def fs_definir(self, it, jogo: str, valor: app_commands.Choice[str]):
        if not it.user.guild_permissions.manage_guild:
            return await responder(it, "Só quem gerencia o servidor pode fazer isso.")
        await it.response.defer(ephemeral=True)
        appid = await self._achar_appid(jogo)
        if not appid:
            return await responder(it, "Não achei esse jogo na loja.")
        self.db.set_override(appid, {"sim": 1, "nao": 0, "auto": None}[valor.value])
        app = await self.bot.tracker.info_jogo(appid)
        await responder(it, f"✅ **{app['nome'] or appid}**: {valor.name}.")

    # ======================= /historico =======================
    @app_commands.command(name="historico", description="Últimas atividades registradas")
    @app_commands.guild_only()
    @app_commands.choices(tipo=ESCOLHA_TIPOS)
    @app_commands.autocomplete(pessoa=ac_pessoa)
    async def historico(self, it, pessoa: str | None = None,
                        tipo: app_commands.Choice[str] | None = None,
                        quantidade: app_commands.Range[int, 1, 25] = 10):
        eventos = self.db.historico(pessoa, tipo.value if tipo else None, quantidade)
        if not eventos:
            return await responder(it, "Nada registrado ainda.")
        pessoas = {u["steamid"]: quem(u) for u in self.db.usuarios()}
        linhas = []
        for ev in eventos:
            fam = {1: " · ✅ FS", 0: " · ❌ FS"}.get(ev["family"], "")
            jogo = f"[{ev['jogo']}]({ev['url']})" if ev["url"] else ev["jogo"]
            autor = pessoas.get(ev["steamid"]) or (f"<@{ev['discord_id']}>" if ev["discord_id"] else "alguém")
            linhas.append(f"<t:{ev['quando']}:R> {EMOJI.get(ev['tipo'], '•')} {autor} "
                          f"· {jogo} · {ev['detalhe']}{fam}")
        e = discord.Embed(title="📜 Histórico de atividades", description="\n".join(linhas)[:4000], color=0x5865F2)
        await responder(it, embed=e)

    # ======================= /jogos =======================
    @jogos.command(name="jogando", description="Quem está jogando agora")
    async def jogos_jogando(self, it):
        linhas = self.bot.tracker.jogando_agora()
        if not linhas:
            return await responder(it, "Ninguém jogando agora.", ephemeral=False)
        e = discord.Embed(title="🎮 Jogando agora", description="\n".join(linhas)[:4000], color=0x1B9AF5)
        await responder(it, embed=e, ephemeral=False)

    @jogos.command(name="resumo", description="Resumo da semana: horas jogadas, conquistas e compras")
    @app_commands.choices(semana=[app_commands.Choice(name="Esta semana", value="atual"),
                                  app_commands.Choice(name="Semana passada", value="passada")])
    async def jogos_resumo(self, it, semana: app_commands.Choice[str] | None = None):
        from tracker import hoje_br
        hoje = hoje_br()
        inicio = hoje - timedelta(days=hoje.weekday())
        if semana and semana.value == "passada":
            inicio -= timedelta(days=7)
        e = self.bot.tracker.montar_resumo(inicio)
        if e is None:
            return await responder(it, "Nada registrado nessa semana ainda.", ephemeral=False)
        await responder(it, embed=e, ephemeral=False)

    @jogos.command(name="promocoes", description="Jogos das listas de desejos que estão em promoção agora")
    async def jogos_promocoes(self, it):
        await it.response.defer(ephemeral=False)
        tr = self.bot.tracker
        mapa, promo = await tr.promocoes_atuais()
        if not promo:
            return await responder(it, "Nenhum jogo das listas de desejos em promoção agora.", ephemeral=False)
        ordem = sorted(promo, key=lambda a: promo[a]["discount_percent"], reverse=True)
        itens = [(await tr._item_promocao(a, promo[a], mapa[a]))[0] for a in ordem]
        from embeds import layout_lote
        for i in range(0, len(itens), 10):
            titulo = (f"### 🔻 Promoções nas listas de desejos\n{len(itens)} jogo{'s' if len(itens) > 1 else ''}"
                      if i == 0 else "### 🔻 Promoções, continuação")
            view = layout_lote(titulo, itens[i:i + 10], 0xE74C3C, "Atividades Steam")
            await it.followup.send(view=view, allowed_mentions=discord.AllowedMentions.none())
