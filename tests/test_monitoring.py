import json
import re
from datetime import timedelta

import yaml
from test_dns import FakeDns

from hlctl.agent.views import Report, ServiceView
from hlctl.api import metrics
from hlctl.api import watch as watch_module
from hlctl.api.db import now
from hlctl.api.settings import token_secret
from hlctl.engine.render import render
from hlctl.inventory.loader import load
from hlctl.monitoring.dashboards import all_dashboards
from hlctl.vpn import service as service_module


def scrape(api, store, client="metrics", page="/metrics"):
    headers = {"authorization": f"Bearer {store.get(token_secret(client))}"}
    return api.get(page, headers=headers)


def live(api, store):
    return scrape(api, store, page="/metrics/live").text


def report(*services):
    return Report(version="1", problems=[], services=list(services))


def test_metrics(private_api, store, service, watch, panel):
    service.add_person('A "quoted" \\ name', 1, None, "cli")
    service.add_person("Bo", 2, "bo_demo", "cli")
    panel.traffic[panel.clients[1]["email"]] = [100, 2000]
    service.record_traffic()
    service.record_traffic()  # nothing new, so nothing is counted twice
    name = ServiceView(id="hl-api", name="Links", up=True, state="Up", memory=5, cpu=1.5)
    watch.report(report(name))
    answer = scrape(private_api, store)
    assert answer.headers["content-type"].startswith("text/plain; version=0.0.4")
    lines = answer.text.splitlines() + live(private_api, store).splitlines()
    assert 'hl_service_up{service="hl-api",name="Links"} 1' in lines
    assert 'hl_service_cpu_seconds_total{service="hl-api",name="Links"} 1.5' in lines
    assert 'hl_vpn_person_bytes_total{person="@bo_demo",direction="down"} 2000' in lines
    assert 'hl_vpn_server_bytes_total{server="3x-ui",direction="up"} 100' in lines
    assert 'hl_vpn_people{access="link"} 2' in lines
    assert "hl_alerts 0" in lines
    shape = re.compile(r'(# (HELP|TYPE) .+|[a-z_]+(\{([a-z]+="([^"\\]|\\.)*",?)+\})? [\d.e+]+)')
    assert [line for line in lines if not shape.fullmatch(line)] == []


def test_people_with_the_same_name_stay_apart(service, panel):
    for number in (1, 2):
        service.add_person("Alex", number, None, "cli")
    for client in panel.clients:
        panel.traffic[client["email"]] = [1, 1]
    service.record_traffic()
    assert len(service.person_bytes()) == 2


def test_who_is_connected(private_api, store, service, panel, monkeypatch):
    for number, name in enumerate(("Ann", "Bo"), 1):
        service.add_person(name, number, None, "cli")
    panel.traffic[panel.clients[0]["email"]] = [1, 1]
    service.record_traffic()
    lines = live(private_api, store).splitlines()
    assert 'hl_vpn_person_online{person="Ann (1)"} 1' in lines
    assert 'hl_vpn_person_online{person="Bo (2)"} 0' in lines
    later = now() + timedelta(minutes=4)
    monkeypatch.setattr(service_module, "now", lambda: later)
    assert 'hl_vpn_person_online{person="Ann (1)"} 0' in live(private_api, store)


def test_an_old_report_is_not_shown_as_current(private_api, store, watch, monkeypatch):
    watch.report(report(ServiceView(id="x", name="X", up=True, state="Up")))
    assert "hl_service_up" in scrape(private_api, store).text
    later = now() + timedelta(minutes=6)
    monkeypatch.setattr(watch_module, "now", lambda: later)
    assert "hl_service_up" not in scrape(private_api, store).text


def test_only_the_metrics_token_reads_metrics(private_api, store):
    assert scrape(private_api, store, "web").status_code == 403
    assert private_api.get("/metrics").status_code in (401, 403)
    headers = {"authorization": f"Bearer {store.get(token_secret('metrics'))}"}
    assert private_api.get("/v1/overview", headers=headers).status_code == 403


def test_project(config):
    projects = {p.name: p for p in render(load(config)).projects}
    project = projects["hl-monitoring"]
    files = {f.path.rpartition("/hl-monitoring/")[2]: f for f in project.files}
    services = yaml.safe_load(files["compose.yaml"].text)["services"]
    assert "-retentionPeriod=90d" in services["hl-victoria"]["command"]
    assert files["victoria/token"].text == "{{kv/platform/hl-api/tokens/metrics}}"
    assert json.loads(files["grafana/dashboards/hl-vpn.json"].text)["uid"] == "hl-vpn"
    # The containers don't run as root, so every folder has to be theirs.
    folders = {f.path for f in project.folders if f.owner == 10001}
    for file in project.files:
        if "/run/" in file.path:
            assert file.path.rpartition("/")[0] in folders
    assert not project.manual
    for service in services.values():
        assert service["network_mode"] == "host"
        assert re.search(r":v?\d+\.\d+\.\d+$", service["image"])
    listening = json.dumps(services)
    assert "0.0.0.0" not in listening
    for address in ("127.0.0.1:8428", "127.0.0.1:9100", '"GF_SERVER_HTTP_ADDR": "127.0.0.1"'):
        assert address in listening


def test_dashboards_ask_only_for_metrics_that_exist(
    private_api, store, service, outbox, watch, panel
):
    service.add_person("Bo", 2, "bo_demo", "cli")
    panel.traffic[panel.clients[0]["email"]] = [1, 1]
    service.record_traffic()
    full = {"memory": 1, "cpu": 1.0, "restarts": 1, "since": now()}
    watch.report(report(ServiceView(id="x", name="X", up=True, state="Up", **full)))
    text = metrics.build(service, outbox, watch, FakeDns()) + live(private_api, store)
    known = set(re.findall(r"^# TYPE (\w+)", text, re.MULTILINE))
    asked = set(re.findall(r"\bhl_\w+", json.dumps(all_dashboards(dns=True))))
    assert asked
    assert asked <= known


def test_panels_do_not_overlap():
    for board in all_dashboards(dns=True):
        cells = [
            (x, y)
            for panel in board["panels"]
            for g in [panel["gridPos"]]
            for x in range(g["x"], g["x"] + g["w"])
            for y in range(g["y"], g["y"] + g["h"])
        ]
        assert len(cells) == len(set(cells))
        assert max(x for x, _ in cells) < 24
