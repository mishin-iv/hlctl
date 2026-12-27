"""Both bots against the real hl-api, a fake 3x-ui and aiogram's fake Telegram."""

import asyncio
from threading import Event

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage, SendPhoto
from aiogram.test import Blueprint, BotTestEnvironment
from conftest import ADMIN

from hlctl.agent.views import ApplyResult, Problem, Report, Waiting
from hlctl.api.private import create_private_app
from hlctl.api.settings import token_secret
from hlctl.errors import NotFoundError
from hlctl.inventory.loader import load
from hlctl.telegram import outbox_loop
from hlctl.telegram.admin_bot import (
    AdminBot,
    ApprovalAction,
    BroadcastAction,
    MuteAction,
    PersonAction,
)
from hlctl.telegram.client import HlApi
from hlctl.telegram.outbox_loop import attempt, run_outbox
from hlctl.telegram.public_bot import PublicBot
from hlctl.telegram.run import DEFAULTS
from hlctl.telegram.texts import Texts
from hlctl.telegram.views import Message

ZOE = 4242


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def texts(config):
    return Texts(load(config).texts)


@pytest.fixture
def connect(settings, service, outbox, watch, store):
    app = create_private_app(service, outbox, watch, settings.tokens, Event())

    def client(name):
        token = store.get(token_secret(name))
        return HlApi("http://hl-api", token, transport=httpx.ASGITransport(app))

    return client


def telegram(*users):
    blueprint = Blueprint(default=DEFAULTS)
    for user_id, username in users:
        user = blueprint.add_user("Zoe <3", username=username, id=user_id)
        blueprint.add_private_chat(user)
    return BotTestEnvironment(blueprint)


@pytest.fixture
def public(connect, texts):
    env = telegram((ZOE, "zoe"))
    bot = PublicBot(env.bot, connect("public-bot"), texts)
    env.dispatcher.include_router(bot.router())
    env.hl = bot
    yield env
    env.dispose_sync()


@pytest.fixture
def admin(connect, texts):
    env = telegram((ADMIN, "boss"), (ZOE, "zoe"))
    bot = AdminBot(env.bot, connect("admin-bot"), texts, [ADMIN])
    env.dispatcher.include_router(bot.router())
    env.hl = bot
    yield env
    env.dispose_sync()


async def flush(env, api):
    """One round of the outbox."""
    results = []
    for message in await api.pending(wait=0):
        delivery = await attempt(env.hl.deliver, message)
        await api.report(message.id, delivery)
        results.append(delivery.result)
    return results


def said(env, chat=ZOE):
    return [m.text or m.caption for m in env.chat(chat).messages if m.from_user.is_bot]


def buttons(env, chat=ZOE):
    markup = env.chat(chat).messages[-1].reply_markup
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


async def test_new_person_from_request_to_link(public, admin, connect):
    zoe, boss = public.user(ZOE).in_(ZOE), admin.user(ADMIN).in_(ADMIN)
    await zoe.send("/start")
    await zoe.click("get")
    await zoe.send("/get")
    assert said(public)[-2:] == ["Your request is waiting for approval. I will write to you."] * 2

    assert await flush(admin, connect("admin-bot")) == ["sent"]  # one notice, not two
    notice = said(admin, ADMIN)[-1]
    assert notice.startswith("New access request\n\n@zoe (Zoe <3)")
    assert buttons(admin, ADMIN) == ["Approve", "Decline"]
    person = (await connect("admin-bot").people("zoe"))[0]
    await boss.click(PersonAction(do="approve", id=person.id).pack())
    assert "Status: active" in said(admin, ADMIN)[-1]
    assert buttons(admin, ADMIN) == ["Disable"]

    assert await flush(public, connect("public-bot")) == ["sent"]
    approved, access, qr = said(public)[-3:]
    assert approved == "Your access is ready."
    assert "https://example.org/pfx/" in access
    assert "old profile" not in access
    assert qr.startswith("Or scan")
    assert public.calls.last(SendPhoto).photo.data.startswith(b"\x89PNG")
    # The bot knows only the Telegram ID here and must not lose the name.
    assert (await connect("admin-bot").people("zoe"))[0].display_name == "Zoe <3"


async def test_decline_and_old_buttons(public, admin, connect):
    boss = admin.user(ADMIN).in_(ADMIN)
    await public.user(ZOE).in_(ZOE).send("/get")
    await flush(admin, connect("admin-bot"))
    notice = admin.chat(ADMIN).messages[-1]
    person = (await connect("admin-bot").people("zoe"))[0]
    await boss.click(PersonAction(do="decline", id=person.id).pack())
    assert await flush(public, connect("public-bot")) == ["sent"]
    assert said(public)[-1] == "Sorry, your request was declined."
    # Another admin's copy of the notice still has its buttons.
    text, _ = await admin.hl._act(PersonAction(do="approve", id=person.id))
    assert "Status: disabled" in text
    assert notice.message_id
    await public.user(ZOE).in_(ZOE).send("/get")
    assert said(public)[-1] == "Your access is switched off."


async def test_old_key_owner_switches_alone_and_resets(public, service, panel):
    panel.seed("zoe")
    service.import_legacy("cli")
    zoe = public.user(ZOE).in_(ZOE)
    await zoe.send("/get")
    first = said(public)[-2]
    assert "Your old profile still works" in first
    await zoe.send("/status")
    assert said(public)[-1] == "This month: 0.0 GB\nLast update: never\nDevices: 0"

    await zoe.send("/reset")
    assert buttons(public) == ["Replace the link", "Cancel"]
    await zoe.click("cancel")
    assert said(public)[-1] == "Nothing was changed."
    assert buttons(public) == []
    await zoe.send("/reset")
    await zoe.click("reset")
    done, second, _ = said(public)[-3:]
    assert done == "Done. The old link no longer works."
    assert "https://example.org/pfx/" in second
    assert second != first


async def test_public_bot_without_access_or_api(public, panel, service):
    zoe = public.user(ZOE).in_(ZOE)
    for command in ("/status", "/reset"):
        await zoe.send(command)
        assert said(public)[-1].startswith("You don't have a link yet")
    await zoe.send("hi")
    assert said(public)[-1].startswith("/get: your link")
    panel.seed("zoe")
    service.import_legacy("cli")
    panel.down = True
    await zoe.send("/get")
    assert said(public)[-1].startswith("Something went wrong")


async def test_admin_bot_ignores_everyone_else(admin, connect):
    zoe = admin.user(ZOE).in_(ZOE)
    for text in ("/start", "/status", "/user", "/broadcast", "hello"):
        await zoe.send(text)
    assert said(admin) == []


async def test_admin_finds_and_switches_people(admin, service):
    boss = admin.user(ADMIN).in_(ADMIN)
    service.add_person("Ann", 1, "ann", "cli")
    service.add_person("Anna", 2, "anna", "cli")
    await boss.send("/user nobody")
    assert said(admin, ADMIN)[-1] == "Nobody matches “nobody”."
    await boss.send("/user nn")
    assert buttons(admin, ADMIN) == ["@ann", "@anna"]
    await boss.send("/disable @ann")  # an exact username wins over a part of one
    assert said(admin, ADMIN)[-1].endswith("Disable every key of this person?")
    ann = service.people("ann")[0]
    await boss.click(PersonAction(do="disable", id=ann.id).pack())
    assert service.person(ann.id).status == "disabled"
    await boss.send("/enable @ann")
    assert service.person(ann.id).status == "active"
    await boss.send("/user")
    assert said(admin, ADMIN)[-1].startswith("Nobody is waiting")
    await boss.send("/status")
    assert "2 active, 0 waiting, 0 disabled" in said(admin, ADMIN)[-1]
    await boss.send("/migration")
    assert said(admin, ADMIN)[-1].startswith("On a new link: 0")


async def test_admin_blocks_ads(admin, service):
    boss = admin.user(ADMIN).in_(ADMIN)
    ann = service.add_person("Ann", 1, "ann", "cli")
    await boss.send("/user @ann")
    assert buttons(admin, ADMIN) == ["Disable"]  # not set up on this server
    service._ad_blocking = True
    await boss.send("/user @ann")
    assert buttons(admin, ADMIN) == ["Disable", "Block ads"]
    await boss.click(PersonAction(do="ads_off", id=ann.id).pack())
    assert service.person(ann.id).ad_block is True
    text, keyboard = await admin.hl._act(PersonAction(do="show", id=ann.id))
    assert "Ads: blocked" in text
    assert keyboard.inline_keyboard[0][1].text == "Allow ads"
    await boss.click(PersonAction(do="ads_on", id=ann.id).pack())
    assert service.person(ann.id).ad_block is False


async def test_broadcast(admin, public, service, connect):
    service.add_person("Zoe", ZOE, "zoe", "cli")
    boss = admin.user(ADMIN).in_(ADMIN)
    await boss.send("/broadcast")
    await boss.send("/status")  # a command is still a command
    await boss.send("Maintenance <tonight> & tomorrow")
    preview, question = said(admin, ADMIN)[-2:]
    assert preview == "Maintenance <tonight> & tomorrow"
    assert question == "Who should get it?"
    assert buttons(admin, ADMIN)[0] == "Everyone: 1"
    await boss.click(BroadcastAction(do="ask", id=1, audience="all").pack())
    assert buttons(admin, ADMIN) == ["Send to 1", "Back"]
    assert await flush(public, connect("public-bot")) == []
    await boss.click(BroadcastAction(do="send", id=1, audience="all").pack())
    assert said(admin, ADMIN)[-1].startswith("Sending to 1 people")
    assert await flush(public, connect("public-bot")) == ["sent"]
    assert said(public)[-1] == "Maintenance <tonight> & tomorrow"


async def test_scheduled_text_and_failure_notice(admin):
    message = Message(id=1, recipient=ADMIN, kind="text", data={"key": "good_morning"})
    assert (await attempt(admin.hl.deliver, message)).result == "sent"
    assert said(admin, ADMIN)[-1] == "Good morning!"
    data = {"schedule": "good-morning", "error": "<timeout>"}
    message = Message(id=2, recipient=ADMIN, kind="schedule-failed", data=data)
    assert (await attempt(admin.hl.deliver, message)).result == "sent"
    assert said(admin, ADMIN)[-1].endswith("good-morning was not delivered: <timeout>")


async def test_approval_and_alerts(admin, connect, watch, clock):
    boss, api = admin.user(ADMIN).in_(ADMIN), connect("admin-bot")
    waiting = Waiting(
        commit="abcdef123", plan="p", names="hl-xhttp", text="- **update** `<x>`" * 400
    )
    report = Report(version="0.3.0", applied="1234567890", waiting=waiting, problems=[])
    watch.report(report)
    assert await flush(admin, api) == ["sent"]
    assert "It restarts hl-xhttp (commit abcdef1)" in said(admin, ADMIN)[-1]
    assert buttons(admin, ADMIN) == ["Apply…"]
    await boss.click(ApprovalAction(do="ask", id=1).pack())
    assert buttons(admin, ADMIN) == ["Yes, apply", "Not now"]
    assert not watch.report(report).approved
    await boss.click(ApprovalAction(do="apply", id=1).pack())
    assert said(admin, ADMIN)[-1].endswith("Approved. It starts within a minute.")
    assert watch.report(report).approved

    problem = Problem(key="swap", text="Swap is <90>% full.")
    watch.result(ApplyResult(commit="abcdef123", ok=True, text="Applied."))
    watch.report(Report(version="0.3.0", applied="1234567890", problems=[problem]))
    assert await flush(admin, api) == ["sent", "sent"]
    assert said(admin, ADMIN)[-2:] == ["✅ Applied.", "⚠️ Swap is <90>% full."]
    await boss.click(MuteAction(id=1, hours=0).pack())
    assert "Muted until it is over." in said(admin, ADMIN)[-1]
    await boss.send("/status")
    status = said(admin, ADMIN)[-1]
    assert "hlctl 0.3.0, commit 1234567, checked" in status
    assert "Swap is <90>% full. (since" in status
    assert ", muted)" in status
    watch.report(Report(version="0.3.0", problems=[]))
    await flush(admin, api)
    assert said(admin, ADMIN)[-1] == "✅ Over: Swap is <90>% full."
    with pytest.raises(NotFoundError, match="this alert is over"):
        await api.mute(1, 1)


async def test_status_shows_what_waits(admin, watch):
    boss = admin.user(ADMIN).in_(ADMIN)
    waiting = Waiting(commit="abc", plan="p", names="hl-xhttp", text="x")
    watch.report(Report(version="0.3.0", waiting=waiting, problems=[]))
    await boss.send("/status")
    assert "No problems" in said(admin, ADMIN)[-2]
    assert buttons(admin, ADMIN) == ["Apply…"]


async def test_how_failures_are_reported(public):
    broadcast = Message(id=1, recipient=ZOE, kind="broadcast", data={"text": "hi"})
    with public.blocked(chat_id=ZOE):
        assert (await attempt(public.hl.deliver, broadcast)).result == "blocked"
    method = SendMessage(chat_id=ZOE, text="hi")

    async def flood(_message):
        raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=30)

    async def offline(_message):
        raise TelegramNetworkError(method=method, message="timeout")

    delivery = await attempt(flood, broadcast)
    assert (delivery.result, delivery.retry_after) == ("retry", 30)
    assert (await attempt(offline, broadcast)).result == "retry"
    strange = Message(id=1, recipient=ZOE, kind="nonsense", data={})
    assert (await attempt(public.hl.deliver, strange)).result == "failed"


class ShakyApi:
    """Hands out one message until it is confirmed, and loses the first report."""

    def __init__(self, stop):
        self.stop = stop
        self.reports = []

    async def pending(self):
        if len(self.reports) == 2:
            self.stop.set()
            await asyncio.sleep(60)
        return [Message(id=7, recipient=1, kind="text", data={})]

    async def report(self, message_id, delivery):
        self.reports.append((message_id, delivery.result))
        if len(self.reports) == 1:
            raise outbox_loop.HlctlError("gone")


async def test_a_lost_report_does_not_send_twice(monkeypatch):
    monkeypatch.setattr(outbox_loop, "RETRY", 0)
    stop, delivered, beats = asyncio.Event(), [], []

    async def deliver(message):
        delivered.append(message.id)

    api = ShakyApi(stop)
    await asyncio.wait_for(run_outbox(api, deliver, lambda: beats.append(1), stop), 5)
    assert delivered == [7]
    assert api.reports == [(7, "sent"), (7, "sent")]
    assert beats
