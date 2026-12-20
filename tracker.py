import asyncio
import io
import logging
import os
import time

import discord

from db import PADRAO_ATIVIDADES, PADRAO_FAMILIA, quem
from embeds import CORES, Evento, montar_embeds
from steam_api import COMUNIDADE, LOJA, SteamError, header_padrao, tem_family_share

log = logging.getLogger("tracker")

INTERVALO_PRESENCA = int(os.getenv("INTERVALO_PRESENCA", "120"))       # segundos
INTERVALO_ATIVIDADES = int(os.getenv("INTERVALO_ATIVIDADES", "600"))   # segundos
COOLDOWN_JOGANDO = int(os.getenv("COOLDOWN_JOGANDO", "3600"))          # não repete "começou a jogar" o mesmo jogo antes disso
CACHE_LOJA = 7 * 86400
CHECA_FAMILY = {"jogo_novo", "wishlist"}
LIMITE_UPLOAD_MB = int(os.getenv("LIMITE_UPLOAD_MB", "8"))  # margem abaixo dos 10 MB do Discord (servidor sem boost)

POR_MENSAGEM = 10  # passou disso (jogos, conquistas, prints), abre uma mensagem de continuação


class Tracker:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.steam = bot.steam
        self.perfis: dict[str, dict] = {}
        self.schemas: dict[int, dict] = {}
        self.erros: dict[str, str] = {}
        self.ultima_presenca = None
        self.ultima_atividade = None
        self._lock = asyncio.Lock()

    def iniciar(self):
        asyncio.create_task(self._loop(self.checar_presenca, INTERVALO_PRESENCA))
        asyncio.create_task(self._loop(self.checar_atividades, INTERVALO_ATIVIDADES))

    async def _loop(self, func, intervalo):
        await self.bot.wait_until_ready()
        await asyncio.sleep(5)
        while not self.bot.is_closed():
            try:
                await func()
            except Exception:
                log.exception("erro em %s", func.__name__)
            await asyncio.sleep(intervalo)

    # ================= perfis =================
    async def atualizar_perfis(self, steamids=None):
        ids = steamids or [u["steamid"] for u in self.db.usuarios()]
        jogadores = []
        for i in range(0, len(ids), 100):
            jogadores += await self.steam.resumos(ids[i:i + 100])
        for p in jogadores:
            self.perfis[p["steamid"]] = {
                "nome": p.get("personaname", "?"),
                "avatar": p.get("avatarfull"),
                "url": p.get("profileurl"),
                "publico": p.get("communityvisibilitystate") == 3,
            }
        return jogadores

    # ================= "começou a jogar" =================
    async def checar_presenca(self):
        usuarios = {u["steamid"]: u for u in self.db.usuarios()}
        if not usuarios:
            return
        agora = int(time.time())
        for p in await self.atualizar_perfis(list(usuarios)):
            u = usuarios.get(p["steamid"])
            if not u:
                continue
            sid = u["steamid"]
            gid = p.get("gameid")
            anterior = self.db.get_estado(sid, "jogando")  # None = primeira checagem (não anuncia)
            if gid and anterior is not None and gid != anterior:
                ultimo = self.db.get_estado(sid, f"visto_jogando:{gid}", 0)
                if agora - ultimo > COOLDOWN_JOGANDO:
                    appid = int(gid) if int(gid) < 2 ** 32 else None  # ids gigantes = jogo fora da Steam
                    nome = p.get("gameextrainfo") or f"App {gid}"
                    await self.publicar(Evento(
                        tipo="jogando", steamid=sid, discord_id=u["discord_id"], appid=appid, jogo=nome,
                        titulo="🎮 {persona} começou a jogar {jogo}",
                        descricao=f"{quem(u)} está jogando agora.",
                        detalhe="começou a jogar",
                    ))
            if gid:
                self.db.set_estado(sid, f"visto_jogando:{gid}", agora)
            self.db.set_estado(sid, "jogando", gid or "")
        self.ultima_presenca = agora

    # ================= jogos novos, conquistas, prints, wishlist =================
    async def checar_atividades(self):
        async with self._lock:
            for u in self.db.usuarios():
                await self.checar_usuario(u)
                await asyncio.sleep(1)
            self.ultima_atividade = int(time.time())

    async def checar_usuario(self, u):
        sid = u["steamid"]
        if sid not in self.perfis:
            try:
                await self.atualizar_perfis([sid])
            except SteamError:
                pass
        problemas = []
        try:
            jogos = await self.steam.jogos(sid)
            if jogos is None:
                problemas.append("biblioteca privada (sem jogos novos/conquistas)")
            else:
                await self._jogos_novos(u, jogos)
                await self._conquistas(u, jogos)
        except SteamError as e:
            problemas.append(f"biblioteca: {e}")
        for nome, func in (("prints", self._prints), ("wishlist", self._wishlist)):
            try:
                await func(u)
            except SteamError as e:
                problemas.append(f"{nome}: {e}")
        if problemas:
            self.erros[sid] = "; ".join(problemas)
        else:
            self.erros.pop(sid, None)

    def _primeira_vez(self, sid, tipo, chaves) -> bool:
        """Na primeira checagem só guarda o que já existe, sem anunciar nada."""
        if self.db.get_estado(sid, f"base:{tipo}"):
            return False
        self.db.add_vistos(sid, tipo, chaves)
        self.db.set_estado(sid, f"base:{tipo}", 1)
        return True

    async def _jogos_novos(self, u, jogos):
        sid = u["steamid"]
        por_id = {str(g["appid"]): g for g in jogos}
        if self._primeira_vez(sid, "jogo", por_id):
            return
        vistos = self.db.vistos(sid, "jogo")
        novos = [g for a, g in por_id.items() if a not in vistos]
        if not novos:
            return
        self.db.add_vistos(sid, "jogo", [g["appid"] for g in novos])
        if len(novos) > 1:
            return await self._publicar_lote(u, "jogo_novo", [(g["appid"], g.get("name")) for g in novos])
        g = novos[0]
        await self.publicar(Evento(
            tipo="jogo_novo", steamid=sid, discord_id=u["discord_id"], appid=g["appid"],
            jogo=g.get("name", f"App {g['appid']}"),
            titulo="🛒 {persona} adicionou {jogo} à biblioteca",
            descricao=f"Novo jogo na biblioteca de {quem(u)}.",
            detalhe="jogo novo",
            conteudo_familia="👨‍👩‍👧 Jogo novo disponível pra família!",
        ))

    async def _conquistas(self, u, jogos):
        sid = u["steamid"]
        tempo = {str(g["appid"]): g.get("playtime_forever", 0) for g in jogos}
        nomes = {str(g["appid"]): g.get("name") for g in jogos}
        anterior = self.db.get_estado(sid, "playtime")
        self.db.set_estado(sid, "playtime", tempo)
        if anterior is None:
            return
        candidatos = [a for a, m in tempo.items() if m != anterior.get(a)]
        jogando = self.db.get_estado(sid, "jogando")
        if jogando and jogando in tempo and jogando not in candidatos:
            candidatos.append(jogando)
        for appid in candidatos[:15]:
            await self._conquistas_jogo(u, int(appid), nomes.get(appid) or f"App {appid}")

    async def _conquistas_jogo(self, u, appid, nome_jogo):
        sid = u["steamid"]
        lista = await self.steam.conquistas_jogador(sid, appid)
        if not lista:
            return
        feitas = [a for a in lista if a.get("achieved") == 1]
        vistos = self.db.vistos(sid, "conquista", prefixo=f"{appid}:")
        novas = [
            a for a in feitas
            if f"{appid}:{a['apiname']}" not in vistos and a.get("unlocktime", 0) >= u["registrado_em"]
        ]
        self.db.add_vistos(sid, "conquista", [f"{appid}:{a['apiname']}" for a in feitas])
        if not novas:
            return
        novas.sort(key=lambda a: a.get("unlocktime", 0))
        if appid not in self.schemas:
            self.schemas[appid] = await self.steam.schema_conquistas(appid)
        schema = self.schemas[appid]

        linhas = []
        for a in novas:
            s = schema.get(a["apiname"], {})
            nome = s.get("displayName") or a.get("name") or a["apiname"]
            desc = s.get("description") or a.get("description") or ""
            linhas.append(f"**{nome}**" + (f" — {desc}" if desc else ""))
        blocos = [linhas[i:i + POR_MENSAGEM] for i in range(0, len(linhas), POR_MENSAGEM)]

        total, n_feitas = len(lista), len(feitas)
        completou = n_feitas == total
        n = len(novas)
        if completou:
            titulo = "💯 {persona} completou 100% das conquistas de {jogo}!"
        else:
            titulo = "🏆 {persona} desbloqueou " + (f"{n} conquistas" if n > 1 else "uma conquista") + " em {jogo}"
        await self.publicar(Evento(
            tipo="conquista", steamid=sid, discord_id=u["discord_id"], appid=appid, jogo=nome_jogo,
            titulo=titulo, descricao="\n".join(blocos[0]),
            thumb=schema.get(novas[0]["apiname"], {}).get("icon"),
            campos=[("Progresso", f"{n_feitas}/{total} ({n_feitas * 100 // total}%)")],
            detalhe=("100% das conquistas" if completou else f"{n} conquista(s)"),
        ))
        canal = self.db.get_config("canal_atividades")
        if len(blocos) > 1 and canal and "conquista" in self.db.get_config("eventos_atividades", PADRAO_ATIVIDADES):
            app = self.db.get_app(appid)
            jogo = (app["nome"] if app and app["nome"] else None) or nome_jogo
            persona = self.perfis.get(sid, {}).get("nome") or u["nome"] or "Alguém"
            for bloco in blocos[1:]:
                await self._enviar(canal, embed=discord.Embed(
                    title=f"🏆 {persona}, {jogo} (continuação)", description="\n".join(bloco),
                    color=CORES["conquista"]))

    async def _prints(self, u):
        sid = u["steamid"]
        prints = await self.steam.screenshots(sid)
        if prints is None:
            return
        if self._primeira_vez(sid, "screenshot", [s["id"] for s in prints]):
            return
        vistos = self.db.vistos(sid, "screenshot")
        novos = [s for s in prints if s["id"] not in vistos]
        self.db.add_vistos(sid, "screenshot", [s["id"] for s in novos])
        novos = [s for s in novos if s["quando"] >= u["registrado_em"]]

        # Junta os prints novos por jogo: uma mensagem por jogo
        por_jogo: dict = {}
        for s in sorted(novos, key=lambda s: s["quando"]):
            por_jogo.setdefault(s["appid"], []).append(s)
        for appid, lista in por_jogo.items():
            await self._enviar_prints(u, appid, lista)

    async def _enviar_prints(self, u, appid, lista):
        """Baixa os prints e manda como anexo (mosaico do Discord).
        Até 10 por mensagem e até LIMITE_UPLOAD_MB por mensagem; passou disso, abre outra mensagem."""
        sid = u["steamid"]
        app = await self.info_jogo(appid) if appid else None
        jogo = (app["nome"] if app and app["nome"] else None) or "um jogo"
        persona = self.perfis.get(sid, {}).get("nome") or u["nome"] or "Alguém"
        n = len(lista)
        pagina = f"{COMUNIDADE}/profiles/{sid}/screenshots/" + (f"?appid={appid}" if appid else "")
        link = lista[0]["pagina"] if n == 1 else pagina

        titulo = f"📸 **{persona}** tirou " + (f"um print em **{jogo}**" if n == 1 else f"{n} prints em **{jogo}**")
        legenda = f"\n> {lista[0]['legenda']}" if n == 1 and lista[0]["legenda"] else ""
        cabecalho = f"{titulo} · [Ver na Steam](<{link}>){legenda}"

        enviar = (self.db.get_config("canal_atividades")
                  and "screenshot" in self.db.get_config("eventos_atividades", PADRAO_ATIVIDADES))
        if enviar:
            canal = self.db.get_config("canal_atividades")
            limite = LIMITE_UPLOAD_MB * 1024 * 1024
            lote, tamanho, mensagens, falhas = [], 0, 0, 0

            async def despachar():
                nonlocal lote, tamanho, mensagens
                texto = cabecalho if mensagens == 0 else f"📸 **{persona}**, {jogo} (continuação)"
                await self._enviar(canal, content=texto, files=[
                    discord.File(io.BytesIO(d), filename=f"print_{mensagens}_{k}.jpg") for k, d in enumerate(lote)])
                mensagens += 1
                lote, tamanho = [], 0

            for s in lista:
                dados = await self.steam.baixar(s["imagem"], limite)
                if dados is None:
                    falhas += 1
                    continue
                if lote and (len(lote) == POR_MENSAGEM or tamanho + len(dados) > limite):
                    await despachar()
                lote.append(dados)
                tamanho += len(dados)
            if lote:
                await despachar()
            if mensagens == 0:  # nenhuma imagem baixou: manda só o aviso com o link
                await self._enviar(canal, content=cabecalho)
            elif falhas:
                await self._enviar(canal, content=f"⚠️ {falhas} print(s) muito grande(s) pra enviar: [ver na Steam](<{pagina}>)")

        self.db.registrar_evento(u["discord_id"], sid, "screenshot", appid, jogo,
                                 f"{n} prints" if n > 1 else (lista[0]["legenda"] or "print"), None, None, link)

    async def _wishlist(self, u):
        sid = u["steamid"]
        itens = await self.steam.wishlist(sid)
        if self._primeira_vez(sid, "wishlist", [i["appid"] for i in itens]):
            return
        vistos = self.db.vistos(sid, "wishlist")
        novos = [i for i in itens if str(i["appid"]) not in vistos]
        self.db.add_vistos(sid, "wishlist", [i["appid"] for i in novos])
        novos = [i for i in novos if i.get("date_added", 0) >= u["registrado_em"]]
        if not novos:
            return
        if len(novos) > 1:
            return await self._publicar_lote(u, "wishlist", [(i["appid"], None) for i in novos])
        i = novos[0]
        await self.publicar(Evento(
            tipo="wishlist", steamid=sid, discord_id=u["discord_id"], appid=i["appid"],
            jogo=f"App {i['appid']}", titulo="⭐ {persona} colocou {jogo} na lista de desejos",
            descricao=f"Novo jogo na lista de desejos de {quem(u)}.",
            detalhe="lista de desejos",
        ))

    # ================= family share =================
    async def info_jogo(self, appid, forcar=False):
        app = self.db.get_app(appid)
        if app and not forcar and app["verificado_em"] and time.time() - app["verificado_em"] < CACHE_LOJA:
            return app
        try:
            dados = await self.steam.detalhes_jogo(appid)
        except SteamError:
            dados = None
        if dados:
            preco = (dados.get("price_overview") or {}).get("final_formatted")
            if dados.get("is_free"):
                preco = "Gratuito"
            self.db.salvar_app(appid, dados.get("name"), dados.get("header_image"), preco,
                               1 if tem_family_share(dados) else 0)
        else:
            # tenta de novo daqui a ~1 dia
            self.db.salvar_app(appid, None, None, app["preco"] if app else None, None,
                               verificado_em=int(time.time()) - CACHE_LOJA + 86400)
        return self.db.get_app(appid)

    @staticmethod
    def family_efetivo(app):
        if not app:
            return None
        return app["override"] if app["override"] is not None else app["family"]

    # ================= envio =================
    async def publicar(self, ev: Evento):
        app = await self.info_jogo(ev.appid) if ev.appid else None
        # Family share só importa na compra e na lista de desejos
        fam = self.family_efetivo(app) if ev.tipo in CHECA_FAMILY else None
        nome_jogo = (app["nome"] if app and app["nome"] else None) or ev.jogo
        perfil = self.perfis.get(ev.steamid)
        u = self.db.usuario_por_steam(ev.steamid)

        canal_atividades = self.db.get_config("canal_atividades")
        if canal_atividades and ev.tipo in self.db.get_config("eventos_atividades", PADRAO_ATIVIDADES):
            await self._enviar(canal_atividades, embeds=montar_embeds(ev, perfil, nome_jogo, app, fam))

        # Compras vão pro chat da família com ✅ ou ❌; os outros tipos, só se o jogo tem family share
        if ((fam == 1 or ev.tipo == "jogo_novo") and u and u["familia_canal"]
                and ev.tipo in self.db.get_config("eventos_familia", PADRAO_FAMILIA)):
            await self._enviar(
                u["familia_canal"], content=ev.conteudo_familia if fam == 1 else None,
                embeds=montar_embeds(ev, perfil, nome_jogo, app, fam, familia_nome=u["familia_nome"]),
            )

        self.db.registrar_evento(ev.discord_id, ev.steamid, ev.tipo, ev.appid, nome_jogo,
                                 ev.detalhe, fam, ev.imagem, ev.url or (f"{LOJA}/app/{ev.appid}" if ev.appid else None))

    async def _publicar_lote(self, u, tipo, jogos):
        """Vários jogos de uma vez (compras ou lista de desejos): um card com a lista,
        até POR_MENSAGEM jogos por card; passou disso, mensagem de continuação."""
        sid = u["steamid"]
        persona = self.perfis.get(sid, {}).get("nome") or u["nome"] or "Alguém"
        linhas, capas, com_fs = [], [], 0
        for appid, nome in jogos:
            app = await self.info_jogo(appid)
            fam = self.family_efetivo(app)
            com_fs += fam == 1
            nome_jogo = (app["nome"] if app and app["nome"] else None) or nome or f"App {appid}"
            preco = app["preco"] if app and app["preco"] else None
            linhas.append(f"{ {1: '✅', 0: '❌'}.get(fam, '❔') } [{nome_jogo}]({LOJA}/app/{appid})"
                          + (f" · {preco}" if preco else ""))
            capas.append((app["header"] if app and app["header"] else None) or header_padrao(appid))
            self.db.registrar_evento(u["discord_id"], sid, tipo, appid, nome_jogo,
                                     "jogo novo" if tipo == "jogo_novo" else "lista de desejos",
                                     fam, None, f"{LOJA}/app/{appid}")
        n = len(linhas)
        if tipo == "jogo_novo":
            emoji, acao = "🛒", f"adicionou {n} jogos à biblioteca"
        else:
            emoji, acao = "⭐", f"colocou {n} jogos na lista de desejos"
        resumo = f"{emoji} **{persona}** {acao} · {com_fs} com Family Share"

        destinos = []
        canal = self.db.get_config("canal_atividades")
        if canal and tipo in self.db.get_config("eventos_atividades", PADRAO_ATIVIDADES):
            destinos.append((canal, None))
        if (tipo == "jogo_novo" and u["familia_canal"]
                and tipo in self.db.get_config("eventos_familia", PADRAO_FAMILIA)):
            destinos.append((u["familia_canal"], u["familia_nome"]))
        perfil = self.perfis.get(sid)
        for destino, familia_nome in destinos:
            for i in range(0, n, POR_MENSAGEM):
                primeira = i == 0
                e = discord.Embed(
                    title=f"{emoji} {persona} {acao}" if primeira else f"{emoji} {persona}, continuação",
                    description="\n".join(linhas[i:i + POR_MENSAGEM]),
                    color=CORES[tipo],
                )
                if perfil and primeira:
                    e.set_author(name=perfil["nome"], icon_url=perfil.get("avatar"), url=perfil.get("url"))
                e.set_thumbnail(url=capas[i])
                e.set_footer(text=f"Família {familia_nome}" if familia_nome else "Atividades Steam")
                await self._enviar(destino, content=resumo if primeira else None, embed=e)

    async def _enviar(self, canal_id, **kwargs):
        canal = self.bot.get_channel(canal_id)
        try:
            if canal is None:
                canal = await self.bot.fetch_channel(canal_id)
            await canal.send(allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        except discord.HTTPException as e:
            log.warning("não consegui enviar no canal %s: %s", canal_id, e)
