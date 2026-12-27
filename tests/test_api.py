import base64
import json
import sqlite3
from base64 import urlsafe_b64decode
from urllib.parse import parse_qs, urlsplit

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi.testclient import TestClient

from hlctl.api import settings as api_settings
from hlctl.api.backup import backup
from hlctl.api.db import Base
from hlctl.api.public import create_public_app
from hlctl.errors import HlctlError
from hlctl.inventory.loader import load
from hlctl.vpn.subscription import header_text
from hlctl.vpn.xray import tcp_config, xhttp_config


@pytest.fixture
def public(settings, engine, service, tmp_path):
    (tmp_path / "geo").mkdir()
    return TestClient(create_public_app(settings, engine, service, tmp_path / "geo"))


def auth(store, name):
    return {"authorization": "Bearer " + store.get(api_settings.token_secret(name))}


def subscribe(service):
    service.add_person("Alex", 1, None, "cli")
    return service.request_access(1, None, "Alex").url.rsplit("/", 1)[1]


def test_subscription_answer(public, settings, service, panel):
    token = subscribe(service)
    panel.traffic[panel.clients[0]["email"]] = [100, 200]
    service.record_traffic()
    path = f"/{settings.subscription.prefix}/{token}"
    answer = public.get(path, headers={"user-agent": "Happ/3.1", "x-hwid": "phone-1"})
    assert answer.status_code == 200
    link = urlsplit(base64.b64decode(answer.text).decode())
    assert (link.scheme, link.netloc) == ("vless", panel.clients[0]["id"] + "@vpn.example.org:443")
    assert link.fragment == "Demo%20VPN"
    assert parse_qs(link.query) == {
        "type": ["tcp"],
        "security": ["reality"],
        "pbk": ["PUB_key-1"],
        "fp": ["chrome"],
        "sni": ["example.org"],
        "sid": ["abcd"],
        "spx": ["/"],
        "flow": ["xtls-rprx-vision"],
    }
    assert "spx=%2F" in link.query
    assert answer.headers["profile-title"] == "Demo VPN"
    assert answer.headers["profile-update-interval"] == "6"
    assert answer.headers["subscription-userinfo"] == "upload=100; download=200; total=0; expire=0"
    assert answer.headers["cache-control"] == "no-store"
    assert "announce" not in answer.headers

    kind, _, encoded = answer.headers["routing"].rpartition("/")
    assert kind == "happ://routing/onadd"
    profile = json.loads(base64.b64decode(encoded))
    assert profile["GlobalProxy"] == "true"
    assert profile["DirectIp"] == ["geoip:private"]
    assert profile["Geoipurl"].endswith(f"/{settings.subscription.prefix}/geo/geoip.dat")
    assert int(profile["LastUpdated"]) > 1_700_000_000

    seen = service.own_status(1)
    assert (seen.last_client_app, seen.devices) == ("Happ/3.1", 1)
    public.get(path, headers={"x-hwid": "phone-1"})
    public.get(path, headers={"x-hwid": "tv"})
    assert service.own_status(1).devices == 2


def test_disabled_person_gets_an_empty_list_with_a_message(public, settings, service):
    token = subscribe(service)
    service.disable(service.own_status(1).id, "cli")
    answer = public.get(f"/{settings.subscription.prefix}/{token}")
    assert (answer.status_code, answer.text) == (200, "")
    assert answer.headers["announce"] == "Access is disabled. Write to the bot."


def test_every_miss_looks_the_same(public, settings):
    prefix = settings.subscription.prefix
    for path in ("/", "/docs", "/openapi.json", "/x/y", f"/{prefix}/wrong", f"/{prefix}/geo/x"):
        answer = public.get(path)
        assert (path, answer.status_code, answer.content) == (path, 404, b"")
    assert public.get(f"/{prefix}/geo/geoip.dat").status_code == 404
    assert public.post(f"/{prefix}/wrong").status_code == 404


def test_geo_file(public, settings, tmp_path):
    (tmp_path / "geo" / "geoip.dat").write_bytes(b"data")
    assert public.get(f"/{settings.subscription.prefix}/geo/geoip.dat").content == b"data"


def test_last_updated_moves_only_with_the_profile(settings, engine, monkeypatch):
    from datetime import UTC, datetime

    from hlctl.api import public

    monkeypatch.setattr(public, "now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    first = public.RoutingLinks(engine, settings).link()
    monkeypatch.setattr(public, "now", lambda: datetime(2026, 2, 1, tzinfo=UTC))
    assert public.RoutingLinks(engine, settings).link() == first
    routing = settings.subscription.routing.model_copy(update={"direct_ip": ["geoip:nl"]})
    changed = settings.model_copy(
        update={"subscription": settings.subscription.model_copy(update={"routing": routing})}
    )
    assert public.RoutingLinks(engine, changed).link() != first


def test_scopes(private_api, store):
    assert private_api.get("/v1/vpn/people").status_code in {401, 403}
    assert (
        private_api.get("/v1/vpn/people", headers={"authorization": "Bearer x"}).status_code == 401
    )
    for path in ("/v1/vpn/people", "/v1/vpn/migration"):
        assert private_api.get(path, headers=auth(store, "public-bot")).status_code == 403
        assert private_api.get(path, headers=auth(store, "admin-bot")).status_code == 200
    body = {"telegram_id": 5, "username": "zoe", "name": "Zoe"}
    assert private_api.post("/v1/vpn/self", json=body, headers=auth(store, "admin-bot")).is_error
    answer = private_api.post("/v1/vpn/self", json=body, headers=auth(store, "public-bot"))
    assert answer.json()["status"] == "pending"


def test_admin_flow_over_http(private_api, store, panel):
    headers = auth(store, "cli")
    made = private_api.post("/v1/vpn/people", json={"name": "Al"}, headers=headers)
    assert made.status_code == 201
    base = f"/v1/vpn/people/{made.json()['id']}"
    url = private_api.get(base + "/access", headers=headers).json()["url"]
    assert url.startswith("https://example.org/pfx/")
    assert private_api.post(base + "/reset", headers=headers).json()["url"] != url
    assert private_api.post(base + "/disable", headers=headers).status_code == 204
    assert private_api.post(base + "/reset", headers=headers).status_code == 409
    assert private_api.get("/v1/vpn/people/999", headers=headers).status_code == 404
    panel.down = True
    assert private_api.post(base + "/activate", headers=headers).status_code == 502


def test_settings_file(settings, store, tmp_path):
    path = tmp_path / "api.json"
    api_settings.write(settings, path, None)
    api_settings.write(settings, path, None)
    assert path.stat().st_mode & 0o777 == 0o400
    assert api_settings.read(path, api_settings.ApiSettings) == settings
    assert store.get(api_settings.token_secret("cli")) not in path.read_text()


def test_bad_login_secret_is_not_quoted(config, store):
    from hlctl.inventory.loader import load

    store.put("kv/platform/threexui/login", "hunter2")
    with pytest.raises(HlctlError) as error:
        api_settings.build(load(config), store)
    assert "hunter2" not in str(error.value)


def test_migrations_match_the_models(engine):
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_backup_keeps_the_newest(service, engine, tmp_path):
    service.request_access(1, "a", "A")
    target = tmp_path / "nas"
    with pytest.raises(HlctlError, match="mounted"):
        backup(tmp_path / "hl.db", target, 7)
    target.mkdir()
    for day in range(1, 10):
        (target / f"hl-202001{day:02}.db").touch()
    copy = backup(tmp_path / "hl.db", target, 7)
    names = sorted(p.name for p in target.iterdir())
    assert len(names) == 7
    assert names[0] == "hl-20200104.db"
    assert copy.stat().st_mode & 0o777 == 0o600
    assert sqlite3.connect(copy).execute("select count(*) from person").fetchone() == (1,)


def test_header_text():
    assert header_text("Plain") == "Plain"
    assert header_text("Привет") == "base64:0J/RgNC40LLQtdGC"


def test_extra_servers(config, store, engine, service, tmp_path, panel):
    path = config / "vpn" / "xray.yaml"
    extra = """
extra_servers:
  - {name: Mobile 1, fingerprint: firefox}
  - {name: Mobile 2, fingerprint: firefox, transport: xhttp}
"""
    path.write_text(path.read_text() + extra)
    with pytest.raises(HlctlError, match="xhttp"):
        load(config)
    section = """xhttp:
  path: {ref: kv/platform/vpn/xhttp-path}
  shared_uuid: {ref: kv/platform/vpn/xhttp-uuid}
block_ip: ["geoip:ru"]
"""
    path.write_text(path.read_text() + section)
    store.put("kv/platform/vpn/xhttp-path", "/secret")
    store.put("kv/platform/vpn/xhttp-uuid", "shared-uuid")
    settings = api_settings.build(load(config), store)
    public = TestClient(create_public_app(settings, engine, service, tmp_path))
    token = subscribe(service)
    path = f"/{settings.subscription.prefix}/{token}"
    main, mobile, xhttp = base64.b64decode(public.get(path).text).decode().split("\n")
    own = panel.clients[0]["id"]
    assert (urlsplit(main).username, urlsplit(main).fragment) == (own, "Demo%20VPN")
    assert (urlsplit(mobile).username, urlsplit(mobile).fragment) == (own, "Mobile%201")
    assert mobile.replace("fp=firefox", "fp=chrome").split("#")[0] == main.split("#")[0]
    query = parse_qs(urlsplit(xhttp).query)
    assert urlsplit(xhttp).username == own
    assert (query["type"], query["path"], query["fp"]) == (["xhttp"], ["/secret"], ["firefox"])
    assert "flow" not in query

    server = xhttp_config(load(config).vpn, store).root
    assert server["inbounds"][0]["settings"]["clients"] == [
        {"id": "shared-uuid", "email": "shared"}
    ]
    assert server["routing"]["rules"][0]["ip"] == ["geoip:private", "geoip:ru"]

    service.disable(service.own_status(1).id, "cli")
    assert public.get(path).text == ""


def test_own_reality_server(config, store):
    path = config / "vpn" / "xray.yaml"
    path.write_text(path.read_text() + "tcp: {site: 'www.example.org:443'}\n")
    before = api_settings.build(load(config), store)
    assert before.tcp
    assert before.link.public_key == "PUB_key-1"  # not listed yet

    path.write_text(path.read_text().replace(":443'", ":443', listed: true"))
    link = api_settings.build(load(config), store).link
    server = tcp_config(load(config).vpn, store).root["inbounds"][0]
    reality = server["streamSettings"]["realitySettings"]
    assert reality["dest"] == "www.example.org:443"
    assert reality["serverNames"] == [link.server_name]
    assert reality["shortIds"] == [link.short_id]
    assert "fallbacks" not in server["settings"]
    private = X25519PrivateKey.from_private_bytes(urlsafe_b64decode(reality["privateKey"] + "="))
    public = private.public_key().public_bytes_raw()
    assert urlsafe_b64decode(link.public_key + "=") == public
