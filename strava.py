"""Atividades do Strava: cada pessoa conecta o próprio app do Strava e o bot avisa no canal."""
import asyncio
import io
import logging
import os
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from comandos import responder

log = logging.getLogger("strava")

API = "https://www.strava.com/api/v3"
OAUTH = "https://www.strava.com/oauth"
INTERVALO_STRAVA = int(os.getenv("INTERVALO_STRAVA", "900"))  # segundos
COR = 0xFC4C02

ESPORTES = {  # sport_type: (emoji, verbo)
    "Run": ("🏃", "correu"), "TrailRun": ("🏃", "fez trail run"), "VirtualRun": ("🏃", "correu na esteira"),
    "Walk": ("🚶", "caminhou"), "Hike": ("🥾", "fez trilha"),
    "Ride": ("🚴", "pedalou"), "MountainBikeRide": ("🚵", "pedalou de MTB"), "GravelRide": ("🚴", "pedalou"),
    "VirtualRide": ("🚴", "pedalou no rolo"), "EBikeRide": ("🚴", "pedalou de e-bike"),
    "Swim": ("🏊", "nadou"), "WeightTraining": ("🏋️", "treinou musculação"),
    "Workout": ("💪", "treinou"), "Yoga": ("🧘", "fez yoga"), "Crossfit": ("🏋️", "fez crossfit"),
}
COM_RITMO = {"Run", "TrailRun", "VirtualRun", "Walk", "Hike"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS strava (
    discord_id INTEGER PRIMARY KEY,
    client_id TEXT NOT NULL,
    client_secret TEXT NOT NULL,
    athlete_id INTEGER,
    nome TEXT,
    access_token TEXT,
    refresh_token TEXT,
    expira_em INTEGER,
    conectado INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS strava_vistos (discord_id INTEGER, atividade_id INTEGER,
    PRIMARY KEY (discord_id, atividade_id));
CREATE TABLE IF NOT EXISTS strava_atividades (
    discord_id INTEGER, atividade_id INTEGER,
    dia TEXT,                 -- data local da atividade (AAAA-MM-DD)
    tipo TEXT, distancia REAL, tempo INTEGER,
    PRIMARY KEY (discord_id, atividade_id)
);
"""
BR = timezone(timedelta(hours=-3))
NOMES_RECORDE = {
    "400m": "400 m", "1/2 mile": "800 m", "1k": "1 km", "1 mile": "1 milha", "2 mile": "2 milhas",
    "5k": "5 km", "10k": "10 km", "15k": "15 km", "10 mile": "10 milhas", "20k": "20 km",
    "Half-Marathon": "meia maratona", "30k": "30 km", "Marathon": "maratona",
}


# ---------------- formatação ----------------
def fmt_tempo(seg):
    h, r = divmod(int(seg), 3600)
    m, s = divmod(r, 60)
    return f"{h}h{m:02d}min" if h else f"{m}min{s:02d}s"


def fmt_curto(seg):
    h, r = divmod(int(seg), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_ritmo(metros, seg):
    if not metros:
        return None
    p = seg / (metros / 1000)
    return f"{int(p // 60)}:{int(p % 60):02d} /km"


def decodificar_polyline(texto):
    """Formato 'encoded polyline' do Google, que o Strava usa no mapa resumido."""
    pontos, i, lat, lng = [], 0, 0, 0
    while i < len(texto):
        valores = []
        for _ in range(2):
            resultado, shift = 0, 0
            while True:
                b = ord(texto[i]) - 63
                i += 1
                resultado |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            valores.append(~(resultado >> 1) if resultado & 1 else resultado >> 1)
        lat += valores[0]
        lng += valores[1]
        pontos.append((lat / 1e5, lng / 1e5))
    return pontos


def desenhar_rota(polyline, largura=800, altura=450):
    """PNG com o traçado da atividade (sem mapa de fundo). None se não tiver rota."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    pontos = decodificar_polyline(polyline) if polyline else []
    if len(pontos) < 2:
        return None
    import math
    lat0 = sum(p[0] for p in pontos) / len(pontos)
    xy = [(lng * math.cos(math.radians(lat0)), -lat) for lat, lng in pontos]
    xs, ys = [p[0] for p in xy], [p[1] for p in xy]
    w, h = (max(xs) - min(xs)) or 1e-9, (max(ys) - min(ys)) or 1e-9
    margem = 40
    esc = min((largura - 2 * margem) / w, (altura - 2 * margem) / h)
    dx = (largura - w * esc) / 2
    dy = (altura - h * esc) / 2
    pts = [((x - min(xs)) * esc + dx, (y - min(ys)) * esc + dy) for x, y in xy]
    img = Image.new("RGB", (largura, altura), (30, 31, 34))
    d = ImageDraw.Draw(img)
    d.line(pts, fill=(252, 76, 2), width=6, joint="curve")
    for (x, y), cor in ((pts[0], (46, 204, 113)), (pts[-1], (231, 76, 60))):
        d.ellipse((x - 9, y - 9, x + 9, y + 9), fill=cor, outline=(255, 255, 255), width=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ---------------- API ----------------
class StravaErro(Exception):
    pass


class Strava:
    def __init__(self, db):
        self.db = db
        self.db.con.executescript(SCHEMA)
        self.db.con.commit()
        self.session: aiohttp.ClientSession | None = None
        self.erros: dict[int, str] = {}
        self._cidades: dict = {}

    async def iniciar(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))

    async def fechar(self):
        if self.session:
            await self.session.close()

    def conta(self, discord_id):
        return self.db.con.execute("SELECT * FROM strava WHERE discord_id=?", (discord_id,)).fetchone()

    def contas(self):
        return self.db.con.execute("SELECT * FROM strava WHERE conectado=1").fetchall()

    @staticmethod
    def link_autorizacao(client_id):
        q = urllib.parse.urlencode({
            "client_id": client_id, "response_type": "code", "redirect_uri": "http://localhost",
            "approval_prompt": "force", "scope": "read,activity:read",
        })
        return f"{OAUTH}/authorize?{q}"

    async def _token(self, dados):
        async with self.session.post(f"{OAUTH}/token", data=dados) as r:
            corpo = await r.json(content_type=None)
            if r.status != 200:
                raise StravaErro(corpo.get("message") or f"HTTP {r.status}")
            return corpo

    async def trocar_codigo(self, discord_id, codigo):
        c = self.conta(discord_id)
        t = await self._token({"client_id": c["client_id"], "client_secret": c["client_secret"],
                               "code": codigo, "grant_type": "authorization_code"})
        atleta = t.get("athlete") or {}
        nome = f"{atleta.get('firstname', '')} {atleta.get('lastname', '')}".strip() or None
        self.db.con.execute(
            "UPDATE strava SET athlete_id=?, nome=?, access_token=?, refresh_token=?, expira_em=?, conectado=1 "
            "WHERE discord_id=?",
            (atleta.get("id"), nome, t["access_token"], t["refresh_token"], t["expires_at"], discord_id))
        self.db.con.execute("DELETE FROM strava_vistos WHERE discord_id=?", (discord_id,))
        self.db.con.commit()
        return nome

    async def _access(self, c):
        if c["expira_em"] and c["expira_em"] - 300 > time.time():
            return c["access_token"]
        t = await self._token({"client_id": c["client_id"], "client_secret": c["client_secret"],
                               "refresh_token": c["refresh_token"], "grant_type": "refresh_token"})
        self.db.con.execute("UPDATE strava SET access_token=?, refresh_token=?, expira_em=? WHERE discord_id=?",
                            (t["access_token"], t["refresh_token"], t["expires_at"], c["discord_id"]))
        self.db.con.commit()
        return t["access_token"]

    async def atividades(self, c, quantidade=10):
        token = await self._access(c)
        async with self.session.get(f"{API}/athlete/activities", params={"per_page": quantidade},
                                    headers={"Authorization": f"Bearer {token}"}) as r:
            if r.status == 401:
                raise StravaErro("autorização expirou ou foi revogada, conecte de novo")
            if r.status == 429:
                raise StravaErro("limite de consultas do Strava, tento de novo depois")
            if r.status != 200:
                raise StravaErro(f"HTTP {r.status}")
            return await r.json(content_type=None)

    async def fotos(self, c, atividade_id, limite_bytes, maximo=9):
        """Baixa as fotos anexadas à atividade (as do próprio Strava, não as do Instagram etc.)."""
        try:
            token = await self._access(c)
            async with self.session.get(f"{API}/activities/{atividade_id}/photos",
                                        params={"size": 2048, "photo_sources": "true"},
                                        headers={"Authorization": f"Bearer {token}"}) as r:
                if r.status != 200:
                    return []
                lista = await r.json(content_type=None)
        except (StravaErro, aiohttp.ClientError, asyncio.TimeoutError):
            return []
        imagens, total = [], 0
        for f in lista or []:
            urls = f.get("urls") or {}
            url = urls.get("2048") or (max(urls.items(), key=lambda kv: int(kv[0]))[1] if urls else None)
            if not url or f.get("video_url"):
                continue
            try:
                async with self.session.get(url) as r:
                    if r.status != 200:
                        continue
                    dados = await r.read()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
            if total + len(dados) > limite_bytes:
                break
            imagens.append(dados)
            total += len(dados)
            if len(imagens) >= maximo:
                break
        return imagens

    async def cidade(self, latlng):
        """'Cidade, UF' a partir da coordenada de início (OpenStreetMap). None se não der."""
        if not latlng or len(latlng) != 2:
            return None
        chave = (round(latlng[0], 2), round(latlng[1], 2))  # ~1 km: mesmo lugar, mesma consulta
        if chave in self._cidades:
            return self._cidades[chave]
        try:
            async with self.session.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": latlng[0], "lon": latlng[1], "format": "jsonv2", "zoom": 10,
                        "accept-language": "pt-BR"},
                headers={"User-Agent": "SteamAtividadesBot/1.0 (bot de Discord)"},
            ) as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        end = d.get("address") or {}
        nome = end.get("city") or end.get("town") or end.get("village") or end.get("municipality")
        uf = (end.get("ISO3166-2-lvl4") or "").split("-")[-1] or end.get("state")
        if end.get("country_code") not in (None, "br"):
            uf = end.get("country") or uf
        texto = ", ".join(x for x in (nome, uf) if x) or None
        self._cidades[chave] = texto
        return texto

    async def detalhe(self, c, atividade_id):
        """Atividade completa (recordes, tênis/bike). None se não der."""
        try:
            token = await self._access(c)
            async with self.session.get(f"{API}/activities/{atividade_id}",
                                        params={"include_all_efforts": "false"},
                                        headers={"Authorization": f"Bearer {token}"}) as r:
                return await r.json(content_type=None) if r.status == 200 else None
        except (StravaErro, aiohttp.ClientError, asyncio.TimeoutError):
            return None

    # ---- histórico local (sequência de dias e resumo semanal) ----
    def tem_historico(self, discord_id):
        return self.db.con.execute("SELECT 1 FROM strava_atividades WHERE discord_id=? LIMIT 1",
                                   (discord_id,)).fetchone() is not None

    def guardar(self, discord_id, atividades):
        linhas = []
        for a in atividades:
            dia = (a.get("start_date_local") or a.get("start_date") or "")[:10]
            if dia:
                linhas.append((discord_id, a["id"], dia, a.get("sport_type") or a.get("type"),
                               a.get("distance") or 0, a.get("moving_time") or a.get("elapsed_time") or 0))
        self.db.con.executemany("INSERT OR IGNORE INTO strava_atividades VALUES(?, ?, ?, ?, ?, ?)", linhas)
        self.db.con.commit()

    def dias_ativos(self, discord_id):
        return {date.fromisoformat(r[0]) for r in self.db.con.execute(
            "SELECT DISTINCT dia FROM strava_atividades WHERE discord_id=?", (discord_id,))}

    def sequencia(self, discord_id, ate: date, tolerar_hoje=False):
        """Dias seguidos com atividade terminando em `ate` (ou no dia anterior, se tolerar_hoje)."""
        dias = self.dias_ativos(discord_id)
        d = ate
        if tolerar_hoje and d not in dias:
            d -= timedelta(days=1)
        n = 0
        while d in dias:
            n += 1
            d -= timedelta(days=1)
        return n

    def semana(self, inicio: date):
        fim = inicio + timedelta(days=6)
        return self.db.con.execute(
            "SELECT a.discord_id, SUM(a.distancia) km, SUM(a.tempo) tempo, COUNT(*) n, COUNT(DISTINCT a.dia) dias "
            "FROM strava_atividades a JOIN strava s ON s.discord_id = a.discord_id AND s.conectado = 1 "
            "WHERE a.dia BETWEEN ? AND ? GROUP BY a.discord_id ORDER BY km DESC, tempo DESC",
            (inicio.isoformat(), fim.isoformat())).fetchall()

    def vistos(self, discord_id):
        return {r[0] for r in self.db.con.execute(
            "SELECT atividade_id FROM strava_vistos WHERE discord_id=?", (discord_id,))}

    def marcar(self, discord_id, ids):
        self.db.con.executemany("INSERT OR IGNORE INTO strava_vistos VALUES(?, ?)",
                                [(discord_id, i) for i in ids])
        self.db.con.commit()


# ---------------- aviso ----------------
def linhas_extras(a, sequencia=0):
    """Prova/longão, sequência de dias, recordes pessoais e tênis/bike."""
    linhas = []
    marcas = []
    tipo_treino = a.get("workout_type")
    if tipo_treino in (1, 11):
        marcas.append("🏁 Prova")
    elif tipo_treino == 2:
        marcas.append("🛣️ Longão")
    if sequencia >= 2:
        marcas.append(f"🔥 {sequencia} dias seguidos")
    if marcas:
        linhas.append(" · ".join(marcas))

    recordes = [f"{NOMES_RECORDE.get(b.get('name'), b.get('name'))} em {fmt_curto(b.get('elapsed_time') or 0)}"
                for b in a.get("best_efforts") or [] if b.get("pr_rank") == 1]
    extra = max((a.get("pr_count") or 0) - len(recordes), 0)
    if recordes:
        texto = ("🏅 Recorde pessoal: " if len(recordes) == 1 else "🏅 Recordes pessoais: ") + " · ".join(recordes)
        if extra:
            texto += f" · +{extra} em segmentos"
        linhas.append(texto)
    elif extra:
        linhas.append(f"🏅 {extra} recorde{'s' if extra > 1 else ''} pessoa{'is' if extra > 1 else 'l'} em segmentos")

    gear = a.get("gear") or {}
    if gear.get("name"):
        rotulo = "🚲 Bike" if str(gear.get("id", "")).startswith("b") else "👟 Tênis"
        km = (gear.get("distance") or 0) / 1000
        linhas.append(f"{rotulo}: {gear['name']}" + (f" ({km:.0f} km)" if km else ""))
    return linhas


def montar_aviso(a, nome_pessoa, cidade=None, sequencia=0):
    emoji, verbo = ESPORTES.get(a.get("sport_type") or a.get("type"), ("🏅", "treinou"))
    km = (a.get("distance") or 0) / 1000
    tempo = a.get("moving_time") or a.get("elapsed_time") or 0
    titulo = f"{emoji} {nome_pessoa} {verbo}" + (f" {km:.2f} km".replace(".", ",") if km >= 0.1 else "")
    url = f"https://www.strava.com/activities/{a['id']}"
    extras = linhas_extras(a, sequencia)
    descricao = [f"**{a.get('name', '')}**"]
    if extras and not extras[0].startswith(("🏅", "🚲", "👟")):
        descricao.append(extras.pop(0))  # prova/longão/sequência logo abaixo do nome
    if cidade:
        descricao.append(f"📍 {cidade}")
    descricao += extras
    e = discord.Embed(title=titulo[:256], url=url, color=COR, description="\n".join(descricao)[:4000])
    if km >= 0.1:
        e.add_field(name="Distância", value=f"{km:.2f} km".replace(".", ","))
    e.add_field(name="Tempo", value=fmt_tempo(tempo))
    tipo = a.get("sport_type") or a.get("type")
    if km >= 0.1:
        if tipo in COM_RITMO:
            e.add_field(name="Ritmo", value=fmt_ritmo(a["distance"], tempo))
        else:
            e.add_field(name="Velocidade média", value=f"{km / (tempo / 3600):.1f} km/h".replace(".", ",") if tempo else "-")
    if a.get("total_elevation_gain"):
        e.add_field(name="Elevação", value=f"{a['total_elevation_gain']:.0f} m")
    if a.get("average_heartrate"):
        e.add_field(name="FC média", value=f"{a['average_heartrate']:.0f} bpm")
    inicio = a.get("start_date")
    if inicio:
        e.timestamp = datetime.fromisoformat(inicio.replace("Z", "+00:00"))
    e.set_footer(text="Strava")
    return e


def montar_resumo(inicio: date, linhas_pessoas, total_km, total_n):
    fim = inicio + timedelta(days=6)
    e = discord.Embed(title=f"📊 Resumo da semana · {inicio:%d/%m} a {fim:%d/%m}",
                      description="\n".join(linhas_pessoas)[:4000], color=COR)
    e.set_footer(text=f"Grupo: {total_km:.1f} km · {total_n} atividade{'s' if total_n != 1 else ''}".replace(".", ","))
    return e


class StravaTracker:
    def __init__(self, bot):
        self.bot = bot
        self.strava: Strava = bot.strava
        self.ultima = None

    def iniciar(self):
        asyncio.create_task(self._loop())

    async def _loop(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(15)
        while not self.bot.is_closed():
            try:
                await self.checar()
            except Exception:
                log.exception("erro checando Strava")
            try:
                await self.talvez_resumo()
            except Exception:
                log.exception("erro no resumo semanal do Strava")
            await asyncio.sleep(INTERVALO_STRAVA)

    async def checar(self):
        for c in self.strava.contas():
            await self.checar_conta(c)
            await asyncio.sleep(1)
        self.ultima = int(time.time())

    async def checar_conta(self, c, anunciar=True):
        did = c["discord_id"]
        try:
            # sem histórico ainda: puxa mais atividades pra sequência e resumo já virem certos
            lista = await self.strava.atividades(c, 10 if self.strava.tem_historico(did) else 60)
        except (StravaErro, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.strava.erros[did] = str(e)
            return
        self.strava.erros.pop(did, None)
        self.strava.guardar(did, lista)
        vistos = self.strava.vistos(did)
        # só as 10 mais recentes podem virar aviso; o resto (puxado pro histórico) é marcado como visto
        novas = [a for a in lista[:10] if a["id"] not in vistos]
        self.strava.marcar(did, [a["id"] for a in lista])
        primeira_vez = not vistos
        if primeira_vez or not anunciar:
            return  # primeira leitura: só guarda o que já existe
        canal = self.bot.db.get_config("canal_strava")
        if not canal:
            return
        for a in sorted(novas, key=lambda a: a.get("start_date", "")):
            await self.anunciar(canal, c, a)

    async def usuario_discord(self, discord_id):
        """Busca a pessoa no Discord (o bot não tem a lista de membros em cache).
        Prefere o membro do servidor, que traz o nome mostrado lá (apelido do servidor)."""
        for guild in self.bot.guilds:
            membro = guild.get_member(discord_id)
            if membro is None:
                try:
                    membro = await guild.fetch_member(discord_id)
                except discord.HTTPException:
                    continue
            return membro
        try:
            return await self.bot.fetch_user(discord_id)
        except discord.HTTPException:
            return None

    async def anunciar(self, canal_id, c, a):
        usuario = await self.usuario_discord(c["discord_id"])
        nome = (usuario.display_name if usuario else None) or "Alguém"
        cidade = await self.strava.cidade(a.get("start_latlng"))
        a = {**a, **(await self.strava.detalhe(c, a["id"]) or {})}
        dia = (a.get("start_date_local") or a.get("start_date") or "")[:10]
        seq = self.strava.sequencia(c["discord_id"], date.fromisoformat(dia)) if dia else 0
        e = montar_aviso(a, nome, cidade, seq)
        if usuario:
            e.set_footer(text="Strava", icon_url=usuario.display_avatar.url)
        arquivos = []
        rota = desenhar_rota((a.get("map") or {}).get("summary_polyline"))
        if rota:
            e.set_image(url="attachment://rota.png")
            arquivos.append(discord.File(io.BytesIO(rota), filename="rota.png"))
        if a.get("total_photo_count"):
            limite = int(os.getenv("LIMITE_UPLOAD_MB", "8")) * 1024 * 1024 - (len(rota) if rota else 0)
            for k, foto in enumerate(await self.strava.fotos(c, a["id"], limite)):
                arquivos.append(discord.File(io.BytesIO(foto), filename=f"foto_{k}.jpg"))
        canal = self.bot.get_channel(canal_id)
        try:
            if canal is None:
                canal = await self.bot.fetch_channel(canal_id)
            await canal.send(embed=e, files=arquivos, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as erro:
            log.warning("não consegui enviar no canal do Strava: %s", erro)


async def gerar_resumo(tracker, inicio: date):
    """Embed do resumo da semana que começa em `inicio` (segunda). None se ninguém treinou."""
    st = tracker.strava
    linhas_db = st.semana(inicio)
    if not linhas_db:
        return None
    hoje = datetime.now(BR).date()
    medalhas = ["🥇", "🥈", "🥉"]
    linhas, total_km, total_n = [], 0.0, 0
    for k, r in enumerate(linhas_db):
        usuario = await tracker.usuario_discord(r["discord_id"])
        conta = st.conta(r["discord_id"])
        nome = (usuario.display_name if usuario else None) or (conta["nome"] if conta else None) or "Alguém"
        km = (r["km"] or 0) / 1000
        partes = [f"**{nome}**"]
        if km >= 0.1:
            partes.append(f"{km:.1f} km".replace(".", ","))
        partes.append(fmt_tempo(r["tempo"] or 0))
        partes.append(f"{r['n']} atividade{'s' if r['n'] != 1 else ''}")
        partes.append(f"{r['dias']}/7 dias")
        seq = st.sequencia(r["discord_id"], hoje, tolerar_hoje=True)
        if seq >= 2:
            partes.append(f"🔥 {seq} seguidos")
        posicao = medalhas[k] if k < 3 else f"{k + 1}."
        linhas.append(f"{posicao} " + " · ".join(partes))
        total_km += km
        total_n += r["n"]
    return montar_resumo(inicio, linhas, total_km, total_n)


async def _talvez_resumo(self):
    """Toda segunda a partir das 9h (horário de Brasília), posta o resumo da semana anterior."""
    agora = datetime.now(BR)
    if agora.weekday() != 0 or agora.hour < 9:
        return
    inicio = agora.date() - timedelta(days=7)
    if self.bot.db.get_config("strava_ultimo_resumo") == inicio.isoformat():
        return
    canal_id = self.bot.db.get_config("canal_strava")
    if not canal_id:
        return
    self.bot.db.set_config("strava_ultimo_resumo", inicio.isoformat())
    e = await gerar_resumo(self, inicio)
    if e is None:
        return
    canal = self.bot.get_channel(canal_id) or await self.bot.fetch_channel(canal_id)
    await canal.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

StravaTracker.talvez_resumo = _talvez_resumo


# ---------------- comandos ----------------
class StravaCmds(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.strava: Strava = bot.strava

    grupo = app_commands.Group(name="strava", description="Atividades do Strava", guild_only=True)

    async def _alvo(self, it: discord.Interaction, membro):
        """Quem está sendo conectado: a própria pessoa ou, pra admins, o membro escolhido."""
        if membro is None or membro.id == it.user.id:
            return it.user, True
        if not it.user.guild_permissions.manage_guild:
            await responder(it, "Só quem gerencia o servidor pode conectar o Strava de outra pessoa.")
            return None, False
        return membro, False

    @grupo.command(name="conectar", description="Passo 1: liga o app do Strava ao bot")
    @app_commands.describe(client_id="Client ID do app (strava.com/settings/api)",
                           client_secret="Client Secret do app",
                           membro="Admins: conectar por outra pessoa")
    async def conectar(self, it: discord.Interaction, client_id: str, client_secret: str,
                       membro: discord.Member | None = None):
        alvo, propria = await self._alvo(it, membro)
        if alvo is None:
            return
        client_id, client_secret = client_id.strip(), client_secret.strip()
        if not client_id.isdigit():
            return await responder(it, "O Client ID é só números. Pega em strava.com/settings/api.")
        self.bot.db.con.execute(
            "INSERT INTO strava(discord_id, client_id, client_secret) VALUES(?, ?, ?) "
            "ON CONFLICT(discord_id) DO UPDATE SET client_id=excluded.client_id, "
            "client_secret=excluded.client_secret, conectado=0",
            (alvo.id, client_id, client_secret))
        self.bot.db.con.commit()
        link = Strava.link_autorizacao(client_id)
        if propria:
            texto = (f"**Passo 2:** abre este link, faz login e clica em **Autorizar**:\n<{link}>\n\n"
                     "Vai abrir uma página que não carrega (endereço começando com `localhost`), é normal. "
                     "Copia o endereço inteiro da barra do navegador e manda em `/strava codigo`.")
        else:
            texto = (f"**Passo 2:** manda este link pra {alvo.mention}. Ela abre, faz login no Strava "
                     f"dela e clica em **Autorizar**:\n<{link}>\n\n"
                     "Vai abrir uma página que não carrega (`localhost`). Ela te manda o endereço inteiro "
                     f"da barra do navegador, e você roda `/strava codigo membro:@{alvo.display_name}`. "
                     "O código expira em poucos minutos.")
        await responder(it, texto)

    @grupo.command(name="codigo", description="Passo 3: cola o endereço que apareceu depois de autorizar")
    @app_commands.describe(endereco="O endereço inteiro (http://localhost/?...code=...)",
                           membro="Admins: conectar por outra pessoa")
    async def codigo(self, it: discord.Interaction, endereco: str, membro: discord.Member | None = None):
        alvo, propria = await self._alvo(it, membro)
        if alvo is None:
            return
        if not self.strava.conta(alvo.id):
            return await responder(it, "Começa pelo `/strava conectar`"
                                   + ("." if propria else f" com `membro:@{alvo.display_name}`."))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(endereco.strip()).query)
        codigo = (q.get("code") or [endereco.strip()])[0]
        if "error" in q:
            return await responder(it, "Parece que a autorização foi negada. Roda o `/strava conectar` de novo.")
        escopo = (q.get("scope") or [""])[0]
        if escopo and "activity:read" not in escopo:
            return await responder(it, "Faltou marcar a permissão de ver atividades na hora de autorizar. "
                                       "Roda o `/strava conectar` de novo e deixa tudo marcado.")
        await it.response.defer(ephemeral=True)
        try:
            nome = await self.strava.trocar_codigo(alvo.id, codigo)
        except StravaErro as e:
            return await responder(it, f"O Strava recusou ({e}). O código vale uma vez só e expira rápido; "
                                       "roda o `/strava conectar` de novo.")
        await self.bot.strava_tracker.checar_conta(self.strava.conta(alvo.id), anunciar=False)
        aviso = "" if self.bot.db.get_config("canal_strava") else \
            "\n⚠️ Ainda falta um admin definir o canal com `/config canal-strava`."
        dono = "" if propria else f" de {alvo.mention}"
        await responder(it, f"✅ Strava{dono} conectado (**{nome or 'conta'}**). As próximas atividades vão "
                            f"aparecer no canal. Atividades marcadas como *Somente eu* não aparecem.{aviso}")

    @grupo.command(name="desconectar", description="Para de mostrar as atividades e apaga os dados do Strava no bot")
    @app_commands.describe(membro="Admins: desconectar outra pessoa")
    async def desconectar(self, it: discord.Interaction, membro: discord.Member | None = None):
        alvo, propria = await self._alvo(it, membro)
        if alvo is None:
            return
        self.bot.db.con.execute("DELETE FROM strava WHERE discord_id=?", (alvo.id,))
        self.bot.db.con.execute("DELETE FROM strava_vistos WHERE discord_id=?", (alvo.id,))
        self.bot.db.con.commit()
        quem = "" if propria else f" de {alvo.mention}"
        await responder(it, f"🗑️ Strava{quem} desconectado. Pra revogar de vez, a pessoa vai em "
                            "strava.com/settings/apps.")

    @grupo.command(name="listar", description="Quem está com o Strava conectado")
    async def listar(self, it: discord.Interaction):
        contas = self.strava.contas()
        if not contas:
            return await responder(it, "Ninguém conectou o Strava ainda.", ephemeral=False)
        linhas = [f"<@{c['discord_id']}> · {c['nome'] or 'Strava'} · "
                  f"{self.strava.erros.get(c['discord_id'], 'ok')}" for c in contas]
        e = discord.Embed(title="🏃 Strava conectado", description="\n".join(linhas)[:4000], color=COR)
        await responder(it, embed=e, ephemeral=False)

    @grupo.command(name="resumo", description="Resumo da semana: km, tempo e sequência de cada um")
    @app_commands.choices(semana=[app_commands.Choice(name="Esta semana", value="atual"),
                                  app_commands.Choice(name="Semana passada", value="passada")])
    async def resumo(self, it: discord.Interaction, semana: app_commands.Choice[str] | None = None):
        await it.response.defer()
        hoje = datetime.now(BR).date()
        inicio = hoje - timedelta(days=hoje.weekday())
        if semana and semana.value == "passada":
            inicio -= timedelta(days=7)
        e = await gerar_resumo(self.bot.strava_tracker, inicio)
        if e is None:
            return await responder(it, "Ninguém registrou atividade nessa semana ainda.", ephemeral=False)
        await responder(it, embed=e, ephemeral=False)

    @grupo.command(name="checar-agora", description="Força uma checagem do Strava agora (admins)")
    async def checar(self, it: discord.Interaction):
        if not it.user.guild_permissions.manage_guild:
            return await responder(it, "Só quem gerencia o servidor pode fazer isso.")
        await it.response.defer(ephemeral=True)
        await self.bot.strava_tracker.checar()
        erros = "\n".join(f"• <@{d}>: {m}" for d, m in self.strava.erros.items())
        await responder(it, "✅ Checagem feita." + (f"\nProblemas:\n{erros}" if erros else ""))
