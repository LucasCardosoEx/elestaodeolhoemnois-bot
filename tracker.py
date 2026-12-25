import asyncio
import io
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import discord

from db import PADRAO_ATIVIDADES, PADRAO_FAMILIA, quem
from embeds import CORES, Evento, layout_lote, montar_embeds
from steam_api import COMUNIDADE, LOJA, SteamError, header_padrao, tem_family_share

log = logging.getLogger("tracker")

INTERVALO_PRESENCA = int(os.getenv("INTERVALO_PRESENCA", "120"))       # segundos
INTERVALO_ATIVIDADES = int(os.getenv("INTERVALO_ATIVIDADES", "600"))   # segundos
COOLDOWN_JOGANDO = int(os.getenv("COOLDOWN_JOGANDO", "3600"))          # não repete "começou a jogar" o mesmo jogo antes disso
CACHE_LOJA = 7 * 86400
CHECA_FAMILY = {"jogo_novo", "wishlist"}
LIMITE_UPLOAD_MB = int(os.getenv("LIMITE_UPLOAD_MB", "8"))  # margem abaixo dos 10 MB do Discord (servidor sem boost)

POR_MENSAGEM = 10  # passou disso (jogos, conquistas, prints), abre uma mensagem de continuação
INTERVALO_PROMOCOES = int(os.getenv("INTERVALO_PROMOCOES", "21600"))  # 6h
SESSAO_MINIMA = 5 * 60   # sessões mais curtas que isso não viram aviso
CONQUISTA_RARA = 5.0     # % de jogadores; abaixo disso ganha 💎
BR = timezone(timedelta(hours=-3))


def hoje_br():
    return datetime.now(BR).date()


def fmt_duracao(seg):
    h, m = divmod(int(seg) // 60, 60)
    return f"{h}h{m:02d}" if h else f"{m}min"


def fmt_horas(minutos):
    return f"{minutos / 60:.0f}h" if minutos >= 600 else fmt_duracao(minutos * 60)


def fmt_pct(p):
    return (f"{p:.1f}%" if p < 10 else f"{p:.0f}%").replace(".", ",")


def nomes_unicos(usuarios):
    vistos, out = set(), []
    for u in usuarios:
        q = quem(u)
        if q not in vistos:
            vistos.add(q)
            out.append(q)
    return ", ".join(out)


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
        self.raridade: dict[int, tuple[float, dict]] = {}
        self.db.aplicar_tipos_novos()

    def iniciar(self):
        asyncio.create_task(self._loop(self.checar_presenca, INTERVALO_PRESENCA))
        asyncio.create_task(self._loop(self.checar_atividades, INTERVALO_ATIVIDADES))
        asyncio.create_task(self._loop(self.checar_promocoes, INTERVALO_PROMOCOES))
        asyncio.create_task(self._loop(self.talvez_resumo, 600))

    def ativo(self, destino, tipo):
        padrao = PADRAO_ATIVIDADES if destino == "atividades" else PADRAO_FAMILIA
        return tipo in self.db.get_config(f"eventos_{destino}", padrao)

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
            # sessão: guarda quando começou; quando o jogo fecha (ou troca), anuncia quanto durou
            sessao = self.db.get_estado(sid, "sessao")
            if sessao and sessao.get("gid") != gid:
                duracao = agora - sessao["desde"]
                if duracao >= SESSAO_MINIMA:
                    await self._anunciar_sessao(u, sessao, duracao)
                sessao = None
                self.db.set_estado(sid, "sessao", None)
            if gid and not sessao:
                self.db.set_estado(sid, "sessao", {"gid": gid, "desde": agora,
                                                   "nome": p.get("gameextrainfo") or f"App {gid}"})
            if gid:
                self.db.set_estado(sid, f"visto_jogando:{gid}", agora)
            self.db.set_estado(sid, "jogando", gid or "")
        self.ultima_presenca = agora

    async def _anunciar_sessao(self, u, sessao, duracao):
        gid = sessao["gid"]
        appid = int(gid) if gid.isdigit() and int(gid) < 2 ** 32 else None
        total = (self.db.get_estado(u["steamid"], "playtime") or {}).get(str(appid), 0) if appid else 0
        await self.publicar(Evento(
            tipo="sessao", steamid=u["steamid"], discord_id=u["discord_id"], appid=appid, jogo=sessao["nome"],
            titulo="⏱️ {persona} jogou {jogo} por " + fmt_duracao(duracao),
            descricao=quem(u) + (f"\n🕹️ {fmt_horas(total)} no jogo" if total else ""),
            detalhe=f"jogou {fmt_duracao(duracao)}",
        ))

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
        dia = hoje_br().isoformat()
        for a, m in tempo.items():
            if a in anterior and m > anterior[a]:
                self.db.somar_tempo(sid, dia, int(a), nomes.get(a), m - anterior[a])
        candidatos = [a for a, m in tempo.items() if m != anterior.get(a)]
        jogando = self.db.get_estado(sid, "jogando")
        if jogando and jogando in tempo and jogando not in candidatos:
            candidatos.append(jogando)
        for appid in candidatos[:15]:
            await self._conquistas_jogo(u, int(appid), nomes.get(appid) or f"App {appid}", tempo.get(appid, 0))

    async def _raridade(self, appid):
        cache = self.raridade.get(appid)
        if cache and time.time() - cache[0] < 86400:
            return cache[1]
        dados = await self.steam.raridade_conquistas(appid)
        self.raridade[appid] = (time.time(), dados)
        return dados

    async def _conquistas_jogo(self, u, appid, nome_jogo, minutos=0):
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
        raridade = await self._raridade(appid)
        self.db.somar_conquistas(sid, hoje_br().isoformat(), len(novas))

        linhas = []
        for a in novas:
            s = schema.get(a["apiname"], {})
            nome = s.get("displayName") or a.get("name") or a["apiname"]
            desc = s.get("description") or a.get("description") or ""
            pct = raridade.get(a["apiname"])
            rara = pct is not None and pct < CONQUISTA_RARA
            linhas.append(("💎 " if rara else "") + f"**{nome}**" + (f" — {desc}" if desc else "")
                          + (f" · {fmt_pct(pct)} dos jogadores" if pct is not None else ""))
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
            campos=[("Progresso", f"{n_feitas}/{total} ({n_feitas * 100 // total}%)")]
                   + ([("Tempo no jogo", fmt_horas(minutos))] if minutos else []),
            detalhe=("100% das conquistas" if completou else f"{n} conquista(s)"),
        ))
        canal = self.db.get_config("canal_atividades")
        if len(blocos) > 1 and canal and self.ativo("atividades", "conquista"):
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

        enviar = self.db.get_config("canal_atividades") and self.ativo("atividades", "screenshot")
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
        self.db.set_estado(sid, "wishlist_atual", [i["appid"] for i in itens])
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

    def nota_familia(self, tipo, appid, u, fam):
        """'⚠️ Já tinha na família' (compra) ou '💡 Dá pra jogar pela família' (lista de desejos)."""
        if fam != 1 or not u or not u["familia_id"] or tipo not in ("jogo_novo", "wishlist"):
            return None
        outros = [d for d in self.db.donos(appid)
                  if d["familia_id"] == u["familia_id"] and d["steamid"] != u["steamid"]]
        if not outros:
            return None
        if tipo == "jogo_novo":
            return f"⚠️ Já tinha na família: {nomes_unicos(outros)}"
        nomes = nomes_unicos(outros)
        return f"💡 Dá pra jogar pela família: {nomes} {'têm' if ', ' in nomes else 'tem'}"

    # ================= envio =================
    async def publicar(self, ev: Evento):
        app = await self.info_jogo(ev.appid) if ev.appid else None
        # Family share só importa na compra e na lista de desejos
        fam = self.family_efetivo(app) if ev.tipo in CHECA_FAMILY else None
        nome_jogo = (app["nome"] if app and app["nome"] else None) or ev.jogo
        perfil = self.perfis.get(ev.steamid)
        u = self.db.usuario_por_steam(ev.steamid)
        nota = self.nota_familia(ev.tipo, ev.appid, u, fam) if ev.appid else None
        if nota:
            ev.descricao = (ev.descricao + "\n" if ev.descricao else "") + nota

        canal_atividades = self.db.get_config("canal_atividades")
        if canal_atividades and self.ativo("atividades", ev.tipo):
            await self._enviar(canal_atividades, embeds=montar_embeds(ev, perfil, nome_jogo, app, fam))

        # Compras vão pro chat da família com ✅ ou ❌; os outros tipos, só se o jogo tem family share
        if ((fam == 1 or ev.tipo == "jogo_novo") and u and u["familia_canal"]
                and self.ativo("familia", ev.tipo)):
            await self._enviar(
                u["familia_canal"], content=ev.conteudo_familia if fam == 1 else None,
                embeds=montar_embeds(ev, perfil, nome_jogo, app, fam, familia_nome=u["familia_nome"]),
            )

        self.db.registrar_evento(ev.discord_id, ev.steamid, ev.tipo, ev.appid, nome_jogo,
                                 ev.detalhe, fam, ev.imagem, ev.url or (f"{LOJA}/app/{ev.appid}" if ev.appid else None))

    async def _publicar_lote(self, u, tipo, jogos):
        """Vários jogos de uma vez (compras ou lista de desejos): um bloco com uma linha
        por jogo e a capa do lado; até POR_MENSAGEM jogos por mensagem, depois continuação."""
        sid = u["steamid"]
        persona = self.perfis.get(sid, {}).get("nome") or u["nome"] or "Alguém"
        itens, com_fs = [], 0
        for appid, nome in jogos:
            app = await self.info_jogo(appid)
            fam = self.family_efetivo(app)
            com_fs += fam == 1
            nome_jogo = (app["nome"] if app and app["nome"] else None) or nome or f"App {appid}"
            preco = app["preco"] if app and app["preco"] else None
            texto = (f"**[{nome_jogo}]({LOJA}/app/{appid})**\n"
                     f"{ {1: '✅', 0: '❌'}.get(fam, '❔') } Family Share" + (f" · {preco}" if preco else ""))
            nota = self.nota_familia(tipo, appid, u, fam)
            if nota:
                texto += f"\n{nota}"
            capa = (app["header"] if app and app["header"] else None) or header_padrao(appid)
            itens.append((texto, capa))
            self.db.registrar_evento(u["discord_id"], sid, tipo, appid, nome_jogo,
                                     "jogo novo" if tipo == "jogo_novo" else "lista de desejos",
                                     fam, None, f"{LOJA}/app/{appid}")
        n = len(itens)
        if tipo == "jogo_novo":
            emoji, acao = "🛒", f"adicionou {n} jogos à biblioteca"
        else:
            emoji, acao = "⭐", f"colocou {n} jogos na lista de desejos"

        destinos = []
        canal = self.db.get_config("canal_atividades")
        if canal and self.ativo("atividades", tipo):
            destinos.append((canal, None))
        if (tipo == "jogo_novo" and u["familia_canal"]
                and self.ativo("familia", tipo)):
            destinos.append((u["familia_canal"], u["familia_nome"]))
        for destino, familia_nome in destinos:
            rodape = f"Família {familia_nome}" if familia_nome else "Atividades Steam"
            for i in range(0, n, POR_MENSAGEM):
                if i == 0:
                    titulo = f"### {emoji} {persona} {acao}\n{com_fs} com Family Share"
                else:
                    titulo = f"### {emoji} {persona}, continuação"
                await self._enviar(destino, view=layout_lote(titulo, itens[i:i + POR_MENSAGEM],
                                                             CORES[tipo], rodape))

    # ================= promoções da lista de desejos =================
    def desejos(self):
        """{appid: [contas que têm o jogo na lista de desejos]}"""
        mapa: dict[int, list] = {}
        for u in self.db.usuarios():
            for appid in self.db.get_estado(u["steamid"], "wishlist_atual") or []:
                mapa.setdefault(int(appid), []).append(u)
        return mapa

    async def promocoes_atuais(self):
        mapa = self.desejos()
        precos = await self.steam.precos(list(mapa)) if mapa else {}
        return mapa, {a: p for a, p in precos.items() if (p.get("discount_percent") or 0) > 0}

    async def _item_promocao(self, appid, po, quem_quer):
        app = await self.info_jogo(appid)
        fam = self.family_efetivo(app)
        nome = (app["nome"] if app and app["nome"] else None) or f"App {appid}"
        texto = (f"**[{nome}]({LOJA}/app/{appid})**\n"
                 f"🔻 -{po['discount_percent']}% · {po.get('final_formatted', '')}"
                 + (f" ~~{po['initial_formatted']}~~" if po.get("initial_formatted") else "")
                 + f" · { {1: '✅', 0: '❌'}.get(fam, '❔') } Family Share\n⭐ {nomes_unicos(quem_quer)}")
        capa = (app["header"] if app and app["header"] else None) or header_padrao(appid)
        return (texto, capa), fam

    async def checar_promocoes(self):
        mapa, promo = await self.promocoes_atuais()
        avisadas = self.db.get_config("promo_avisadas")
        atuais = {str(a): p["discount_percent"] for a, p in promo.items()}
        self.db.set_config("promo_avisadas", atuais)
        if avisadas is None:
            return  # primeira vez: só guarda o que já está em promoção (dá pra ver com /jogos promocoes)
        novas = [a for a, p in promo.items() if p["discount_percent"] > avisadas.get(str(a), 0)]
        if not novas:
            return
        todos, por_familia = [], {}
        for appid in novas:
            item, fam = await self._item_promocao(appid, promo[appid], mapa[appid])
            todos.append(item)
            if fam == 1:
                for u in mapa[appid]:
                    if u["familia_canal"]:
                        por_familia.setdefault((u["familia_canal"], u["familia_nome"]), [])
                        if item not in por_familia[(u["familia_canal"], u["familia_nome"])]:
                            por_familia[(u["familia_canal"], u["familia_nome"])].append(item)
        canal = self.db.get_config("canal_atividades")
        if canal and self.ativo("atividades", "promocao"):
            await self._enviar_promocoes(canal, todos, "Atividades Steam")
        if self.ativo("familia", "promocao"):
            for (canal_fam, nome_fam), itens in por_familia.items():
                await self._enviar_promocoes(canal_fam, itens, f"Família {nome_fam}")

    async def _enviar_promocoes(self, canal, itens, rodape):
        for i in range(0, len(itens), POR_MENSAGEM):
            n = len(itens)
            titulo = (f"### 🔻 Promoções na lista de desejos\n{n} jogo{'s' if n > 1 else ''} em promoção"
                      if i == 0 else "### 🔻 Promoções, continuação")
            await self._enviar(canal, view=layout_lote(titulo, itens[i:i + POR_MENSAGEM],
                                                       CORES.get("promocao", 0xE74C3C), rodape))

    # ================= resumo semanal =================
    def montar_resumo(self, inicio):
        """Embed do resumo da semana (segunda a domingo) que começa em `inicio`. None se não teve nada."""
        fim = inicio + timedelta(days=6)
        ini_s, fim_s = inicio.isoformat(), fim.isoformat()
        ts_ini = int(datetime(inicio.year, inicio.month, inicio.day, tzinfo=BR).timestamp())
        ts_fim = ts_ini + 7 * 86400
        contas = {u["steamid"]: u for u in self.db.usuarios()}
        tempo, conquistas, compras = (self.db.tempo_periodo(ini_s, fim_s), self.db.conquistas_periodo(ini_s, fim_s),
                                      self.db.compras_periodo(ts_ini, ts_fim))
        pessoas: dict = {}  # uma linha por pessoa (junta as várias contas Steam dela)

        def pessoa(sid):
            u = contas.get(sid)
            if not u:
                return None
            chave = u["discord_id"] or f"s{sid}"
            return pessoas.setdefault(chave, {"u": u, "min": 0, "jogos": {}, "conq": 0, "compras": 0})

        jogos_grupo: dict = {}
        for r in tempo:
            p = pessoa(r["steamid"])
            if not p:
                continue
            p["min"] += r["minutos"]
            nome = r["nome"] or f"App {r['appid']}"
            p["jogos"][nome] = p["jogos"].get(nome, 0) + r["minutos"]
            jogos_grupo[nome] = jogos_grupo.get(nome, 0) + r["minutos"]
        for sid, n in conquistas.items():
            if (p := pessoa(sid)):
                p["conq"] += n
        for sid, n in compras.items():
            if (p := pessoa(sid)):
                p["compras"] += n
        if not pessoas:
            return None
        ordem = sorted(pessoas.values(), key=lambda p: (p["min"], p["conq"], p["compras"]), reverse=True)
        medalhas = ["🥇", "🥈", "🥉"]
        linhas = []
        for k, p in enumerate(ordem):
            partes = [quem(p["u"])]
            if p["min"]:
                partes.append(fmt_horas(p["min"]))
                partes.append("🎮 " + max(p["jogos"], key=p["jogos"].get))
            if p["conq"]:
                partes.append(f"🏆 {p['conq']}")
            if p["compras"]:
                partes.append(f"🛒 {p['compras']}")
            linhas.append(f"{medalhas[k] if k < 3 else f'{k + 1}.'} " + " · ".join(partes))
        e = discord.Embed(title=f"🎮 Resumo da semana na Steam · {inicio:%d/%m} a {fim:%d/%m}",
                          description="\n".join(linhas)[:4000], color=0x1B9AF5)
        total = sum(p["min"] for p in ordem)
        rodape = f"Grupo: {fmt_horas(total)} jogadas" if total else "Grupo"
        if jogos_grupo:
            top = max(jogos_grupo, key=jogos_grupo.get)
            rodape += f" · jogo da semana: {top} ({fmt_horas(jogos_grupo[top])})"
        e.set_footer(text=rodape)
        return e

    async def talvez_resumo(self):
        """Toda segunda a partir das 9h (Brasília), posta o resumo da semana anterior no canal de atividades."""
        agora = datetime.now(BR)
        if agora.weekday() != 0 or agora.hour < 9:
            return
        inicio = agora.date() - timedelta(days=7)
        if self.db.get_config("steam_ultimo_resumo") == inicio.isoformat():
            return
        canal = self.db.get_config("canal_atividades")
        if not canal:
            return
        self.db.set_config("steam_ultimo_resumo", inicio.isoformat())
        e = self.montar_resumo(inicio)
        if e:
            await self._enviar(canal, embed=e)

    # ================= jogando agora =================
    def jogando_agora(self):
        agora = int(time.time())
        linhas = []
        for u in self.db.usuarios():
            sessao = self.db.get_estado(u["steamid"], "sessao")
            if sessao and self.db.get_estado(u["steamid"], "jogando"):
                linhas.append(f"🎮 {quem(u)} · **{sessao['nome']}** · há {fmt_duracao(agora - sessao['desde'])}")
        return linhas

    async def _enviar(self, canal_id, **kwargs):
        canal = self.bot.get_channel(canal_id)
        try:
            if canal is None:
                canal = await self.bot.fetch_channel(canal_id)
            await canal.send(allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        except discord.HTTPException as e:
            log.warning("não consegui enviar no canal %s: %s", canal_id, e)
