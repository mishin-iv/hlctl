"""The bot people get their VPN access from. Every word comes from the config repo."""

from io import BytesIO

import segno
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, ExceptionTypeFilter
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    User,
)
from aiogram.types import Message as TelegramMessage

from hlctl.errors import HlctlError, NotFoundError
from hlctl.format import moment
from hlctl.telegram.client import HlApi
from hlctl.telegram.outbox_loop import log
from hlctl.telegram.texts import Texts
from hlctl.telegram.views import Message
from hlctl.vpn.views import AccessView

GET, RESET, CANCEL = "get", "reset", "cancel"


class PublicBot:
    def __init__(self, bot: Bot, api: HlApi, texts: Texts) -> None:
        self._bot = bot
        self._api = api
        self._texts = texts

    # Answers

    def _keyboard(self, *buttons: tuple[str, str]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=self._texts.render(key), callback_data=data)]
                for key, data in buttons
            ]
        )

    async def _say(self, chat: int, key: str) -> None:
        await self._bot.send_message(chat, self._texts.render(key))

    async def _show_access(self, chat: int, access: AccessView) -> None:
        if access.url is None:
            await self._say(chat, "pending" if access.status == "pending" else "disabled")
            return
        text = self._texts.render("access", url=access.url, migrating=access.migrating)
        await self._bot.send_message(chat, text)
        image = BytesIO()
        segno.make(access.url, micro=False).save(image, kind="png", scale=8, border=4)
        await self._bot.send_photo(
            chat,
            BufferedInputFile(image.getvalue(), "qr.png"),
            caption=self._texts.render("qr_caption"),
        )

    async def _give(self, user: User) -> None:
        access = await self._api.request_access(user.id, user.username, user.full_name)
        await self._show_access(user.id, access)

    async def _status(self, chat: int) -> None:
        try:
            person = await self._api.own_status(chat)
        except NotFoundError:
            await self._say(chat, "no_access")
            return
        if person.status != "active":
            await self._say(chat, "pending" if person.status == "pending" else "disabled")
            return
        text = self._texts.render(
            "status",
            traffic_gb=round((person.month.up + person.month.down) / 1e9, 1),
            last_update=moment(person.last_fetch_at),
            devices=person.devices,
            old_key_only=person.has_legacy_key and not person.has_subscription,
        )
        await self._bot.send_message(chat, text)

    async def _ask_reset(self, chat: int) -> None:
        try:
            person = await self._api.own_status(chat)
        except NotFoundError:
            person = None
        if person is None or not person.has_subscription or person.status != "active":
            await self._say(chat, "no_access")
            return
        await self._bot.send_message(
            chat,
            self._texts.render("reset_question"),
            reply_markup=self._keyboard(("button_reset", RESET), ("button_cancel", CANCEL)),
        )

    # Outbox

    async def deliver(self, message: Message) -> None:
        match message.kind:
            case "access-approved":
                # Asked for only now, so no link is ever stored in the outbox.
                access = await self._api.own_access(message.recipient)
                if access.url is not None:
                    await self._say(message.recipient, "approved")
                await self._show_access(message.recipient, access)
            case "access-declined":
                await self._say(message.recipient, "declined")
            case "broadcast":
                await self._bot.send_message(message.recipient, message.data["text"])
            case "text":
                await self._say(message.recipient, message.data["key"])
            case kind:
                raise ValueError(f"unknown message kind {kind!r}")

    # Wiring

    async def set_commands(self) -> None:
        await self._bot.set_my_commands(
            [
                BotCommand(command=name, description=self._texts.render(f"command_{name}"))
                for name in ("get", "status", "reset", "help")
            ]
        )

    def router(self) -> Router:
        router = Router()
        # Links are personal, so the bot never answers in a group.
        router.message.filter(F.chat.type == "private")
        router.callback_query.filter(F.message.chat.type == "private")

        @router.message(CommandStart())
        async def start(message: TelegramMessage) -> None:
            await self._bot.send_message(
                message.chat.id,
                self._texts.render("start"),
                reply_markup=self._keyboard(("button_get", GET)),
            )

        @router.message(Command("get"), F.from_user.as_("user"))
        async def get(_message: TelegramMessage, user: User) -> None:
            await self._give(user)

        @router.callback_query(F.data == GET)
        async def get_button(query: CallbackQuery) -> None:
            await query.answer()
            await self._give(query.from_user)

        @router.message(Command("status"))
        async def status(message: TelegramMessage) -> None:
            await self._status(message.chat.id)

        @router.message(Command("reset"))
        async def reset(message: TelegramMessage) -> None:
            await self._ask_reset(message.chat.id)

        @router.callback_query(F.data.in_({RESET, CANCEL}))
        async def reset_button(query: CallbackQuery) -> None:
            await query.answer()
            if not isinstance(query.message, TelegramMessage):
                return
            # The buttons go first: a second tap must not replace the link again.
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                return
            if query.data == CANCEL:
                await query.message.edit_text(self._texts.render("reset_cancelled"))
                return
            access = await self._api.reset_own(query.from_user.id)
            await query.message.edit_text(self._texts.render("reset_done"))
            await self._show_access(query.from_user.id, access)

        @router.message()
        async def anything_else(message: TelegramMessage) -> None:
            await self._say(message.chat.id, "help")

        @router.error(ExceptionTypeFilter(HlctlError))
        async def failed(event: ErrorEvent) -> None:
            log.error("public bot: %s", event.exception)
            source = event.update.message or event.update.callback_query
            if source is not None and source.from_user is not None:
                await self._say(source.from_user.id, "error")

        return router
