import json
import shutil
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fakes import FakePanel
from fastapi.testclient import TestClient

from hlctl.agent import monitor as monitor_module
from hlctl.agent.monitor import Monitor
from hlctl.api import settings as api_settings
from hlctl.api.db import make_engine, migrate
from hlctl.api.private import create_private_app
from hlctl.api.watch import Watch
from hlctl.engine.engine import Engine
from hlctl.engine.host import Host
from hlctl.errors import BackendError
from hlctl.inventory.loader import load
from hlctl.secrets.store import SecretStore
from hlctl.telegram.outbox import Outbox, ScheduleSettings
from hlctl.vpn.service import VpnService
from hlctl.vpn.threexui import Login, ThreexuiBackend

ADMIN = 100000001
DEMO = Path(__file__).parent.parent / "examples" / "demo-config"


@pytest.fixture
def config(tmp_path):
    return Path(shutil.copytree(DEMO, tmp_path / "config"))


@pytest.fixture
def store(tmp_path):
    store = SecretStore(tmp_path / "secrets")
    login = {"username": "admin", "password": "pw", "base_path": "/panel-path/"}
    store.put("kv/platform/threexui/login", json.dumps(login))
    store.put("kv/platform/vpn/reality-public-key", "PUB_key-1")
    store.put("kv/platform/vpn/reality-short-id", "abcd")
    return store


@pytest.fixture
def settings(config, store):
    return api_settings.build(load(config), store)


@pytest.fixture
def panel():
    return FakePanel()


@pytest.fixture
def backend(panel):
    return ThreexuiBackend(
        "https://127.0.0.1:2053",
        3,
        Login("admin", "pw", "/panel-path/"),
        flow="xtls-rprx-vision",
        transport=httpx.MockTransport(panel),
    )


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(tmp_path / "hl.db")
    migrate(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def service(engine, backend):
    return VpnService(engine, backend, "https://example.org/pfx", [ADMIN])


@pytest.fixture
def outbox(engine):
    schedule = ScheduleSettings(
        name="good-morning", cron="0 7 * * *", bot="admin", recipient=55, text="good_morning"
    )
    return Outbox(engine, [ADMIN], [schedule])


@pytest.fixture
def clock(monkeypatch):
    """Set the time the outbox sees."""

    def set_to(moment):
        for module in ("telegram.outbox", "api.watch"):
            monkeypatch.setattr(f"hlctl.{module}.now", lambda: moment)

    return set_to


@pytest.fixture
def watch(engine):
    return Watch(engine, [ADMIN])


@pytest.fixture
def private_api(settings, service, outbox, watch):
    return TestClient(create_private_app(service, outbox, watch, settings.tokens, Event()))


@pytest.fixture
def monitor(config, store, tmp_path, monkeypatch):
    store.put("kv/platform/telegram/admin-token", "2:ADMIN")
    store.put(api_settings.token_secret("agent"), "agent-token")
    link = tmp_path / "current"
    link.symlink_to(config)
    docker = SimpleNamespace(containers=lambda *_: [])
    monitor = Monitor(link, store, docker)
    monitor._engine = Engine(store, docker, Host(tmp_path / "server"))
    monitor._reload()
    monitor.calls, monitor.sent, monitor.down = [], [], False

    class Api:
        def __init__(self, url, token):
            assert token == "agent-token"

        def call(self, method, path, json):
            if monitor.down:
                raise BackendError("hl-api is unreachable")
            monitor.calls.append(path)
            return {"approved": True}

    def post(url, json, timeout):
        assert url == "https://api.telegram.org/bot2:ADMIN/sendMessage"
        monitor.sent.append(json["text"])
        return httpx.Response(200)

    monkeypatch.setattr(monitor_module, "ApiClient", Api)
    monkeypatch.setattr(monitor_module.httpx, "post", post)
    return monitor
