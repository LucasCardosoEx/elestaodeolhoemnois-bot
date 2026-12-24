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

    def vistos(self, discord_id):
        return {r[0] for r in self.db.con.execute(
            "SELECT atividade_id FROM strava_vistos WHERE discord_id=?", (discord_id,))}

    def marcar(self, discord_id, ids):
        self.db.con.executemany("INSERT OR IGNORE INTO strava_vistos VALUES(?, ?)",
                                [(discord_id, i) for i in ids])
        self.db.con.commit()


# ---------------- aviso ----------------
def montar_aviso(a, nome_pessoa, cidade=None):
    emoji, verbo = ESPORTES.get(a.get("sport_type") or a.get("type"), ("🏅", "treinou"))
    km = (a.get("distance") or 0) / 1000
    tempo = a.get("moving_time") or a.get("elapsed_time") or 0
    titulo = f"{emoji} {nome_pessoa} {verbo}" + (f" {km:.2f} km".replace(".", ",") if km >= 0.1 else "")
    url = f"https://www.strava.com/activities/{a['id']}"
    e = discord.Embed(title=titulo[:256], url=url, color=COR,
                      description=(f"**{a.get('name', '')}**" + (f"\n📍 {cidade}" if cidade else ""))[:4000])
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
        cidade = await self.strava.cidade(a.get("start_latlng"))
        e = montar_aviso(a, nome, cidade)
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

    @grupo.command(name="checar-agora", description="Força uma checagem do Strava agora (admins)")
    async def checar(self, it: discord.Interaction):
        if not it.user.guild_permissions.manage_guild:
            return await responder(it, "Só quem gerencia o servidor pode fazer isso.")
        await it.response.defer(ephemeral=True)
        await self.bot.strava_tracker.checar()
        erros = "\n".join(f"• <@{d}>: {m}" for d, m in self.strava.erros.items())
        await responder(it, "✅ Checagem feita." + (f"\nProblemas:\n{erros}" if erros else ""))
