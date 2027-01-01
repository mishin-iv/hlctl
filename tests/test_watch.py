from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN

from hlctl.agent.views import ApplyResult, Problem, Report, Waiting
from hlctl.api.settings import token_secret
from hlctl.errors import ConflictError

START = datetime(2026, 12, 26, 12, tzinfo=UTC)
DISK, SWAP = Problem(key="disk:/", text="Disk / is full."), Problem(key="swap", text="Swap.")


def report(*problems, waiting=None):
    return Report(version="0.3.0", problems=list(problems), waiting=waiting)


def change(plan="p1", commit="c1"):
    return Waiting(commit=commit, plan=plan, names="hl-xhttp", text="- update")


@pytest.fixture
def at(clock):
    def move(**after):
        clock(START + timedelta(**after))

    move()
    return move


@pytest.fixture
def told(outbox):
    """The kinds and texts of new messages."""
    seen = set()

    def new():
        found = [m for m in outbox.pending("admin", 100) if m.id not in seen]
        seen.update(m.id for m in found)
        assert {m.recipient for m in found} <= {ADMIN}
        return [(m.kind, m.data.get("text")) for m in found]

    return new


def test_alert_once_then_every_four_hours_then_over(watch, told, at):
    watch.report(report(DISK))
    watch.report(report(DISK, SWAP))
    assert told() == [("alert", DISK.text), ("alert", SWAP.text)]
    at(hours=3)
    watch.report(report(DISK, SWAP))
    assert told() == []
    at(hours=4)
    watch.report(report(DISK))
    assert told() == [("alert-over", SWAP.text), ("alert", DISK.text)]
    watch.report(report())
    watch.report(report())
    assert told() == [("alert-over", DISK.text)]


def test_mute(watch, told, at):
    watch.report(report(DISK, SWAP))
    disk, swap = watch.status().alerts
    assert watch.mute(disk.id, 6).muted
    assert watch.mute(swap.id, None).muted
    told()
    at(hours=5)
    watch.report(report(DISK, SWAP))
    assert told() == []
    at(hours=7)
    watch.report(report(DISK, SWAP))
    assert told() == [("alert", DISK.text)]
    watch.report(report(DISK))
    assert told() == [("alert-over", SWAP.text)]


def test_silent_agent(watch, told, at):
    watch.tick()  # an agent that was never there is not missing
    watch.report(report())
    at(minutes=19)
    watch.tick()
    assert told() == []
    at(minutes=21)
    watch.tick()
    watch.tick()
    assert told() == [("alert", "The hlctl agent on the server is silent.")]
    watch.report(report())
    assert told() == [("alert-over", "The hlctl agent on the server is silent.")]


def test_approval_is_for_one_plan(watch, told, at):
    assert not watch.report(report(waiting=change())).approved
    watch.report(report(waiting=change()))
    assert told() == [("approval", None)]
    watch.report(report(waiting=change("p2")))
    assert told() == [("approval", None)]
    with pytest.raises(ConflictError, match="not waiting any more"):
        watch.approve(1, "admin-bot")
    assert not watch.report(report(waiting=change("p2"))).approved
    watch.approve(2, "admin-bot")
    watch.approve(2, "admin-bot")
    assert watch.report(report(waiting=change("p2"))).approved
    watch.report(report())
    assert watch.approval(2).state == "gone"
    assert watch.status().approval is None


def test_forgotten_approval(watch, told, at):
    watch.report(report(waiting=change()))
    told()
    at(hours=25)
    watch.report(report(waiting=change()))
    ((kind, text),) = told()
    assert kind == "alert"
    assert text.startswith("A change is waiting for approval: hl-xhttp.")
    watch.approve(1, "cli")
    watch.report(report(waiting=change()))
    assert [kind for kind, _ in told()] == ["alert-over"]


def test_result_is_told_once(watch, told, at):
    for _ in range(2):
        watch.result(ApplyResult(commit="c1", ok=True, text="Applied."))
    assert told() == [("apply-result", "Applied.")]


def test_the_admins_hear_of_every_move_once(watch, told):
    for ip in (
        "8.8.8.8",
        "8.8.8.8",
        "8.8.4.4",
        "8.8.8.8",
    ):  # a repeated message, then there and back
        watch.result(ApplyResult(topic="address", commit=ip, ok=True, text=ip))
    assert told() == [("apply-result", ip) for ip in ("8.8.8.8", "8.8.4.4", "8.8.8.8")]


def test_scopes_over_http(private_api, store):
    def call(client, method, path, body=None):
        headers = {"authorization": "Bearer " + store.get(token_secret(client))}
        return private_api.request(method, path, json=body, headers=headers)

    body = report(DISK, waiting=change()).model_dump()
    assert call("agent", "PUT", "/v1/agent/report", body).json() == {"approved": False}
    assert call("admin-bot", "PUT", "/v1/agent/report", body).status_code == 403
    for client in ("agent", "public-bot"):
        assert call(client, "POST", "/v1/approvals/1/approve").status_code == 403
        assert call(client, "GET", "/v1/vpn/people").status_code == 403
        assert call(client, "GET", "/v1/agent/status").status_code == 403
    assert call("admin-bot", "POST", "/v1/approvals/1/approve").json()["state"] == "approved"
    assert call("agent", "PUT", "/v1/agent/report", body).json() == {"approved": True}
    assert call("admin-bot", "POST", "/v1/approvals/9/approve").status_code == 404
    result = {"commit": "c", "ok": True, "text": "x"}
    assert call("agent", "POST", "/v1/agent/results", result).status_code == 204
