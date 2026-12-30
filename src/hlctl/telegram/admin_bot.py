"""The bot admins manage VPN people with. It answers nobody else."""

from collections.abc import Sequence
from html import escape
from typing import Literal

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, ExceptionTypeFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.types import Message as TelegramMessage

from hlctl.agent.views import ApprovalView
from hlctl.errors import HlctlError, NotFoundError
from hlctl.format import moment, size
from hlctl.telegram.client import HlApi
from hlctl.telegram.outbox_loop import log
from hlctl.telegram.texts import Texts
from hlctl.telegram.views import MAX_BROADCAST, Audience, BroadcastView, Message
from hlctl.vpn.views import PersonView

COMMANDS = {
    "status": "Server, people, traffic and messages",
    "user": "Find someone; without a name, who is waiting",
    "disable": "Switch someone off",
    "enable": "Switch someone on",
    "migration": "Who still uses an old key",
    "broadcast": "Write to VPN users",
    "help": "What this bot can do",
}
AUDIENCES: dict[Audience, str] = {
    "all": "Everyone",
    "legacy_active": "Still on the old key",
    "migrated": "On a new link",
}
MAX_LISTED = 20


class PersonAction(CallbackData, prefix="p"):
    # "ask" shows the confirmation, "show" goes back to the card.
    do: Literal["show", "approve", "decline", "ask", "disable", "enable", "ads_off", "ads_on"]
    id: int


class BroadcastAction(CallbackData, prefix="b"):
    do: Literal["choose", "ask", "send", "cancel"]
    id: int
    audience: Audience = "all"


class ApprovalAction(CallbackData, prefix="a"):
    do: Literal["show", "ask", "apply"]
    id: int


class MuteAction(CallbackData, prefix="m"):
    id: int
    hours: int  # 0: until the problem is gone


class Write(StatesGroup):
    broadcast = State()


def person_name(person: PersonView) -> str:
    name = escape(person.display_name)
    if person.username:
        return f"@{escape(person.username)}" + (f" ({name})" if name else "")
    return name or f"person {person.id}"


def person_card(person: PersonView) -> str:
    keys = [
        k
        for k, on in (("new link", person.has_subscription), ("old key", person.has_legacy_key))
        if on
    ]
    lines = [
        f"<b>{person_name(person)}</b>",
        f"Status: {person.status}{', connected now' if person.online else ''}",
        f"Has: {' and '.join(keys) or 'no key'}",
        f"This month: {size(person.month.up + person.month.down)}",
        f"Known since: {moment(person.created_at)}",
    ]
    if person.has_subscription:
        lines.append(f"Last update: {moment(person.last_fetch_at) or 'never'}")
        if person.last_client_app:
            lines.append(f"App: {escape(person.last_client_app[:60])}")
        lines.append(f"Devices: {person.devices}")
        if person.ad_block:
            lines.append("Ads: blocked")
    if person.telegram_id is None:
        lines.append("Has not written to the bot yet")
    return "\n".join(lines)


def _button(text: str, data: CallbackData) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data.pack())


def person_buttons(person: PersonView) -> InlineKeyboardMarkup:
    if person.status == "pending":
        row = [
            _button("Approve", PersonAction(do="approve", id=person.id)),
            _button("Decline", PersonAction(do="decline", id=person.id)),
        ]
    elif person.status == "disabled":
        row = [_button("Enable", PersonAction(do="enable", id=person.id))]
    else:
        row = [_button("Disable", PersonAction(do="ask", id=person.id))]
        if person.has_subscription and person.ad_block is not None:
            title, do = ("Allow ads", "ads_on") if person.ad_block else ("Block ads", "ads_off")
            row.append(_button(title, PersonAction(do=do, id=person.id)))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def approval_card(approval: ApprovalView) -> str:
    # Telegram takes 4096 characters. GitHub has the whole plan.
    text = approval.text.replace("**", "").replace("`", "")
    short = text[:3000] + ("\n…" if len(text) > 3000 else "")
    return (
        f"<b>A change waits for approval</b>\n\nIt restarts {escape(approval.names)}"
        f" (commit {escape(approval.commit[:7])}).\n\n<pre>{escape(short)}</pre>"
    )


def alert_buttons(alert_id: int) -> InlineKeyboardMarkup:
    row = [
        _button("Mute 1 h", MuteAction(id=alert_id, hours=1)),
        _button("Mute until resolved", MuteAction(id=alert_id, hours=0)),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row])


class AdminBot:
    def __init__(self, bot: Bot, api: HlApi, texts: Texts, admins: Sequence[int]) -> None:
        self._bot = bot
        self._api = api
        self._texts = texts
        self._admins = frozenset(admins)

    # Outbox

    async def deliver(self, message: Message) -> None:
        to = message.recipient
        match message.kind:
            case "access-request":
                person = await self._api.person(message.data["person_id"])
                title = "New access request" if person.status == "pending" else "Access request"
                await self._bot.send_message(
                    to, f"{title}\n\n{person_card(person)}", reply_markup=person_buttons(person)
                )
            case "schedule-failed":
                name, error = escape(message.data["schedule"]), escape(message.data["error"])
                text = f"The scheduled message <b>{name}</b> was not delivered: {error}"
                await self._bot.send_message(to, text)
            case "approval":
                approval = await self._api.approval(message.data["approval_id"])
                if approval.state == "waiting":
                    text, keyboard = self._approval(approval, "show")
                    await self._bot.send_message(to, text, reply_markup=keyboard)
            case "apply-result":
                sign = "✅" if message.data["ok"] else "❌"
                await self._bot.send_message(to, f"{sign} {escape(message.data['text'])}")
            case "alert":
                keyboard = alert_buttons(message.data["alert_id"])
                text = f"⚠️ {escape(message.data['text'])}"
                await self._bot.send_message(to, text, reply_markup=keyboard)
            case "alert-over":
                await self._bot.send_message(to, f"✅ Over: {escape(message.data['text'])}")
            case "text":
                await self._bot.send_message(to, self._texts.render(message.data["key"]))
            case kind:
                raise ValueError(f"unknown message kind {kind!r}")

    # Server

    async def _server(self) -> list[str]:
        server = await self._api.server()
        if server.seen_at is None:
            return []
        lines = [
            "<b>Server</b>",
            f"hlctl {escape(server.version or '?')}, commit {escape((server.applied or '-')[:7])},"
            f" checked {moment(server.seen_at)}",
        ]
        for alert in server.alerts:
            muted = ", muted" if alert.muted else ""
            lines.append(f"⚠️ {escape(alert.text)} (since {moment(alert.since)}{muted})")
        if not server.alerts:
            lines.append("No problems")
        return [*lines, ""]

    @staticmethod
    def _approval(
        approval: ApprovalView, do: Literal["show", "ask"]
    ) -> tuple[str, InlineKeyboardMarkup | None]:
        if approval.state != "waiting":
            ends = {"approved": "Approved. It starts within a minute.", "gone": "Not waiting now."}
            return f"{approval_card(approval)}\n\n{ends[approval.state]}", None
        if do == "show":
            row = [_button("Apply…", ApprovalAction(do="ask", id=approval.id))]
            return approval_card(approval), InlineKeyboardMarkup(inline_keyboard=[row])
        row = [
            _button("Yes, apply", ApprovalAction(do="apply", id=approval.id)),
            _button("Not now", ApprovalAction(do="show", id=approval.id)),
        ]
        question = f"{approval_card(approval)}\n\nApply it now? Connections there will drop."
        return question, InlineKeyboardMarkup(inline_keyboard=[row])

    async def _approve(self, action: ApprovalAction) -> tuple[str, InlineKeyboardMarkup | None]:
        approval = await self._api.approval(action.id)
        if action.do == "apply" and approval.state == "waiting":
            approval = await self._api.approve(action.id)
        return self._approval(approval, "ask" if action.do == "ask" else "show")

    # People

    async def _status(self) -> str:
        people = await self._api.people()
        telegram = await self._api.telegram_status()
        counts = {s: sum(p.status == s for p in people) for s in ("active", "pending", "disabled")}
        lines = [
            *await self._server(),
            "<b>VPN</b>",
            f"{counts['active']} active, {counts['pending']} waiting, "
            f"{counts['disabled']} disabled",
            f"On a new link: {sum(p.has_subscription for p in people)}",
            f"This month: {size(sum(p.month.up + p.month.down for p in people))}",
            "",
            "<b>Messages</b>",
            f"{telegram.waiting} waiting, {telegram.failed_last_day} failed in the last day",
        ]
        for schedule in telegram.schedules:
            last = (
                f"{moment(schedule.last_due)}, {schedule.last_state}" if schedule.last_due else ""
            )
            lines.append(f"{escape(schedule.name)}: {last or 'not due yet'}")
        return "\n".join(lines)

    async def _find(self, chat: int, who: str) -> PersonView | None:
        """One match, or None after telling the admin why there isn't one."""
        found = await self._api.people(who)
        name = who.strip().removeprefix("@").lower()
        exact = [p for p in found if (p.username or "").lower() == name]
        matches = exact or found
        if len(matches) == 1:
            return matches[0]
        if matches:
            await self._list(chat, f"{len(matches)} people match", matches)
        else:
            await self._bot.send_message(chat, f"Nobody matches “{escape(who)}”.")
        return None

    async def _list(self, chat: int, title: str, people: Sequence[PersonView]) -> None:
        rows = [
            [_button(_plain_name(p), PersonAction(do="show", id=p.id))] for p in people[:MAX_LISTED]
        ]
        if len(people) > MAX_LISTED:
            title += f", here are the first {MAX_LISTED}"
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        await self._bot.send_message(chat, title, reply_markup=keyboard)

    async def _show(self, chat: int, person: PersonView) -> None:
        await self._bot.send_message(chat, person_card(person), reply_markup=person_buttons(person))

    async def _act(self, action: PersonAction) -> tuple[str, InlineKeyboardMarkup | None]:
        """Do what a button says and return the new content of its message."""
        person = await self._api.person(action.id)
        if action.do == "ask" and person.status == "active":
            rows = [
                _button("Yes, disable", PersonAction(do="disable", id=person.id)),
                _button("No", PersonAction(do="show", id=person.id)),
            ]
            question = f"{person_card(person)}\n\nDisable every key of this person?"
            return question, InlineKeyboardMarkup(inline_keyboard=[rows])
        # The button may be old: act only if the person is still in the state it was made for.
        fits = {
            "approve": "pending",
            "decline": "pending",
            "disable": "active",
            "enable": "disabled",
            "ads_off": "active",
            "ads_on": "active",
        }
        if fits.get(action.do) == person.status:
            if action.do in {"approve", "enable"}:
                await self._api.activate(person.id)
            elif action.do in {"ads_off", "ads_on"}:
                await self._api.set_ad_block(person.id, action.do == "ads_off")
            else:
                await self._api.disable(person.id)
            person = await self._api.person(person.id)
        return person_card(person), person_buttons(person)

    async def _migration(self) -> str:
        view = await self._api.migration()
        lines = [
            f"On a new link: {len(view.migrated)}",
            f"No traffic for a week: {len(view.idle)}",
            f"Still on the old key: {len(view.legacy_active)}",
        ]
        if view.legacy_active:
            lines.append(escape(", ".join(view.legacy_active[:100])))
        lines += [
            f"Shared old key {escape(name)}: {size(usage.up + usage.down)} in a week"
            for name, usage in view.unowned_legacy.items()
        ]
        return "\n".join(lines)

    # Broadcasts

    @staticmethod
    def _choose(broadcast: BroadcastView) -> InlineKeyboardMarkup:
        rows = [
            [
                _button(
                    f"{title}: {broadcast.reachable[audience]}",
                    BroadcastAction(do="ask", id=broadcast.id, audience=audience),
                )
            ]
            for audience, title in AUDIENCES.items()
            if broadcast.reachable[audience]
        ]
        rows.append([_button("Cancel", BroadcastAction(do="cancel", id=broadcast.id))])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _broadcast(self, action: BroadcastAction) -> tuple[str, InlineKeyboardMarkup | None]:
        if action.do == "cancel":
            return "Cancelled. Nothing was sent.", None
        if action.do == "send":
            sent = await self._api.send_broadcast(action.id, action.audience)
            return f"Sending to {sent.queued} people. /status shows what is left.", None
        broadcast = await self._api.broadcast(action.id)
        if broadcast.audience is not None:
            return "This message was sent already.", None
        if action.do == "choose":
            return "Who should get it?", self._choose(broadcast)
        count = broadcast.reachable[action.audience]
        yes = BroadcastAction(do="send", id=action.id, audience=action.audience)
        back = BroadcastAction(do="choose", id=action.id)
        buttons = [[_button(f"Send to {count}", yes), _button("Back", back)]]
        question = f"Send it to {count} people ({AUDIENCES[action.audience].lower()})?"
        return question, InlineKeyboardMarkup(inline_keyboard=buttons)

    # Wiring

    async def set_commands(self) -> None:
        await self._bot.set_my_commands(
            [BotCommand(command=name, description=text) for name, text in COMMANDS.items()]
        )

    def router(self) -> Router:
        router = Router()
        router.message.filter(F.chat.type == "private", F.from_user.id.in_(self._admins))
        router.callback_query.filter(F.from_user.id.in_(self._admins))

        @router.message(CommandStart())
        @router.message(Command("help"))
        async def help_(message: TelegramMessage, state: FSMContext) -> None:
            await state.clear()
            await message.answer("\n".join(f"/{name}: {text}" for name, text in COMMANDS.items()))

        @router.message(Command("status"))
        async def status(message: TelegramMessage) -> None:
            await message.answer(await self._status())
            waiting = (await self._api.server()).approval
            if waiting is not None:
                text, keyboard = self._approval(waiting, "show")
                await message.answer(text, reply_markup=keyboard)

        @router.message(Command("user"))
        async def user(message: TelegramMessage, command: CommandObject) -> None:
            chat = message.chat.id
            if command.args:
                person = await self._find(chat, command.args)
                if person is not None:
                    await self._show(chat, person)
                return
            waiting = await self._api.people(status="pending")
            if waiting:
                await self._list(chat, f"{len(waiting)} waiting for approval", waiting)
            else:
                await message.answer("Nobody is waiting. To find someone: /user name")

        @router.message(Command("disable", "enable"))
        async def switch(message: TelegramMessage, command: CommandObject) -> None:
            if not command.args:
                await message.answer(f"Who? For example: /{command.command} name")
                return
            person = await self._find(message.chat.id, command.args)
            if person is None:
                return
            do = "ask" if command.command == "disable" else "enable"
            text, keyboard = await self._act(PersonAction(do=do, id=person.id))
            await message.answer(text, reply_markup=keyboard)

        @router.message(Command("migration"))
        async def migration(message: TelegramMessage) -> None:
            await message.answer(await self._migration())

        @router.message(Command("broadcast"))
        async def broadcast(message: TelegramMessage, state: FSMContext) -> None:
            await state.set_state(Write.broadcast)
            await message.answer("Send me the text. Formatting is kept. /help cancels.")

        @router.message(Write.broadcast)
        async def broadcast_text(message: TelegramMessage, state: FSMContext) -> None:
            if not message.text:
                await message.answer("Only text can be sent, without pictures or files.")
                return
            if message.text.startswith("/"):
                await message.answer(
                    "That looks like a command. Send the text, or /help to cancel."
                )
                return
            text = message.html_text
            if len(text) > MAX_BROADCAST:
                await message.answer("That is too long. Please shorten it.")
                return
            await state.clear()
            draft = await self._api.draft_broadcast(text)
            await message.answer("This is how it will look:")
            await message.answer(draft.text)
            await message.answer("Who should get it?", reply_markup=self._choose(draft))

        @router.callback_query(PersonAction.filter())
        async def person_button(query: CallbackQuery, callback_data: PersonAction) -> None:
            await query.answer()
            await self._replace(query, *await self._act(callback_data))

        @router.callback_query(ApprovalAction.filter())
        async def approval_button(query: CallbackQuery, callback_data: ApprovalAction) -> None:
            await query.answer()
            await self._replace(query, *await self._approve(callback_data))

        @router.callback_query(MuteAction.filter())
        async def mute_button(query: CallbackQuery, callback_data: MuteAction) -> None:
            await query.answer()
            alert = await self._api.mute(callback_data.id, callback_data.hours or None)
            how = "for 1 h" if callback_data.hours else "until it is over"
            await self._replace(query, f"⚠️ {escape(alert.text)}\n\nMuted {how}.", None)

        @router.callback_query(BroadcastAction.filter())
        async def broadcast_button(query: CallbackQuery, callback_data: BroadcastAction) -> None:
            await query.answer()
            await self._replace(query, *await self._broadcast(callback_data))

        @router.error(ExceptionTypeFilter(HlctlError))
        async def failed(event: ErrorEvent) -> None:
            log.error("admin bot: %s", event.exception)
            source = event.update.message or event.update.callback_query
            if source is not None and source.from_user is not None:
                missing = isinstance(event.exception, NotFoundError)
                text = "Not found" if missing else "That did not work"
                reason = escape(str(event.exception)[:500])
                await self._bot.send_message(source.from_user.id, f"{text}: {reason}")

        return router

    @staticmethod
    async def _replace(
        query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None
    ) -> None:
        if isinstance(query.message, TelegramMessage):
            try:
                await query.message.edit_text(text, reply_markup=keyboard)
            except TelegramBadRequest as exc:
                if "not modified" not in str(exc):
                    raise


def _plain_name(person: PersonView) -> str:
    return f"@{person.username}" if person.username else person.display_name or str(person.id)
