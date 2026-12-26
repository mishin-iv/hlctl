import json
import shutil
from pathlib import Path
from threading import Event

import httpx
import pytest
from fakes import FakePanel
from fastapi.testclient import TestClient

from hlctl.api import settings as api_settings
from hlctl.api.db import make_engine, migrate
from hlctl.api.private import create_private_app
from hlctl.api.watch import Watch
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
