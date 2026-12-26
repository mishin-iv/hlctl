from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN
from sqlalchemy import text

from hlctl.api import settings as api_settings
from hlctl.api.db import make_engine, migrate, now
from hlctl.errors import ConflictError, NotFoundError
from hlctl.telegram.outbox import last_due
from hlctl.telegram.views import Delivery

SEVEN = datetime(2026, 1, 5, 7, 0, tzinfo=UTC)


def kinds(outbox, bot):
    return [(m.recipient, m.kind) for m in outbox.pending(bot, 50)]


def confirm(outbox, bot, result="sent", **more):
    for message in outbox.pending(bot, 50):
        outbox.report(bot, message.id, Delivery(result=result, **more))


def test_new_person_is_announced_once_and_told_the_answer(service, outbox):
    service.request_access(7, "eve", "Eve")
    service.request_access(7, "eve", "Eve")
    (notice,) = outbox.pending("admin", 50)
    assert (notice.recipient, notice.kind) == (ADMIN, "access-request")
    service.activate(notice.data["person_id"], "admin-bot")
    assert kinds(outbox, "public") == [(7, "access-approved")]


def test_declined_person_is_told_and_a_disabled_one_is_not(service, outbox):
    service.request_access(7, "eve", "Eve")
    service.disable(1, "admin-bot")
    assert kinds(outbox, "public") == [(7, "access-declined")]
    confirm(outbox, "public")
    service.activate(1, "admin-bot")
    service.disable(1, "admin-bot")
    assert kinds(outbox, "public") == []


def test_old_key_owner_causes_no_messages(service, panel, outbox):
    panel.seed("alice", tg="7")
    service.import_legacy("cli")
    assert service.request_access(7, "alice", "Alice").url
    assert kinds(outbox, "admin") == kinds(outbox, "public") == []


def test_nothing_is_queued_when_the_change_fails(service, panel, outbox):
    service.request_access(7, "eve", "Eve")
    panel.down = True
    with pytest.raises(Exception, match=r"refused|unreachable"):
        service.activate(1, "admin-bot")
    assert kinds(outbox, "public") == []


def test_failed_delivery_waits_longer_each_time_and_then_stops(service, outbox, clock):
    service.request_access(7, "eve", "Eve")
    start = now()
    waits = []
    for _ in range(3):
        moment = start + timedelta(minutes=30 * len(waits))
        clock(moment)
        confirm(outbox, "admin", "retry", error="timeout")
        wait = 0
        while not kinds(outbox, "admin"):
            wait += 5
            clock(moment + timedelta(seconds=wait))
        waits.append(wait)
    assert waits == [10, 20, 40]
    clock(start + timedelta(hours=25))
    confirm(outbox, "admin", "retry", error="timeout")
    assert kinds(outbox, "admin") == []
    assert outbox.status().failed_last_day == 1


def test_telegram_decides_the_wait_when_it_is_longer(service, outbox, clock):
    service.request_access(7, "eve", "Eve")
    start = now()
    confirm(outbox, "admin", "retry", retry_after=3600)
    clock(start + timedelta(minutes=59))
    assert kinds(outbox, "admin") == []
    clock(start + timedelta(minutes=61))
    assert len(kinds(outbox, "admin")) == 1


def test_a_bot_cant_touch_the_other_bots_messages(service, outbox):
    service.request_access(7, "eve", "Eve")
    (notice,) = outbox.pending("admin", 1)
    with pytest.raises(NotFoundError):
        outbox.report("public", notice.id, Delivery(result="sent"))
    outbox.report("admin", notice.id, Delivery(result="sent"))
    outbox.report("admin", notice.id, Delivery(result="failed"))  # a repeated report is ignored
    assert outbox.status().failed_last_day == 0


# Schedules


def test_last_due():
    assert last_due("0 7 * * *", SEVEN) == SEVEN
    assert last_due("0 7 * * *", SEVEN - timedelta(seconds=1)) == SEVEN - timedelta(days=1)
    assert last_due("0 7 * * *", SEVEN + timedelta(seconds=30, microseconds=5)) == SEVEN


def test_scheduled_message_goes_out_once_a_day(outbox, clock):
    sent = []
    moment = SEVEN - timedelta(minutes=5)
    while moment < SEVEN + timedelta(days=2):
        clock(moment)
        outbox.tick()
        for message in outbox.pending("admin", 50):
            sent.append((moment, message.recipient, message.data["key"]))
            outbox.report("admin", message.id, Delivery(result="sent"))
        moment += timedelta(minutes=5)
    assert sent == [
        (SEVEN, 55, "good_morning"),
        (SEVEN + timedelta(days=1), 55, "good_morning"),
    ]


def test_short_downtime_is_caught_up_and_a_long_one_is_not(outbox, clock):
    clock(SEVEN + timedelta(minutes=50))
    outbox.tick()
    assert len(outbox.pending("admin", 50)) == 1
    clock(SEVEN + timedelta(days=1, minutes=61))
    outbox.tick()  # yesterday's message expired, today's is too late
    assert kinds(outbox, "admin") == [(ADMIN, "schedule-failed")]
    (view,) = outbox.status().schedules
    assert (view.last_due, view.last_state) == (SEVEN, "failed")


def test_old_messages_are_forgotten(outbox, clock):
    clock(SEVEN)
    outbox.tick()
    confirm(outbox, "admin")
    clock(SEVEN + timedelta(days=31, hours=5))
    outbox.tick()
    (view,) = outbox.status().schedules
    assert view.last_due is None


# Broadcasts


def test_broadcast(service, panel, outbox):
    for number, name in enumerate(("alice", "bob", "carol"), start=1):
        panel.seed(name, tg=str(number))
    service.import_legacy("cli")
    panel.traffic["alice"] = [5, 5]
    service.request_access(2, "bob", "Bob")
    panel.traffic[panel.clients[-1]["email"]] = [5, 5]
    service.record_traffic()

    draft = outbox.draft("<b>Hello</b>", "admin-bot")
    assert draft.reachable == {"all": 3, "legacy_active": 1, "migrated": 1}
    assert kinds(outbox, "public") == []
    assert outbox.send(draft.id, "all").queued == 3
    with pytest.raises(ConflictError):
        outbox.send(draft.id, "all")

    first, *rest = outbox.pending("public", 50)
    assert first.data == {"text": "<b>Hello</b>"}
    outbox.report("public", first.id, Delivery(result="blocked"))
    for message in rest:
        outbox.report("public", message.id, Delivery(result="sent"))
    after = outbox.broadcast(draft.id)
    assert (after.queued, after.sent, after.failed) == (0, 2, 1)
    assert after.reachable["all"] == 2

    service.request_access(1, "alice", "Alice")  # she wrote to the bot again
    assert outbox.broadcast(draft.id).reachable["all"] == 3


def test_disabled_and_waiting_people_get_no_broadcast(service, outbox):
    service.request_access(7, "eve", "Eve")
    service.add_person("Max", 8, None, "cli")
    service.disable(2, "cli")
    assert outbox.draft("x", "cli").reachable["all"] == 0


# Upgrade


def test_upgrade_keeps_the_data(tmp_path):
    from importlib.resources import files

    from alembic import command
    from alembic.config import Config

    engine = make_engine(tmp_path / "old.db")
    config = Config()
    config.set_main_option("script_location", str(files("hlctl.api") / "migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0001")
        connection.execute(
            text(
                "INSERT INTO person (id, telegram_id, display_name, source, status, created_at)"
                " VALUES (1, 7, 'Eve', 'legacy', 'active', '2026-01-01 00:00:00.000000')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO client (id, person_id, uuid, email, kind, enabled, created_at,"
                " seen_up, seen_down) VALUES (1, 1, 'eve', 'eve', 'legacy', 1,"
                " '2026-01-01 00:00:00.000000', 5, 6)"
            )
        )
    migrate(engine)
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT display_name, bot_blocked_at, seen_down FROM person JOIN client")
        ).one()
    assert tuple(row) == ("Eve", None, 6)
    engine.dispose()


# Over HTTP


def test_outbox_over_http(private_api, store, service):
    def auth(name):
        return {"authorization": "Bearer " + store.get(api_settings.token_secret(name))}

    service.request_access(7, "eve", "Eve")
    assert private_api.get("/v1/telegram/outbox", headers=auth("public-bot")).json() == []
    assert private_api.get("/v1/telegram/outbox", headers=auth("cli")).status_code == 403
    (notice,) = private_api.get("/v1/telegram/outbox?wait=5", headers=auth("admin-bot")).json()
    path = f"/v1/telegram/outbox/{notice['id']}"
    body = {"result": "sent"}
    assert private_api.patch(path, json=body, headers=auth("public-bot")).status_code == 404
    assert private_api.patch(path, json=body, headers=auth("admin-bot")).status_code == 204
    assert private_api.get("/v1/telegram/status", headers=auth("admin-bot")).json()["waiting"] == 0
    draft = private_api.post(
        "/v1/vpn/broadcasts", json={"text": "hi"}, headers=auth("admin-bot")
    ).json()
    path = f"/v1/vpn/broadcasts/{draft['id']}/send"
    everyone = {"audience": "all"}
    answers = [
        private_api.post(path, json=everyone, headers=auth(name)).status_code
        for name in ("public-bot", "admin-bot", "admin-bot")
    ]
    assert answers == [403, 200, 409]
