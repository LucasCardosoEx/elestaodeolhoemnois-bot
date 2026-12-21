"""Atividades do Strava: cada pessoa conecta o próprio app do Strava e o bot avisa no canal."""
import asyncio
import io
import logging
import os
import time
import urllib.parse
from datetime import datetime, timezone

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
"""


# ---------------- formatação ----------------
def fmt_tempo(seg):
    h, r = divmod(int(seg), 3600)
    m, s = divmod(r, 60)
    return f"{h}h{m:02d}min" if h else f"{m}min{s:02d}s"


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

    def vistos(self, discord_id):
        return {r[0] for r in self.db.con.execute(
            "SELECT atividade_id FROM strava_vistos WHERE discord_id=?", (discord_id,))}

    def marcar(self, discord_id, ids):
        self.db.con.executemany("INSERT OR IGNORE INTO strava_vistos VALUES(?, ?)",
                                [(discord_id, i) for i in ids])
        self.db.con.commit()


# ---------------- aviso ----------------
def montar_aviso(a, nome_pessoa):
    emoji, verbo = ESPORTES.get(a.get("sport_type") or a.get("type"), ("🏅", "treinou"))
    km = (a.get("distance") or 0) / 1000
    tempo = a.get("moving_time") or a.get("elapsed_time") or 0
    titulo = f"{emoji} {nome_pessoa} {verbo}" + (f" {km:.2f} km".replace(".", ",") if km >= 0.1 else "")
    url = f"https://www.strava.com/activities/{a['id']}"
    e = discord.Embed(title=titulo[:256], url=url, color=COR,
                      description=f"**{a.get('name', '')}**"[:4000])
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
            await asyncio.sleep(INTERVALO_STRAVA)

    async def checar(self):
        for c in self.strava.contas():
            await self.checar_conta(c)
            await asyncio.sleep(1)
        self.ultima = int(time.time())

    async def checar_conta(self, c, anunciar=True):
        did = c["discord_id"]
        try:
            lista = await self.strava.atividades(c)
        except (StravaErro, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.strava.erros[did] = str(e)
            return
        self.strava.erros.pop(did, None)
        vistos = self.strava.vistos(did)
        novas = [a for a in lista if a["id"] not in vistos]
        self.strava.marcar(did, [a["id"] for a in novas])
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
        e = montar_aviso(a, nome)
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
