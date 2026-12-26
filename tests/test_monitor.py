import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from hlctl.agent import checks
from hlctl.agent import monitor as monitor_module
from hlctl.agent.checks import Check, Checks
from hlctl.agent.monitor import Monitor
from hlctl.agent.views import ApplyResult, Problem, Report
from hlctl.api import settings as api_settings
from hlctl.engine.docker import Container
from hlctl.engine.engine import Engine
from hlctl.engine.host import Host
from hlctl.errors import BackendError, HlctlError
from hlctl.inventory.loader import load
from hlctl.inventory.models import Health

LIMITS = Health(apiVersion="hl/v1", kind="Health")


def container(name="a", **changes):
    values = {
        "project": None,
        "config": None,
        "image": "x",
        "running": True,
        "health": None,
        "started": datetime.now(UTC),
        "id": name,
    }
    return Container(name, **(values | changes))


def keys(problems):
    return [p.key for p in problems]


def test_hold_and_interval():
    now = [Problem(key="a", text="A")]
    looks = []
    slow = Check(lambda: looks.append(1) or [Problem(key="b", text="B")], every=3)
    watch = Checks([Check(lambda: list(now), hold=2), slow])
    assert [keys(watch.run()) for _ in range(4)] == [["b"], ["a", "b"], ["a", "b"], ["a", "b"]]
    assert len(looks) == 2
    now.clear()
    assert keys(watch.run()) == ["b"]
    now.append(Problem(key="a", text="A"))
    assert keys(watch.run()) == ["b"]


def test_containers():
    docker = SimpleNamespace(found=[], containers=lambda: docker.found)
    look = checks.containers(docker)
    docker.found = [
        container("fine", health="healthy"),
        container("starting", health="starting"),
        container("sick", health="unhealthy"),
        container("off", running=False),
        container("one-off", running=False, wanted=False),
        container("loop"),
    ]
    assert keys(look()) == ["container:sick", "container:off"]
    docker.found = [container("loop", restarts=4)]
    assert [p.text for p in look()] == ["Container loop keeps restarting."]
    docker.found = [container("loop", id="new")]
    assert look() == []

    def broken():
        raise HlctlError("no answer")

    docker.containers = broken
    assert keys(look()) == ["docker"]


def test_http_never_quotes_the_address():
    def answer(request):
        if request.url.path == "/ok":
            return httpx.Response(200)
        if request.url.path == "/SECRET-404":
            return httpx.Response(404)
        raise httpx.ConnectError(f"no route to {request.url}")

    urls = {"good": "https://x/ok", "gone": "https://x/SECRET-404", "dead": "https://x/SECRET"}
    found = checks.http(urls, httpx.MockTransport(answer))
    assert [p.text for p in found] == ["gone answers 404.", "dead does not answer (ConnectError)."]


def test_host(tmp_path, monkeypatch):
    def put(path, text):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)

    put("proc/mounts", "/dev/a / ext4 rw 0 0\ntmpfs /run tmpfs rw 0 0\n/dev/b /gone vfat rw 0 0\n")
    put("proc/meminfo", "MemTotal: 100 kB\nMemAvailable: 50 kB\nSwapTotal: 10 kB\nSwapFree: 9 kB\n")
    put("sys/class/thermal/thermal_zone0/temp", "46300\n")
    put("sys/class/hwmon/hwmon4/in0_lcrit_alarm", "0\n")
    usage = {"used": 50, "free": 50}

    def disk(path):
        if path.name == "gone":
            raise FileNotFoundError
        return SimpleNamespace(total=110, **usage)

    monkeypatch.setattr(checks.shutil, "disk_usage", disk)
    assert keys(checks.host(LIMITS, tmp_path)) == ["disk:/gone"]
    usage.update(used=90, free=10)
    put("proc/meminfo", "MemTotal: 100 kB\nMemAvailable: 5 kB\nSwapTotal: 10 kB\nSwapFree: 1 kB\n")
    put("sys/class/thermal/thermal_zone0/temp", "80000\n")
    put("sys/class/hwmon/hwmon4/in0_lcrit_alarm", "1\n")
    found = checks.host(LIMITS, tmp_path)
    assert keys(found) == ["disk:/", "disk:/gone", "swap", "memory", "temperature", "power"]
    assert found[0].text == "Disk / is 90% full."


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


def test_direct_messages_only_when_the_usual_way_is_broken(monitor):
    other = Report(version="1", problems=[Problem(key="swap", text="Swap.")])
    assert monitor.report(other).approved
    assert monitor.sent == []
    monitor.down = True
    for _ in range(4):
        assert not monitor.report(other).approved
    assert monitor.sent == ["⚠️ hl-api does not answer. (written by the agent)"]
    assert not monitor.result(ApplyResult(commit="c", ok=True, text="x"))
    monitor.down = False
    monitor.report(other)
    assert monitor.sent[1:] == ["✅ Over: hl-api does not answer."]
    bots = Problem(key="container:hl-telegram", text="Container hl-telegram is not running.")
    monitor.report(Report(version="1", problems=[bots]))
    assert monitor.sent[2:] == [f"⚠️ {bots.text} (written by the agent)"]


def test_checks_follow_the_config(monitor, config, store, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(checks, "http", lambda urls: seen.append(urls) or [])
    monkeypatch.setattr(checks, "certificate", lambda url, days: [])
    monkeypatch.setattr(checks, "units", lambda: [])
    beats = []
    monkeypatch.setattr(
        monitor_module.httpx,
        "get",
        lambda url, timeout: (
            beats.append(url) or httpx.Response(200, request=httpx.Request("GET", url))
        ),
    )
    new = tmp_path / "new"
    config.rename(new)
    (new / "health.yaml").write_text(
        "apiVersion: hl/v1\nkind: Health\nhttp: {files: https://files.example.org}\n"
        "heartbeat: {ref: kv/platform/heartbeat}\n"
    )
    store.put("kv/platform/heartbeat", "https://beat.example.org/x")
    api_settings.build(load(new), store)  # creates the prefix
    (tmp_path / "current").unlink()
    (tmp_path / "current").symlink_to(new)
    for _ in range(6):
        monitor.look()
    prefix = store.get(api_settings.PREFIX_SECRET)
    assert seen[-1] == {
        "example.org": "https://example.org/",
        "files": "https://files.example.org",
        "The subscription service": f"https://example.org/{prefix}/geo/geoip.dat",
    }
    assert len(beats) == 2


def test_drift_becomes_a_problem(monitor, monkeypatch):
    assert monitor._drift() == []  # nothing applied yet
    drift = SimpleNamespace(
        empty=False,
        projects=[SimpleNamespace(name="hl-api")],
        files=[SimpleNamespace(path="/x")],
        downloads=[],
    )
    monkeypatch.setattr(monitor._engine, "drift", lambda: drift)
    assert "Changed outside hlctl: hl-api, /x." in monitor._drift()[0].text


def test_health_file_is_checked(config):
    path = config / "health.yaml"
    path.write_text(json.dumps({"apiVersion": "hl/v1", "kind": "Health", "disk_percent": 200}))
    with pytest.raises(HlctlError, match="disk_percent"):
        load(config)


def test_a_mistyped_address_is_a_problem_not_a_crash() -> None:
    found = checks.http({"wiki": "https://example.org:port/"})
    assert [p.key for p in found] == ["http:wiki"]


def test_services_and_host_only_for_the_web_interface(monitor, config):
    assert monitor.host().name == "pi0"  # from nodes/, not the host name
    monitor._docker.containers = lambda *_: [
        Container("hl-api", None, None, "x", True, None, None),
    ]
    assert "VPN links" in [s.name for s in monitor.services()]
    (config / "web.yaml").unlink()
    monitor._loaded = None
    monitor._reload()
    assert monitor.host() is not None  # the metrics need it too
    (config / "monitoring.yaml").unlink()
    monitor._loaded = None  # as after a new commit
    monitor._reload()
    assert monitor.host() is None
    assert monitor.services() == []
