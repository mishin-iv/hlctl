import json

import pytest

from hlctl.api import settings as api_settings
from hlctl.engine.render import render
from hlctl.errors import BackendError, ConfigError, ConflictError
from hlctl.inventory.loader import load
from hlctl.vpn.service import VpnService
from hlctl.vpn.xray_api import canonical, parse_traffic, sync


class FakeServer:
    def __init__(self):
        self.present = {"shared": "shared-uuid"}
        self.used = {}
        self.down = False

    def _check(self):
        if self.down:
            raise BackendError("Xray API: UNAVAILABLE")

    def users(self):
        self._check()
        return dict(self.present)

    def add(self, email, uuid):
        assert email not in self.present
        self.present[email] = uuid

    def remove(self, email):
        del self.present[email]

    def take_traffic(self):
        self._check()
        used, self.used = self.used, {}
        return used


@pytest.fixture
def second():
    return FakeServer()


@pytest.fixture
def third():
    return FakeServer()


@pytest.fixture
def service(engine, backend, second, third):
    return VpnService(
        engine, backend, "https://example.org/pfx", servers={"two": second, "three": third}
    )


def own(second):
    return {e: u for e, u in second.present.items() if e != "shared"}


def test_same_people_on_all_servers(service, second, third, panel):
    panel.seed("legacy")
    service.import_legacy("cli")
    person = service.add_person("Alex", 1, None, "cli")
    client = panel.clients[-1]
    assert own(second) == {client["email"]: client["id"]}
    service.reset(person.id, "cli")
    assert own(second) == {client["email"]: panel.clients[-1]["id"]}
    assert panel.clients[-1]["id"] != client["id"]
    service.disable(person.id, "cli")
    assert own(second) == {}
    service.activate(person.id, "cli")
    assert len(own(second)) == 1
    assert own(third) == own(second)
    assert second.present["shared"] == "shared-uuid"


def test_traffic_of_all_servers_adds_up(service, second, third, panel):
    person = service.add_person("Alex", 1, None, "cli")
    email = panel.clients[0]["email"]
    panel.traffic[email] = [10, 20]
    second.used = {email: (1, 2), "shared": (100, 100)}
    third.used = {email: (100, 200)}
    service.record_traffic()
    service.record_traffic()
    month = service.person(person.id).month
    assert (month.up, month.down) == (111, 222)


def test_live_figures_before_they_are_stored(service, second, panel):
    person = service.add_person("Alex", 1, None, "cli")
    email = panel.clients[0]["email"]
    second.used = {email: (1, 2), "shared": (5, 5)}
    service.read_traffic()
    second.used = {email: (10, 20)}
    service.read_traffic()
    assert service.person(person.id).online
    assert service.person(person.id).month.up == 0
    assert service.person_bytes() == {"Alex (1)": (11, 22)}
    assert service.record_traffic() == 1
    assert service.record_traffic() == 0
    assert service.person(person.id).month.up == 11
    assert service.person_bytes() == {"Alex (1)": (11, 22)}


def test_one_server_down_and_back(service, second, third, panel, caplog):
    second.down = True
    person = service.add_person("Alex", 1, None, "cli")
    panel.traffic[panel.clients[0]["email"]] = [10, 20]
    service.record_traffic()
    assert service.person(person.id).month.up == 10
    assert caplog.text.count("two: Xray API: UNAVAILABLE") == 1
    assert len(own(third)) == 1
    second.down = False
    service.sync_servers()
    assert len(own(second)) == 1


def test_parse_traffic():
    stats = [
        ("user>>>p-1>>>traffic>>>uplink", 5),
        ("user>>>p-1>>>traffic>>>downlink", 7),
        ("user>>>p-2>>>traffic>>>uplink", 0),
        ("user>>>p-1>>>online", 1),
    ]
    assert parse_traffic(stats) == {"p-1": (5, 7)}


# What Xray itself makes of the key "demo-name" (tests/test_xray_real.py asks it).
NAME_AS_UUID = "c798f0a4-8915-5793-81bb-d37d1f953d58"


def test_canonical_keys():
    assert canonical("demo-name") == NAME_AS_UUID
    assert canonical("11111111-1111-4111-8111-11111111111A").endswith("11111111111a")


def test_a_refused_client_keeps_nobody_out(second):
    def add(email, uuid):
        if email == "p-1":
            raise BackendError("Xray API: UNKNOWN")
        second.present[email] = uuid

    second.add = add
    with pytest.raises(BackendError):
        sync(second, {"p-1": "one", "p-2": "two"}, "p-")
    assert "p-2" in second.present


def test_without_the_panel(engine, backend, panel, second, third):
    """The import happens with the panel. Later the legacy server has all of its keys."""
    third.present = {}
    before = VpnService(engine, backend, "https://example.org/pfx", servers={"two": second})
    panel.seed("demo_old")
    panel.seed("demo_off", enabled=False)
    panel.seed("None")
    before.import_legacy("cli")
    new = before.add_person("Alex", 1, None, "cli")
    keys = {c["email"]: canonical(c["id"]) for c in panel.clients if c["email"] != "demo_off"}
    mine = panel.clients[-1]["email"]

    service = VpnService(
        engine, None, "https://example.org/pfx", servers={"two": second}, legacy=third
    )
    service.sync_servers()
    assert third.present == keys
    assert own(second) == {mine: keys[mine]}
    third.used = {"demo_old": (1, 2), "None": (3, 4)}
    assert service.record_traffic() == 2
    assert service.server_bytes()["hl-legacy"] == (4, 6)
    old = next(p for p in service.people() if p.username == "demo_old")
    assert old.online

    service.reset(new.id, "cli")
    assert third.present[mine] == second.present[mine] != keys[mine]
    service.disable(old.id, "cli")
    assert "demo_old" not in third.present
    service.activate(old.id, "cli")
    assert third.present["demo_old"] == keys["demo_old"]
    with pytest.raises(ConflictError):
        service.import_legacy("cli")


LEGACY = """
legacy:
  site: 127.0.0.1:8094
  server_names: [example.org, www.example.org]
  private_key: {ref: kv/platform/vpn/legacy-private-key}
  short_ids: [{ref: kv/platform/vpn/legacy-short-id-1}, {ref: kv/platform/vpn/legacy-short-id-2}]
"""


def test_config_without_the_panel(config, store):
    path = config / "vpn" / "xray.yaml"
    text = path.read_text()
    start, end = text.index("threexui:\n"), text.index("link:")
    without = text[:start].replace("backend: threexui", "backend: xray") + text[end:]
    path.write_text(without)
    with pytest.raises(ConfigError, match="legacy or the tcp"):
        load(config)
    path.write_text(without.replace("backend: xray", "backend: threexui") + LEGACY)
    with pytest.raises(ConfigError, match="threexui section"):
        load(config)
    path.write_text(without + LEGACY)
    settings = api_settings.build(load(config), store)
    assert settings.threexui is None
    assert settings.legacy
    project = render(load(config)).projects[0]
    assert (project.name, project.manual) == ("hl-legacy", True)
    assert {f.owner for f in project.files} == {0}
    inbound = json.loads(project.files[0].text)["inbounds"][0]
    assert inbound["port"] == 443
    assert "listen" not in inbound
    reality = inbound["streamSettings"]["realitySettings"]
    assert reality["serverNames"] == ["example.org", "www.example.org"]
    assert reality["shortIds"][1] == "{{kv/platform/vpn/legacy-short-id-2}}"
