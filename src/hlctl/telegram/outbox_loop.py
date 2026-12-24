"""Take messages from hl-api, send them, confirm each one."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)

from hlctl.errors import HlctlError, NotFoundError
from hlctl.telegram.client import HlApi
from hlctl.telegram.views import Delivery, Message

log = logging.getLogger("hlctl.telegram")

PAUSE = 0.05  # at most 20 messages a second; Telegram allows about 30
RETRY = 5


async def attempt(deliver: Callable[[Message], Awaitable[None]], message: Message) -> Delivery:
    try:
        await deliver(message)
    except TelegramRetryAfter as exc:
        return Delivery(result="retry", error="flood limit", retry_after=min(exc.retry_after, 3600))
    except (TelegramNetworkError, TelegramServerError) as exc:
        return Delivery(result="retry", error=str(exc)[:200])
    except TelegramForbiddenError as exc:
        return Delivery(result="blocked", error=str(exc)[:200])
    except (TelegramBadRequest, TelegramNotFound) as exc:
        gone = "chat not found" in str(exc).lower()
        return Delivery(result="blocked" if gone else "failed", error=str(exc)[:200])
    except TelegramAPIError as exc:
        return Delivery(result="retry", error=str(exc)[:200])
    except NotFoundError as exc:
        return Delivery(result="failed", error=str(exc)[:200])
    except HlctlError as exc:
        return Delivery(result="retry", error=str(exc)[:200])
    except Exception as exc:
        # One broken message must not stop the ones behind it.
        log.exception("message %s (%s)", message.id, message.kind)
        return Delivery(result="failed", error=repr(exc)[:200])
    return Delivery(result="sent")


async def run_outbox(
    api: HlApi,
    deliver: Callable[[Message], Awaitable[None]],
    beat: Callable[[], None],
    stop: asyncio.Event,
) -> None:
    """Runs until `stop` is set, and never stops between sending and confirming."""
    # Sent but not confirmed, because hl-api went away in between. Not sent again.
    unconfirmed: dict[int, Delivery] = {}
    stopping = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            messages = await _poll(api, stopping)
            if messages is None:
                await _sleep(RETRY, stopping)
                continue
            for message in messages:
                if stop.is_set():
                    return
                delivery = unconfirmed.get(message.id) or await attempt(deliver, message)
                unconfirmed[message.id] = delivery
                try:
                    await api.report(message.id, delivery)
                except HlctlError as exc:
                    log.warning("outbox: %s", exc)
                    await _sleep(RETRY, stopping)
                    break
                del unconfirmed[message.id]
                await _sleep(max(PAUSE, delivery.retry_after), stopping)
            else:
                beat()
    finally:
        stopping.cancel()


async def _poll(api: HlApi, stopping: asyncio.Task[bool]) -> list[Message] | None:
    """The next messages, none when stopping, None if hl-api can't be reached."""
    poll = asyncio.create_task(api.pending())
    try:
        await asyncio.wait({poll, stopping}, return_when=asyncio.FIRST_COMPLETED)
        return poll.result() if poll.done() else []
    except HlctlError as exc:
        log.warning("outbox: %s", exc)
        return None
    finally:
        if not poll.done():
            poll.cancel()
            await asyncio.wait({poll})


async def _sleep(seconds: float, stopping: asyncio.Task[bool]) -> None:
    await asyncio.wait({stopping}, timeout=seconds)
