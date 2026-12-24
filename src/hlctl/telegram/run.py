"""Run both bots in one process."""

import asyncio
import logging
import signal
from contextlib import suppress
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from hlctl.errors import HlctlError
from hlctl.telegram.admin_bot import AdminBot
from hlctl.telegram.client import HlApi
from hlctl.telegram.health import configured, heartbeat
from hlctl.telegram.outbox_loop import log, run_outbox
from hlctl.telegram.public_bot import PublicBot
from hlctl.telegram.settings import BotSettings, TelegramSettings
from hlctl.telegram.texts import Texts

RESTART_AFTER = 30
DEFAULTS = DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True)


async def _run_bot(
    name: str, config: BotSettings, settings: TelegramSettings, alive: Path, stop: asyncio.Event
) -> None:
    api = HlApi(settings.api_url, config.api_token.get_secret_value())
    telegram = Bot(config.telegram_token.get_secret_value(), default=DEFAULTS)
    texts = Texts(settings.texts)
    bot = (
        PublicBot(telegram, api, texts)
        if name == "public"
        else AdminBot(telegram, api, texts, settings.admins)
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(bot.router())
    try:
        # Fails here, before anything is sent, if the token is wrong.
        await bot.set_commands()
        polling = asyncio.create_task(
            dispatcher.start_polling(  # pyright: ignore[reportUnknownMemberType]
                telegram,
                handle_signals=False,
                close_bot_session=False,
                tasks_concurrency_limit=20,
                tasks_shutdown_timeout=5,
            )
        )
        outbox = asyncio.create_task(
            run_outbox(api, bot.deliver, heartbeat(alive, name).touch, stop)
        )
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait({polling, outbox, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if not polling.done():
            await dispatcher.stop_polling()
        if not stop.is_set():  # one of the two failed
            outbox.cancel()
            stopping.cancel()
        for result in await asyncio.gather(polling, outbox, stopping, return_exceptions=True):
            if isinstance(result, Exception):
                raise result
    finally:
        await api.close()
        await telegram.session.close()


async def _keep_running(
    name: str, config: BotSettings, settings: TelegramSettings, alive: Path, stop: asyncio.Event
) -> None:
    """A bot that fails starts again and never takes the other one down."""
    while not stop.is_set():
        try:
            await _run_bot(name, config, settings, alive, stop)
        except Exception as exc:
            reason = str(exc).partition("\n")[0][:300]
            log.error("the %s bot stopped: %s: %s", name, type(exc).__name__, reason)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), RESTART_AFTER)


async def _run(settings: TelegramSettings, alive: Path) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)
    async with asyncio.TaskGroup() as tasks:
        for name, config in configured(settings).items():
            tasks.create_task(_keep_running(name, config, settings, alive, stop))


def run(settings: TelegramSettings, alive: Path) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # These log every request, and the Bot API has the token in its URLs.
    for name in ("httpx", "httpcore", "aiohttp", "aiogram.event"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if not configured(settings):
        raise HlctlError("no bot is configured")
    asyncio.run(_run(settings, alive))
