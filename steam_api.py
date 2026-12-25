import asyncio
import logging
import re
import time

import aiohttp

log = logging.getLogger("steam")

API = "https://api.steampowered.com"
LOJA = "https://store.steampowered.com"
COMUNIDADE = "https://steamcommunity.com"


class SteamError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def tem_family_share(dados_loja: dict) -> bool:
    """Procura a categoria "Family Sharing" na página do jogo na loja."""
    for c in dados_loja.get("categories") or []:
        desc = str(c.get("description", "")).lower()
        if "family shar" in desc:
            return True
        if c.get("id") == 62 and not desc:
            return True
    return False


def extrair_perfil(texto: str):
    """Aceita link /profiles/<id>, link /id/<nome>, SteamID64 ou só o nome personalizado."""
    t = texto.strip().rstrip("/")
    m = re.search(r"steamcommunity\.com/profiles/(\d{17})", t)
    if m:
        return "id", m.group(1)
    m = re.search(r"steamcommunity\.com/id/([^/?#]+)", t)
    if m:
        return "vanity", m.group(1)
    if re.fullmatch(r"7656\d{13}", t):
        return "id", t
    return "vanity", t


def extrair_appid(texto: str):
    m = re.search(r"store\.steampowered\.com/app/(\d+)", texto) or re.fullmatch(r"\s*(\d+)\s*", texto)
    return int(m.group(1)) if m else None


def header_padrao(appid) -> str:
    return f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg"


class Steam:
    def __init__(self, chave: str):
        self.chave = chave
        self.session: aiohttp.ClientSession | None = None
        self._lock_loja = asyncio.Lock()
        self._ultima_loja = 0.0

    async def iniciar(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25),
            headers={"User-Agent": "SteamAtividadesBot/1.0 (Discord)"},
        )

    async def fechar(self):
        if self.session:
            await self.session.close()

    async def _req(self, metodo, url, params=None, data=None, texto=False):
        ultimo = None
        for tentativa in range(3):
            try:
                async with self.session.request(metodo, url, params=params, data=data) as r:
                    if r.status == 429:
                        await asyncio.sleep(15 * (tentativa + 1))
                        ultimo = SteamError("muitas requisições (429)", 429)
                        continue
                    if r.status >= 500:
                        await asyncio.sleep(3)
                        ultimo = SteamError(f"erro do servidor ({r.status})", r.status)
                        continue
                    if r.status >= 400:
                        raise SteamError(f"HTTP {r.status}", r.status)
                    if texto:
                        return await r.text()
                    return await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo = SteamError(f"falha de conexão: {e!r}")
                await asyncio.sleep(2)
        raise ultimo

    async def _api(self, caminho, **params):
        params["key"] = self.chave
        return await self._req("GET", f"{API}/{caminho}", params=params)

    # ---------- perfis ----------
    async def resolver_perfil(self, texto: str):
        tipo, valor = extrair_perfil(texto)
        if tipo == "id":
            return valor
        d = await self._api("ISteamUser/ResolveVanityURL/v1/", vanityurl=valor)
        r = d.get("response", {})
        return r.get("steamid") if r.get("success") == 1 else None

    async def resumos(self, steamids):
        if not steamids:
            return []
        d = await self._api("ISteamUser/GetPlayerSummaries/v2/", steamids=",".join(steamids))
        return d.get("response", {}).get("players", [])

    # ---------- biblioteca / conquistas ----------
    async def jogos(self, steamid):
        """Lista de jogos, ou None se a biblioteca estiver privada."""
        d = await self._api(
            "IPlayerService/GetOwnedGames/v1/",
            steamid=steamid, include_appinfo=1, include_played_free_games=1,
        )
        r = d.get("response") or {}
        if "games" not in r:
            return None
        return r["games"]

    async def conquistas_jogador(self, steamid, appid):
        try:
            d = await self._api(
                "ISteamUserStats/GetPlayerAchievements/v1/", steamid=steamid, appid=appid, l="brazilian"
            )
        except SteamError as e:
            if e.status in (400, 403):  # jogo sem conquistas ou perfil privado
                return None
            raise
        ps = d.get("playerstats") or {}
        return ps.get("achievements") if ps.get("success") else None

    async def schema_conquistas(self, appid) -> dict:
        try:
            d = await self._api("ISteamUserStats/GetSchemaForGame/v2/", appid=appid, l="brazilian")
        except SteamError:
            return {}
        lista = ((d.get("game") or {}).get("availableGameStats") or {}).get("achievements") or []
        return {a["name"]: a for a in lista}

    # ---------- prints ----------
    async def screenshots(self, steamid):
        """Prints públicos, mais novos primeiro. None = não deu pra consultar agora."""
        try:
            d = await self._api(
                "IPublishedFileService/GetUserFiles/v1/",
                steamid=steamid, appid=0, filetype=4, numperpage=20, return_short_description=1,
            )
            det = (d.get("response") or {}).get("publishedfiledetails") or []
            prints = [self._normalizar_print(x) for x in det if x.get("file_url")]
            if prints:
                return sorted(prints, key=lambda s: s["quando"], reverse=True)
        except SteamError as e:
            log.debug("GetUserFiles falhou (%s), tentando pela página do perfil", e)
        return await self._screenshots_pela_pagina(steamid)

    async def _screenshots_pela_pagina(self, steamid):
        url = (f"{COMUNIDADE}/profiles/{steamid}/screenshots/"
               "?appid=0&sort=newestfirst&browsefilter=myfiles&view=grid")
        try:
            html = await self._req("GET", url, texto=True)
        except SteamError:
            return None
        ids = list(dict.fromkeys(re.findall(r"filedetails/\?id=(\d+)", html)))[:20]
        if not ids:
            return []
        data = {"itemcount": len(ids)}
        for i, pid in enumerate(ids):
            data[f"publishedfileids[{i}]"] = pid
        try:
            d = await self._req("POST", f"{API}/ISteamRemoteStorage/GetPublishedFileDetails/v1/", data=data)
        except SteamError:
            return None
        det = (d.get("response") or {}).get("publishedfiledetails") or []
        prints = [self._normalizar_print(x) for x in det if x.get("result") == 1 and x.get("file_url")]
        return sorted(prints, key=lambda s: s["quando"], reverse=True)

    @staticmethod
    def _normalizar_print(x):
        appid = x.get("consumer_appid") or x.get("consumer_app_id")
        pid = str(x.get("publishedfileid"))
        return {
            "id": pid,
            "appid": int(appid) if appid else None,
            "imagem": x.get("file_url"),
            "legenda": (x.get("title") or x.get("short_description") or x.get("description") or "").strip(),
            "quando": int(x.get("time_created") or 0),
            "pagina": f"{COMUNIDADE}/sharedfiles/filedetails/?id={pid}",
        }

    async def baixar(self, url, limite_bytes):
        """Baixa uma imagem. None se falhar ou passar do limite."""
        try:
            async with self.session.get(url) as r:
                if r.status != 200 or (r.content_length or 0) > limite_bytes:
                    return None
                dados = await r.read()
                return dados if len(dados) <= limite_bytes else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    # ---------- wishlist ----------
    async def wishlist(self, steamid):
        d = await self._api("IWishlistService/GetWishlist/v1/", steamid=steamid)
        return (d.get("response") or {}).get("items") or []

    # ---------- loja ----------
    async def _loja(self, caminho, **params):
        async with self._lock_loja:  # a loja limita ~200 req / 5 min
            espera = 1.6 - (time.monotonic() - self._ultima_loja)
            if espera > 0:
                await asyncio.sleep(espera)
            try:
                return await self._req("GET", f"{LOJA}/{caminho}", params=params)
            finally:
                self._ultima_loja = time.monotonic()

    async def detalhes_jogo(self, appid):
        d = await self._loja("api/appdetails", appids=appid, cc="br", l="english")
        info = (d or {}).get(str(appid)) or {}
        return info.get("data") if info.get("success") else None

    async def precos(self, appids):
        """{appid: price_overview} de vários jogos de uma vez (a loja aceita lista com filters=price_overview)."""
        resultado = {}
        lista = [str(a) for a in appids]
        for i in range(0, len(lista), 100):
            try:
                d = await self._loja("api/appdetails", appids=",".join(lista[i:i + 100]),
                                     filters="price_overview", cc="br")
            except SteamError:
                continue
            for appid, info in (d or {}).items():
                dados = (info or {}).get("data")
                if (info or {}).get("success") and isinstance(dados, dict) and dados.get("price_overview"):
                    resultado[int(appid)] = dados["price_overview"]
        return resultado

    async def raridade_conquistas(self, appid) -> dict:
        """{apiname: % de jogadores que têm a conquista} (dado público, não precisa de chave)."""
        try:
            d = await self._req("GET", f"{API}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/",
                                params={"gameid": appid})
        except SteamError:
            return {}
        lista = ((d or {}).get("achievementpercentages") or {}).get("achievements") or []
        out = {}
        for a in lista:
            try:
                out[a["name"]] = float(a["percent"])
            except (KeyError, TypeError, ValueError):
                pass
        return out

    async def buscar_jogo(self, termo):
        d = await self._loja("api/storesearch/", term=termo, cc="BR", l="english")
        itens = (d or {}).get("items") or []
        return itens[0]["id"] if itens else None
