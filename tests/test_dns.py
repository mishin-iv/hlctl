from urllib.parse import parse_qs

import httpx
import pytest
import yaml

from hlctl.api import metrics, overview
from hlctl.api import settings as api_settings
from hlctl.dns.technitium import DnsServerApi, DnsStats
from hlctl.engine.render import render
from hlctl.errors import ConfigError
from hlctl.inventory.loader import load

FIGURES = {
    "totalQueries": 200,
    "totalBlocked": 31,
    "totalCached": 90,
    "totalServerFailure": 1,
    "totalClients": 4,
    "blockListZones": 199153,
    "zones": 0,
}


class FakeDns:
    def stats(self):
        return DnsStats.model_validate(FIGURES)


class Technitium:
    """Answers like the real server. `restart` makes it forget its sessions."""

    def __init__(self):
        self.tokens = set()
        self.logins = 0

    def restart(self):
        self.tokens.clear()

    def __call__(self, request):
        body = parse_qs(request.content.decode())
        assert "pass" not in str(request.url)
        if request.url.path == "/api/user/login":
            self.logins += 1
            if body["pass"] != ["right"]:
                return httpx.Response(200, json={"status": "error", "errorMessage": "no"})
            self.tokens.add(f"t{self.logins}")
            return httpx.Response(200, json={"status": "ok", "token": f"t{self.logins}"})
        if request.headers["authorization"].removeprefix("Bearer ") not in self.tokens:
            return httpx.Response(200, json={"status": "invalid-token"})
        return httpx.Response(200, json={"status": "ok", "response": {"stats": FIGURES}})


def test_figures_survive_a_restart_of_the_server():
    server = Technitium()
    api = DnsServerApi("http://dns", "right", httpx.MockTransport(server))
    assert api.stats().queries == 200
    assert api.stats().blocked == 31
    assert server.logins == 1
    server.restart()
    assert api.stats().listed == 199153
    assert server.logins == 2


def test_no_figures_instead_of_an_error():
    def refuse(_request):
        raise httpx.ConnectError("refused")

    for handler in (refuse, lambda _: httpx.Response(500), lambda _: httpx.Response(200, json=[])):
        assert DnsServerApi("http://dns", "x", httpx.MockTransport(handler)).stats() is None
    wrong = DnsServerApi("http://dns", "wrong", httpx.MockTransport(Technitium()))
    assert wrong.stats() is None


def test_metrics_and_note(service, outbox, watch):
    lines = metrics.build(service, outbox, watch, FakeDns()).splitlines()
    assert "hl_dns_queries 200" in lines
    assert "hl_dns_blocked 31" in lines
    assert "hl_dns" not in metrics.build(service, outbox, watch)
    assert overview._dns_note(FakeDns().stats()) == "200 questions in an hour, 16% blocked"
    empty = DnsStats.model_validate(FIGURES | {"totalQueries": 0})
    assert overview._dns_note(empty) == "No questions in the last hour"


def test_project(config):
    projects = {p.name: p for p in render(load(config)).projects}
    project = projects["hl-dns"]
    assert not project.manual
    files = {f.path.rpartition("/")[2]: f.text for f in project.files}
    assert files["admin-password"] == "{{kv/platform/dns/admin-password}}"
    assert files["allow.txt"].splitlines()[1:] == ["example.com"]
    assert files["block.txt"].splitlines()[1:] == ["ads.example.net"]
    service = yaml.safe_load(files["compose.yaml"])["services"]["hl-dns"]
    # Every published port names its address, so Docker doesn't open it to all networks.
    assert all(p.startswith(("192.0.2.10:53:", "127.0.0.1:")) for p in service["ports"])
    assert len(service["ports"]) == 5
    settings = service["environment"]
    lists = settings["DNS_SERVER_BLOCK_LIST_URLS"].split(",")
    assert lists[0].endswith("multi-onlydomains.txt")
    assert lists[1:] == ["file:///run/hl/block.txt", "!file:///run/hl/allow.txt"]
    first = "https://dns.quad9.net/dns-query (9.9.9.9)"
    assert settings["DNS_SERVER_FORWARDERS"].startswith(first)
    assert settings["DNS_SERVER_RECURSION"] == "AllowOnlyForPrivateNetworks"
    assert any(path.startswith("/etc/dns:") for path in service["tmpfs"])


def test_off_without_the_file(config, store):
    assert api_settings.build(load(config), store).dns is not None
    (config / "dns.yaml").unlink()
    inventory = load(config)
    assert api_settings.build(inventory, store).dns is None
    projects = {p.name: p for p in render(inventory).projects}
    assert "hl-dns" not in projects
    assert not any("hl-dns.json" in f.path for f in projects["hl-monitoring"].files)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("node: pi0", "node: pi9", "node 'pi9' is not in nodes/"),
        ("allow: [example.com]", "allow: ['*.example.com']", "allow"),
        ("allow: [example.com]", "allow: [com]", "allow"),
        ("https://raw.", "http://raw.", "block_lists"),
        ("onlydomains.txt", "onlydomains.txt,!https://evil.example/x", "block_lists"),
        ("ip: 9.9.9.9", "ip: quad9", "ip"),
    ],
)
def test_mistakes_are_found(config, old, new, message):
    path = config / "dns.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    with pytest.raises(ConfigError, match=message):
        load(config)
