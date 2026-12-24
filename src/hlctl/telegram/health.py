"""Health of the bots. Runs every minute, so it does not load aiogram."""

import time
from pathlib import Path

from hlctl.errors import HlctlError
from hlctl.telegram.settings import BotSettings, TelegramSettings

MAX_SILENCE = 180


def configured(settings: TelegramSettings) -> dict[str, BotSettings]:
    bots = {"public": settings.public, "admin": settings.admin}
    return {name: bot for name, bot in bots.items() if bot is not None}


def heartbeat(folder: Path, name: str) -> Path:
    return folder / f"hl-telegram-{name}.alive"


def check_health(settings: TelegramSettings, alive: Path) -> None:
    """A bot is healthy if it asked hl-api for messages in the last minutes."""
    for name in configured(settings):
        path = heartbeat(alive, name)
        if not path.exists() or time.time() - path.stat().st_mtime > MAX_SILENCE:
            raise HlctlError(f"the {name} bot has not reached hl-api lately")
