import logging
import os

from dotenv import load_dotenv

load_dotenv()

import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import commands  # noqa: E402

from comandos import Comandos, responder  # noqa: E402
from db import DB  # noqa: E402
from steam_api import Steam  # noqa: E402
from strava import Strava, StravaCmds, StravaTracker  # noqa: E402
from tracker import Tracker  # noqa: E402

os.makedirs("data", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("data/bot.log", encoding="utf-8")],
    force=True,
)
log = logging.getLogger("bot")

TOKEN = os.getenv("DISCORD_TOKEN")
STEAM_API_KEY = os.getenv("STEAM_API_KEY")
GUILD_ID = os.getenv("GUILD_ID")


class SteamBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default(),
                         help_command=None)
        self.db = DB(os.getenv("BANCO", "data/bot.db"))
        self.steam = Steam(STEAM_API_KEY)
        self.tracker = Tracker(self)
        self.strava = Strava(self.db)
        self.strava_tracker = StravaTracker(self)

    async def setup_hook(self):
        await self.steam.iniciar()
        await self.strava.iniciar()
        await self.add_cog(Comandos(self))
        await self.add_cog(StravaCmds(self))
        self.tree.on_error = self.erro_comando
        try:
            if GUILD_ID:
                guild = discord.Object(int(GUILD_ID.strip()))
                self.tree.copy_global_to(guild=guild)
                sincronizados = await self.tree.sync(guild=guild)
            else:
                sincronizados = await self.tree.sync()
            log.info("%d comandos sincronizados", len(sincronizados))
        except ValueError:
            log.error("GUILD_ID inválido no .env (tem que ser só números): %r", GUILD_ID)
        except discord.Forbidden:
            log.error("Sem acesso ao servidor %s: o GUILD_ID está errado ou o bot não foi adicionado "
                      "com o escopo applications.commands", GUILD_ID)
        except Exception:
            log.exception("Falha ao registrar os comandos")
        self.tracker.iniciar()
        self.strava_tracker.iniciar()

    async def erro_comando(self, it: discord.Interaction, erro: app_commands.AppCommandError):
        log.exception("erro no comando", exc_info=erro)
        try:
            await responder(it, "❌ Deu erro nesse comando. Olha o log do bot.")
        except discord.HTTPException:
            pass

    async def on_ready(self):
        log.info("Conectado como %s", self.user)

    async def close(self):
        await self.steam.fechar()
        await self.strava.fechar()
        await super().close()


if __name__ == "__main__":
    if not TOKEN or not STEAM_API_KEY:
        raise SystemExit("Preencha DISCORD_TOKEN e STEAM_API_KEY no arquivo .env")
    try:
        SteamBot().run(TOKEN.strip(), log_handler=None)
    except Exception:
        log.exception("O bot parou por causa deste erro")
        raise
