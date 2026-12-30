import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hlctl.agent import services
from hlctl.agent.views import ApplyResult, HostView, Problem, Report, ServiceView, Waiting
from hlctl.api.settings import token_secret
from hlctl.engine.docker import Container
from hlctl.engine.render import render
from hlctl.errors import HlctlError
from hlctl.inventory.loader import load
from hlctl.vpn.views import DayUsage
from hlctl.web import pages
from hlctl.web.app import create_app
from hlctl.web.settings import WebSettings

PLAN = """\
- **update** containers of `hl-api` (restarts)
- update `/x/api.json`

````diff
-  "a": "<b>",
+  "a": 2,
````
"""


@pytest.fixture
def web(private_api, store):
    """The web interface in front of the real hl-api, with its real token."""
    headers = {"authorization": f"Bearer {store.get(token_secret('web'))}"}

    def call(method, path, **kwargs):
        response = private_api.request(method, path, headers=headers, **kwargs)
        if response.is_error:
            raise HlctlError("refused")
        return response.json()

    settings = WebSettings(api_token=SecretStr("unused"))
    return TestClient(create_app(settings, SimpleNamespace(call=call)), base_url="http://127.0.0.1")


def report(**changes):
    values = {
        "version": "0.5.0",
        "applied": "abcdef1234",
        "problems": [],
        "services": [
            ServiceView(id="hl-api", name="VPN links", up=True, state="Up", memory=100_000_000)
        ],
        "host": HostView(name="pi0", memory_total=8_000_000_000, memory_free=6_000_000_000),
    }
    return Report(**(values | changes))


def test_overview(web, watch, service, panel):
    service.add_person("Alex <i>", 1, "alex_demo", "cli")
    panel.traffic[panel.clients[0]["email"]] = [1_000_000_000, 2_000_000_000]
    service.record_traffic()
    watch.report(report())
    text = web.get("/").text
    assert "Everything is up." in text
    assert "VPN links" in text and "1 link" in text and "100.0 MB" in text
    assert "2.0 GB down, 1.0 GB up" in text
    assert "pi0" in text and "2.0 GB of 8.0 GB memory in use" in text


def test_overview_says_what_is_wrong(web, watch):
    assert "The agent on the server is silent" in web.get("/").text
    down = ServiceView(id="x", name="Website", up=False, state="Down")
    watch.report(report(services=[down], problems=[Problem(key="a", text="Container x is down.")]))
    text = web.get("/").text
    assert "Website is not up." in text
    assert "Container x is down." in text


def test_changes(web, watch):
    assert "No change is waiting." in web.get("/changes").text
    waiting = Waiting(commit="c" * 40, plan="p", names="hl-xhttp", text=PLAN)
    watch.report(report(waiting=waiting))
    watch.result(ApplyResult(commit="d" * 40, ok=False, text="x"))
    text = web.get("/changes").text
    assert "A change of hl-xhttp is waiting for you." in text
    assert '<span class="m">-  &#34;a&#34;: &#34;&lt;b&gt;&#34;,</span>' in text
    assert "<strong>update</strong> containers of <code>hl-api</code>" in text
    assert "Change ddddddd was not applied" in text
    assert "One change is waiting for you." in web.get("/").text


def test_people(web, service, panel):
    panel.seed("old_demo")
    service.import_legacy("cli")
    alex = service.add_person("Alex <i>", 1, "alex_demo", "cli")
    service.request_access(5, "new_demo", "New")
    text = web.get("/people").text
    first = "2 people can use the VPN, 1 still on an old key."
    assert f"{first} 0 people are connected now. 1 person waits for you." in text
    assert text.index("New</a>") < text.index("Alex &lt;i&gt;")
    assert "old_demo" not in web.get("/people?q=@ALEX").text
    assert "Alex" not in web.get("/people?show=old").text
    assert "No traffic in the last 14 days." in web.get(f"/people?person={alex.id}").text
    assert web.get("/people?person=999").status_code == 404
    panel.traffic[panel.clients[1]["email"]] = [10, 20]
    service.record_traffic()
    text = web.get("/people?show=online").text
    assert "1 person is connected now." in text
    assert "Alex" in text
    assert ">Connected<" in text
    assert "old_demo" not in text


def test_no_link_or_key_is_shown(web, service, panel):
    person = service.add_person("Alex", 1, None, "cli")
    token = service.access(person.id).url.rpartition("/")[2]
    for path in ("/", "/changes", f"/people?person={person.id}"):
        text = web.get(path).text
        assert token not in text
        assert panel.clients[0]["id"] not in text


def test_the_token_only_reads(private_api, store, service):
    person = service.add_person("Alex", 1, None, "cli")
    headers = {"authorization": f"Bearer {store.get(token_secret('web'))}"}
    allowed = {"/v1/vpn/people", "/v1/vpn/people/{person_id}/traffic", "/v1/overview"}
    checked = 0
    for path, methods in private_api.app.openapi()["paths"].items():
        if path == "/healthz":
            continue
        for method in methods:
            url = path.replace("{person_id}", str(person.id))
            for name in ("message_id", "broadcast_id", "approval_id", "alert_id"):
                url = url.replace("{" + name + "}", "1")
            status = private_api.request(method, url, headers=headers).status_code
            assert status == (200 if path in allowed and method == "get" else 403), (method, path)
            checked += 1
    assert checked > 20


def test_only_known_host_names_and_no_scripts(web):
    assert web.get("/", headers={"host": "evil.example"}).status_code == 400
    response = web.get("/")
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert "<script" not in response.text
    assert web.get("/static/style.css").status_code == 200


def test_links_to_grafana(private_api):
    def call(method, path, **kwargs):
        services = [ServiceView(id="hl-api", name="VPN links", up=True, state="Up")]
        server = {"seen_at": None}
        return {"server": server, "services": services, "host": None, "traffic": [], "events": []}

    settings = WebSettings(api_token=SecretStr("x"), grafana="http://localhost:3000")
    app = create_app(settings, SimpleNamespace(call=call))
    text = TestClient(app, base_url="http://localhost").get("/").text
    assert 'href="http://localhost:3000/d/hl-services?var-service=hl-api"' in text


def test_hl_api_is_down():
    def call(*_, **__):
        raise HlctlError("secret detail")

    settings = WebSettings(api_token=SecretStr("x"))
    client = TestClient(
        create_app(settings, SimpleNamespace(call=call)), base_url="http://localhost"
    )
    response = client.get("/")
    assert response.status_code == 503
    assert "hl-api does not answer" in response.text
    assert "secret detail" not in response.text


def test_the_container_exists_only_with_web_yaml(config):
    projects = {p.name: p for p in render(load(config)).projects}
    assert "{{kv/platform/hl-api/tokens/web}}" in projects["hl-web"].files[0].text
    assert not projects["hl-web"].manual
    (config / "web.yaml").unlink()
    assert "hl-web" not in [p.name for p in render(load(config)).projects]


# What the agent collects


def container(name, **changes):
    values = {"project": None, "config": None, "image": "x", "running": True, "health": None}
    return Container(name, **(values | {"started": datetime.now(UTC)} | changes))


def test_services_in_the_wanted_order(tmp_path, monkeypatch):
    group = tmp_path / "sys/fs/cgroup/system.slice/a"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("7\n8\n")
    (group / "cpu.stat").write_text("usage_usec 2500000\nuser_usec 1\n")
    (tmp_path / "proc/7").mkdir(parents=True)
    (tmp_path / "proc/7/cgroup").write_text("0::/system.slice/a\n")
    (tmp_path / "proc/7/smaps_rollup").write_text("Rss:   99 kB\nPss:   10 kB\nPss_Anon: 5 kB\n")
    units = (
        "Id=nginx.service\nActiveState=active\nActiveEnterTimestamp=@1700000000\nControlGroup=\n\n"
        "Id=gone.service\nActiveState=inactive\nActiveEnterTimestamp=\nControlGroup=\n"
    )
    monkeypatch.setattr(
        services.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, units, "")
    )
    docker = SimpleNamespace(
        containers=lambda: [
            container("a", pid=7),
            container("job", wanted=False),
            container("sick", health="unhealthy"),
            container("z", running=False),
        ]
    )
    names = {"z": "Last letter", "nginx.service": "Web server", "gone.service": "Gone", "no": "No"}
    found = services.services(docker, names, tmp_path)
    assert [(s.name, s.state, s.up) for s in found] == [
        ("Last letter", "Down", False),
        ("Web server", "Up", True),
        ("Gone", "Inactive", False),
        ("a", "Up", True),
        ("sick", "Unhealthy", False),
    ]
    assert found[3].memory == 10 * 1024  # process 8 has ended meanwhile
    assert found[3].cpu == 2.5
    assert found[1].since == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


def test_host_of_this_machine():
    host = services.host()
    assert 0 < host.memory_free < host.memory_total
    assert host.booted < datetime.now(UTC)


def test_memory_adds_up():
    view = SimpleNamespace(
        host=HostView(name="x", memory_total=1000, memory_free=600),
        services=[
            ServiceView(id="a", name="A", up=True, state="Up", memory=100),
            ServiceView(id="b", name="B", up=True, state="Up", memory=200),
            ServiceView(id="c", name="C", up=False, state="Down"),
        ],
    )
    parts = [(p.name, p.bytes) for p in pages.memory(view)]
    assert parts == [("B", 200), ("A", 100), ("System", 100), ("Free", 600)]


def test_silence_is_noticed(monkeypatch, web, watch):
    watch.report(report())
    later = datetime.now(UTC) + timedelta(minutes=6)
    monkeypatch.setattr(pages, "now", lambda: later)
    assert "silent" in web.get("/").text


def test_chart_has_one_unit():
    days = [
        DayUsage(day=f"2026-12-0{n}", up=0, down=d * 10**9) for n, d in enumerate((0, 5, 20), 1)
    ]
    chart = pages.chart(days)
    assert chart.unit == "GB"
    assert [(b.label, b.value, b.percent) for b in chart.bars] == [
        ("1", "", 0),
        ("2", "5", 25),
        ("3", "20", 100),
    ]
    assert pages.chart([]).bars == []
