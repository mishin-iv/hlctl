import base64
import json
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from hlctl.api import metrics, overview
from hlctl.api import public as public_module
from hlctl.api import settings as api_settings
from hlctl.api.public import create_public_app
from hlctl.dns.technitium import DnsServerApi, DnsStats
from hlctl.engine.render import render
from hlctl.errors import ConfigError, ConflictError
from hlctl.inventory.loader import load
from hlctl.vpn import service as service_module
from hlctl.vpn.service import VpnService
from hlctl.vpn.xray import tcp_config, xhttp_config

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


# Ad blocking for VPN users


@pytest.fixture
def ads(config, store):
    path = config / "vpn" / "xray.yaml"
    more = """
tcp: {site: 'www.example.org:443'}
xhttp: {path: {ref: kv/platform/vpn/xhttp-path}}
block_sites: ["geosite:category-gov-ru"]
"""
    path.write_text(path.read_text() + more)
    store.put("kv/platform/vpn/xhttp-path", "/secret")
    before = load(config)
    path.write_text(path.read_text() + "ad_blocking: {address: 94.140.14.14}\n")
    return before.vpn, load(config)


def test_servers_open_one_address_only(ads, store):
    before, after = ads
    for build in (tcp_config, xhttp_config):
        old, new = build(before, store).root, build(after.vpn, store).root
        first, *others = new["routing"]["rules"]
        assert first == {"ip": ["94.140.14.14"], "port": 53, "outboundTag": "dns"}
        assert others == old["routing"]["rules"]
        assert others[0]["ip"][0] == "geoip:private"
        *same, dns = new["outbounds"]
        assert same == old["outbounds"]
        assert dns["settings"]["redirect"] == "127.0.0.1:53"
        allowed, rest = dns["settings"]["finalRules"]
        assert allowed == {"action": "allow", "ip": ["127.0.0.1"], "port": 53}
        assert rest == {"action": "block"}


def test_one_person_chooses(ads, store, engine, backend, tmp_path, monkeypatch):
    settings = api_settings.build(ads[1], store)
    service = VpnService(engine, backend, "https://example.org/pfx", ad_blocking=True)
    monkeypatch.setattr(public_module, "now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    public = TestClient(create_public_app(settings, engine, service, tmp_path))
    people = [service.add_person(name, i, None, "cli") for i, name in enumerate("ab", 1)]
    tokens = [service.access(p.id).url.rsplit("/", 1)[1] for p in people]

    def profile(token):
        answer = public.get(f"/{settings.subscription.prefix}/{token}")
        return json.loads(base64.b64decode(answer.headers["routing"].rpartition("/")[2]))

    normal = profile(tokens[0])
    assert people[0].ad_block is False
    monkeypatch.setattr(service_module, "now", lambda: datetime(2026, 2, 1, tzinfo=UTC))
    assert service.set_ad_block(people[0].id, True, "cli").ad_block is True
    blocking = profile(tokens[0])
    assert (blocking["RemoteDNSType"], blocking["RemoteDNSIP"]) == ("DoU", "94.140.14.14")
    assert int(blocking["LastUpdated"]) > int(normal["LastUpdated"])
    assert profile(tokens[1]) == normal
    # Happ takes a profile only when it is newer, also on the way back.
    monkeypatch.setattr(service_module, "now", lambda: datetime(2026, 3, 1, tzinfo=UTC))
    service.set_ad_block(people[0].id, False, "cli")
    back = profile(tokens[0])
    assert int(back["LastUpdated"]) > int(blocking["LastUpdated"])
    assert back | {"LastUpdated": ""} == normal | {"LastUpdated": ""}


def test_not_offered_without_the_setting(service):
    person = service.add_person("Ann", 1, None, "cli")
    assert person.ad_block is None
    with pytest.raises(ConflictError):
        service.set_ad_block(person.id, True, "cli")


def test_needs_the_dns_server(ads, config):
    (config / "dns.yaml").unlink()
    with pytest.raises(ConfigError, match=r"ad_blocking needs dns\.yaml"):
        load(config)


@pytest.mark.parametrize("address", ["192.168.0.1", "127.0.0.1", "2a10:50c0::ad1:ff", "x"])
def test_address_must_be_public(ads, config, address):
    path = config / "vpn" / "xray.yaml"
    path.write_text(path.read_text().replace("94.140.14.14", f"'{address}'"))
    with pytest.raises(ConfigError, match="address"):
        load(config)
