import json

import httpx
import pytest

from hlctl.errors import BackendError, ConfigError
from hlctl.ingress import address
from hlctl.ingress.address import Records, home_address
from hlctl.inventory.loader import load

OLD, NEW = "8.8.4.4", "8.8.8.8"  # has to be a public address


def services(*answers):
    left = list(answers)
    return httpx.MockTransport(lambda request: left.pop(0))


def text(value, status=200):
    return httpx.Response(status, text=value)


class Cloudflare:
    """Just enough of the API. Remembers every change."""

    def __init__(self, *rows):
        self.rows = [
            {"id": str(n), "type": "A", "ttl": 60, "proxied": False, "comment": None} | row
            for n, row in enumerate(rows)
        ]
        self.changed, self.locked = {}, set()
        self.transport = httpx.MockTransport(self.answer)

    def answer(self, request):
        if request.headers["authorization"] != "Bearer TOKEN":
            return self.refuse("Invalid API Token")
        path = request.url.path.removeprefix("/client/v4")
        if request.method == "GET" and path == "/zones":
            known = request.url.params["name"] == "example.org"
            return self.reply([{"id": "z"}] if known else [])
        if request.method == "GET" and path == "/zones/z/dns_records":
            return self.reply([r for r in self.rows if r["type"] == request.url.params["type"]])
        assert request.method == "PATCH"
        row = self.rows[int(path.removeprefix("/zones/z/dns_records/"))]
        if row["name"] in self.locked:
            return self.refuse("This record is locked")
        body = json.loads(request.content)
        self.changed[row["name"]] = body
        row.update(body)
        return self.reply(row)

    @staticmethod
    def reply(result):
        return httpx.Response(200, json={"success": True, "errors": [], "result": result})

    @staticmethod
    def refuse(message):
        body = {"success": False, "errors": [{"message": message}], "result": None}
        return httpx.Response(403, json=body)


def records(cloudflare, zone="example.org", token="TOKEN"):
    return Records(zone, token, cloudflare.transport)


def test_both_services_have_to_agree():
    assert home_address(services(text(f"{NEW}\n"), text(NEW))) == NEW
    for answers, reason in (
        ((text(NEW), text(OLD)), "different"),
        ((text(NEW), text("", 503)), "checkip.amazonaws.com does not answer"),
        ((text("<html>"),), "did not answer with an address"),
        ((text("2001:db8::1"),), "did not answer with an address"),
        ((text("192.168.0.1"), text("192.168.0.1")), "not a public address"),
    ):
        with pytest.raises(BackendError, match=reason):
            home_address(services(*answers))


def test_only_the_named_a_records_move():
    cloudflare = Cloudflare(
        {"name": "example.org", "content": OLD, "ttl": 1},
        {"name": "files.example.org", "content": OLD, "ttl": 1, "proxied": True, "comment": "My"},
        {"name": "other.example.org", "content": OLD},
        {"name": "example.org", "content": "v=spf1 -all", "type": "TXT"},
    )
    names = ["example.org", "files.example.org"]
    with records(cloudflare) as api:
        moves, problems = api.compare(names, NEW)
        assert cloudflare.changed == {}
        assert [str(move) for move in moves] == [
            f"example.org: {OLD} → {NEW}, lifetime 60 s",
            f"files.example.org: {OLD} → {NEW}",
        ]
        assert api.apply(moves) == (moves, {})
        assert problems == {}
        assert api.compare(names, NEW) == ([], {})
    assert cloudflare.changed == {
        "example.org": {"content": NEW, "ttl": 60, "comment": address.COMMENT},
        "files.example.org": {"content": NEW},
    }


def test_unclear_names_are_left_alone():
    twice = {"name": "two.example.org", "content": OLD}
    with records(Cloudflare(twice, twice)) as api:
        moves, problems = api.compare(["two.example.org", "none.example.org"], NEW)
    assert moves == []
    assert list(problems.values()) == [
        "two.example.org has 2 A records instead of one.",
        "none.example.org has no A records instead of one.",
    ]


def test_cloudflare_refuses():
    cloudflare = Cloudflare(
        {"name": "a.example.org", "content": OLD}, {"name": "b.example.org", "content": OLD}
    )
    cloudflare.locked.add("a.example.org")
    with records(cloudflare) as api:
        done, problems = api.apply(api.compare(["a.example.org", "b.example.org"], NEW)[0])
    assert [move.name for move in done] == ["b.example.org"]
    assert "This record is locked" in problems["a.example.org"]
    with pytest.raises(BackendError, match="Invalid API Token"):
        records(cloudflare, token="x").compare([], NEW)
    with pytest.raises(BackendError, match=r"no access to example\.com"):
        records(cloudflare, zone="example.com").compare([], NEW)


def test_names_outside_the_zone_are_refused(config):
    path = config / "ingress.yaml"
    path.write_text(path.read_text().replace("files.example.org]", "notexample.org]"))
    with pytest.raises(ConfigError, match=r"notexample\.org is not in example\.org"):
        load(config)


def test_the_agent_moves_the_records_and_tells_once(monitor, store, monkeypatch):
    store.put("kv/platform/cloudflare/dns-token", "TOKEN")
    cloudflare = Cloudflare(
        {"name": "example.org", "content": OLD}, {"name": "files.example.org", "content": OLD}
    )
    real = Records
    monkeypatch.setattr(address, "home_address", lambda: NEW)
    monkeypatch.setattr(address, "Records", lambda z, t: real(z, t, cloudflare.transport))
    told = []
    monkeypatch.setattr(monitor, "result", lambda result: told.append(result) or len(told) > 1)
    monitor._checks = address_check(monitor)
    for _ in range(6):
        assert monitor.look() == []
    assert set(cloudflare.changed) == {"example.org", "files.example.org"}
    assert len(told) == 2  # the first time hl-api was away
    assert told[1].commit == NEW
    assert f"files.example.org: {OLD} → {NEW}" in told[1].text

    def unsure():
        raise BackendError("no answer")

    monkeypatch.setattr(address, "home_address", unsure)
    found = [monitor.look() for _ in range(20)]
    assert found[0] == []
    assert [p.key for p in found[-1]] == ["address"]


def address_check(monitor):
    """Only this check, without the ones that look at the real machine."""
    built = monitor._build(monitor._inventory)
    only = [check for check in built if check.look == monitor._follow_address]
    assert [(check.every, check.hold) for check in only] == [(5, 3)]
    return type(monitor._checks)(only)


def test_no_check_without_names(monitor, config):
    path = config / "ingress.yaml"
    path.write_text(path.read_text().replace("follow_address:", "#"))
    built = monitor._build(load(config))
    assert all(check.look != monitor._follow_address for check in built)
