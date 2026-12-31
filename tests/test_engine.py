import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from typer.testing import CliRunner

from hlctl import __version__
from hlctl.api import settings as api_settings
from hlctl.cli import main
from hlctl.engine import engine as engine_module
from hlctl.engine.docker import Container
from hlctl.engine.engine import ApplyError, Engine
from hlctl.engine.host import Host
from hlctl.engine.render import render
from hlctl.engine.template import Placeholders, fill
from hlctl.errors import ConfigError, ConflictError, SecretError
from hlctl.inventory.loader import load
from hlctl.telegram import settings as telegram_settings

API = "/var/lib/hl/run/hl-api/api.json"
COMPOSE = "/srv/hl/platform/hl-api/compose.yaml"
PASSWORD = 'p"w\\{{kv/platform/x}}ü'


class FakeDocker:
    """Runs what the compose files say. Images in `broken` never get healthy."""

    def __init__(self):
        self.running, self.log, self.broken, self.on_up = {}, [], set(), lambda name: None

    def containers(self, compose_project=None):
        return [c for n, c in self.running.items() if compose_project in (None, n)]

    def pull(self, image):
        self.log.append(f"pull {image}")

    def up(self, compose_file, recreate):
        document = yaml.safe_load(compose_file.read_text())
        name, service = document["name"], next(iter(document["services"].values()))
        self.log.append(f"up {name}")
        labels = service.get("labels", {})
        self.running[name] = Container(
            name=name,
            project=labels.get("hl.project"),
            config=labels.get("hl.config"),
            image=service["image"],
            running=True,
            health="unhealthy" if labels.get("hl.config") in self.broken else "healthy",
            started=datetime.now(UTC) - timedelta(minutes=1),
        )
        self.on_up(name)

    def stop(self, compose_file):
        self.log.append(f"stop {compose_file.parent.name}")

    def down(self, project):
        self.log.append(f"down {project}")
        self.running.pop(project, None)


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def secrets(store):
    login = {"username": "admin", "password": PASSWORD, "base_path": "/panel-path/"}
    store.put("kv/platform/threexui/login", json.dumps(login))
    store.put("kv/platform/telegram/public-token", "1:PUBLIC")
    store.put("kv/platform/telegram/admin-token", "2:ADMIN")
    store.put("kv/platform/cloudflare/dns-token", "CF-TOKEN")
    return store


@pytest.fixture
def server(tmp_path):
    return Host(tmp_path / "server")


@pytest.fixture(autouse=True)
def geo_files(monkeypatch):
    """What the server has. Nothing is downloaded."""
    have = []

    def fetch(geo, folder):
        have.append(geo.version)

    monkeypatch.setattr(
        engine_module.geo, "outdated", lambda geo, _: [] if geo.version in have[-1:] else ["x.dat"]
    )
    monkeypatch.setattr(engine_module.geo, "fetch", fetch)
    return have


@pytest.fixture
def engine(secrets, docker, server):
    return Engine(secrets, docker, server, sleep=lambda _: None)


@pytest.fixture
def desired(config):
    return lambda: render(load(config))


def edit(config, old, new, name="vpn/subscription.yaml"):
    path = config / name
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_filled_templates_equal_the_direct_render(config, secrets, engine, desired):
    inventory = load(config)
    engine.apply(desired())
    direct = api_settings.build(inventory, secrets).model_dump(mode="json")
    assert json.loads(engine._host.read(API).data) == direct
    assert direct["threexui"]["login"]["password"] == PASSWORD
    bots = json.loads(engine._host.read("/var/lib/hl/run/hl-telegram/bots.json").data)
    assert bots == telegram_settings.build(inventory, secrets).model_dump(mode="json")


def test_render_is_deterministic_and_pinned(config, desired):
    assert desired() == desired()
    assert f"hlctl:v{__version__}" in desired().projects[0].files[1].text
    edit(config, __version__, "9.9.9", "hl.lock")
    with pytest.raises(ConfigError, match=r"asks for hlctl 9\.9\.9"):
        desired()


def test_first_apply_then_nothing_to_do(engine, docker, desired, server):
    plan = engine.plan(desired())
    assert [p.action for p in plan.projects] == ["create"] * 7
    assert "create secret kv/platform/hl-api/tokens/cli (random)" in plan.text()
    assert not server.root.exists()  # a plan writes nothing

    first = engine.apply(desired(), "abc")
    assert (first.number, first.commit) == (1, "abc")
    ups = [line for line in docker.log if line.startswith("up")]
    names = "api telegram web website traefik dns monitoring"
    assert ups == [f"up hl-{name}" for name in names.split()]
    assert engine.plan(desired()).empty
    assert engine.apply(desired()) is None
    assert engine.drift().empty
    assert server.read(API).mode == 0o400


def test_only_what_changed_restarts(config, engine, docker, desired):
    engine.apply(desired())
    docker.log.clear()
    edit(config, "Demo VPN", "New name")
    plan = engine.plan(desired())
    assert [p.name for p in plan.projects] == ["hl-api"]
    assert '-    "title": "Demo VPN",' in plan.text()
    assert '+    "title": "New name",' in plan.text()
    engine.apply(desired())
    assert [line for line in docker.log if line.startswith("up")] == ["up hl-api"]


def test_secrets_stay_out_of_plans_and_history(engine, secrets, desired, server):
    engine.apply(desired())
    secrets.put("kv/platform/telegram/admin-token", "3:NEW")
    plan = engine.plan(desired())
    assert "bots.json (a secret changed)" in plan.text()
    engine.apply(desired())
    history = "".join(p.read_text() for p in server.path("/var/lib/hl/generations").rglob("*.json"))
    values = [secrets.get(name) for name in secrets.names()]
    for text in (plan.text(), history):
        assert not [v for v in [*values, "2:ADMIN", "panel-path"] if v in text]


def test_missing_external_secret_stops_before_any_change(engine, docker, desired, server, secrets):
    (secrets.root / "kv/platform/telegram/admin-token.current").unlink()
    with pytest.raises(SecretError, match="admin-token is not set"):
        engine.apply(desired())
    assert docker.log == []
    assert server.read(API) is None


def test_broken_change_goes_back(config, engine, docker, desired, server):
    engine.apply(desired())
    before, compose = server.read(API), server.read(COMPOSE)
    edit(config, "Demo VPN", "Broken")
    docker.broken = {engine._fill(desired(), None).hashes["hl-api"]}
    with pytest.raises(ApplyError, match="hl-api is unhealthy; the server is back as it was"):
        engine.apply(desired())
    assert server.read(API) == before
    assert server.read(COMPOSE) == compose
    assert docker.running["hl-api"].health == "healthy"
    assert engine.generations.numbers() == [1]
    assert engine.drift().empty


def test_failed_first_apply_leaves_nothing_running(engine, docker, desired, server):
    docker.broken = {None}
    docker.on_up = lambda name: docker.running.update(
        {name: Container(name, name, "x", "i", True, "unhealthy", datetime.now(UTC))}
    )
    with pytest.raises(ApplyError):
        engine.apply(desired())
    assert docker.running == {}
    assert server.read(API) is None


def test_adopts_an_installation_made_by_hand(engine, docker, desired, server):
    path = server.path(COMPOSE)
    path.parent.mkdir(parents=True)
    path.write_text("name: hl-api\nservices: {hl-api: {image: old}}\n")
    docker.up(path, recreate=False)
    plan = engine.plan(desired()).text()
    assert "update containers of hl-api (first time by hlctl)" in plan
    assert f"update {COMPOSE} (replaces a file hlctl didn't write)" in plan
    engine.apply(desired())
    assert engine.plan(desired()).empty


def test_geo_files_follow_the_config(config, engine, docker, desired, geo_files):
    engine.apply(desired())
    old = geo_files[-1]
    edit(config, old, "209901010000")
    assert "download x.dat" in engine.plan(desired()).text()
    engine.apply(desired())
    assert geo_files[-1] == "209901010000"
    edit(config, "Demo VPN", "Broken")
    edit(config, "209901010000", "209902020000")
    docker.broken = {engine._fill(desired(), None).hashes["hl-api"]}
    with pytest.raises(ApplyError, match="back as it was"):
        engine.apply(desired())
    assert geo_files[-1] == "209901010000"


def test_drift_and_repair(engine, docker, desired, server):
    engine.apply(desired())
    path = server.path(API)
    path.chmod(0o600)
    path.write_text("{}")
    docker.running["other"] = Container("other", None, None, "x", True, None, datetime.now(UTC))
    text = engine.drift().text()
    assert "api.json (was changed outside hlctl)" in text
    assert "update containers of hl-api (restarts)" in text
    assert engine.unmanaged() == ["other"]
    engine.apply(desired())
    assert engine.drift().empty
    assert "other" in docker.running


def test_removed_project(config, engine, docker, desired, server):
    engine.apply(desired())
    for name in ("bots.yaml", "schedules.yaml"):
        (config / "telegram" / name).unlink()
    assert "remove containers of hl-telegram" in engine.plan(desired()).text()
    engine.apply(desired())
    assert "hl-api" in docker.running
    assert "hl-telegram" not in docker.running
    assert server.read("/srv/hl/platform/hl-telegram/compose.yaml") is None


def test_key_of_the_reality_server_is_created_once(config, engine, desired, server, secrets):
    path = config / "vpn" / "xray.yaml"
    path.write_text(path.read_text() + "tcp: {site: 'www.example.org:443', listed: true}\n")
    plan = engine.plan(desired())
    assert "kv/platform/vpn/reality-tcp" in plan.new_secrets
    assert plan.manual == ["hl-tcp"]
    engine.apply(desired())
    key = json.loads(secrets.get("kv/platform/vpn/reality-tcp"))
    (inbound,) = json.loads(server.read("/var/lib/hl/run/hl-tcp/tcp.json").data)["inbounds"]
    assert inbound["streamSettings"]["realitySettings"]["privateKey"] == key["private_key"]
    link = json.loads(server.read(API).data)["link"]
    assert (link["public_key"], link["short_id"]) == (key["public_key"], key["short_id"])
    assert engine.plan(desired()).empty
    assert key["private_key"] not in engine.generations.last().model_dump_json()


def test_rollback_uses_the_old_secrets(config, engine, desired, server, secrets):
    engine.apply(desired())
    first = server.read(API)
    secrets.put("kv/platform/vpn/reality-short-id", "ffff")
    edit(config, "Demo VPN", "Second")
    engine.apply(desired())
    back = engine.rollback()
    assert (back.number, back.rollback_of) == (3, 1)
    assert server.read(API) == first
    assert engine.drift().empty
    with pytest.raises(ConflictError):
        Engine(secrets, FakeDocker(), Host(server.root / "empty")).rollback()


def database(server, version, value):
    path = server.path("/var/lib/hl/api/hl.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num)")
        db.execute("CREATE TABLE IF NOT EXISTS data (value)")
        db.execute("DELETE FROM alembic_version")
        db.execute("INSERT INTO alembic_version VALUES (?)", (version,))
        db.execute("INSERT INTO data VALUES (?)", (value,))


def rows(server):
    with closing(sqlite3.connect(server.path("/var/lib/hl/api/hl.db"))) as db:
        return [r[0] for r in db.execute("SELECT value FROM data")]


@pytest.mark.parametrize(("migrates", "kept"), [(True, ["old"]), (False, ["old", "new"])])
def test_database_goes_back_only_if_its_format_changed(
    config, engine, docker, desired, server, migrates, kept
):
    database(server, "0001", "old")
    engine.apply(desired())
    edit(config, "Demo VPN", "Broken")
    bad = engine._fill(desired(), None).hashes["hl-api"]
    docker.broken = {bad}

    def migrate(name):
        if name == "hl-api" and docker.running[name].config == bad:
            database(server, "0002" if migrates else "0001", "new")

    docker.on_up = migrate
    with pytest.raises(ApplyError, match="back as it was"):
        engine.apply(desired())
    assert rows(server) == kept
    assert ("stop hl-api" in docker.log) is migrates


def test_no_rollback_over_a_new_database_format(config, engine, desired, server):
    database(server, "0001", "old")
    engine.apply(desired())
    database(server, "0002", "new")
    edit(config, "Demo VPN", "Second")
    engine.apply(desired())
    with pytest.raises(ConflictError, match="changed its format since generation 1"):
        engine.rollback()


def test_one_apply_at_a_time(engine, desired):
    with engine._lock(), pytest.raises(ConflictError, match="another apply"):
        engine.apply(desired())


def test_a_container_that_never_settles_times_out(engine, docker, desired, monkeypatch):
    monkeypatch.setattr(engine_module, "HEALTH_TIMEOUT", -1)
    docker.on_up = lambda name: docker.running.update(
        {name: Container(name, name, "x", "i", True, None, datetime.now(UTC))}
    )
    with pytest.raises(ApplyError, match="did not start"):
        engine.apply(desired())


def test_fill_reports_bad_secrets_without_quoting_them():
    login = Placeholders().get_model("kv/a/login", api_settings.PanelLogin)
    for secret in ("not-json-SECRET", '["SECRET"]', '{"username": 5, "x": "SECRET"}'):
        with pytest.raises(SecretError) as error:
            fill(login.username, lambda _, secret=secret: secret)
        assert "SECRET" not in str(error.value)
    assert fill(login.base_path, lambda _: "{}") == ""


def test_commands(config, engine, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_engine", lambda secrets: engine)
    runner = CliRunner()

    def run(*args, **kwargs):
        return runner.invoke(main.app, list(args), **kwargs)

    at = ["-c", str(config)]
    assert API in run("render", *at, "--out", str(tmp_path / "out")).output
    assert "{{kv/" in (tmp_path / "out" / API.lstrip("/")).read_text()
    assert "create containers of hl-api" in run("plan", *at).output
    assert run("apply", *at, input="n\n").exit_code == 1
    assert "generation 1" in run("apply", *at, "--yes", "--commit", "abc").output
    assert "nothing to do" in run("apply", *at).output
    assert "abc" in run("generations").output
    assert json.loads(run("plan", *at, "--json").output) == {
        "empty": True,
        "manual": [],
        "markdown": "No changes.",
    }
    assert json.loads(run("apply", *at, "--yes", "--json").output) == {"generation": None}
    assert run("drift").exit_code == 0
    engine._host.path(API).chmod(0o644)
    assert run("drift").exit_code == 2
