import pytest

from hlctl.errors import BackendError
from hlctl.vpn.service import VpnService
from hlctl.vpn.xray_api import parse_traffic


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
def service(engine, backend, second):
    return VpnService(engine, backend, "https://example.org/pfx", alternative=second)


def own(second):
    return {e: u for e, u in second.present.items() if e != "shared"}


def test_same_people_on_both_servers(service, second, panel):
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
    assert second.present["shared"] == "shared-uuid"


def test_traffic_of_both_servers_adds_up(service, second, panel):
    person = service.add_person("Alex", 1, None, "cli")
    email = panel.clients[0]["email"]
    panel.traffic[email] = [10, 20]
    second.used = {email: (1, 2), "shared": (100, 100)}
    service.record_traffic()
    service.record_traffic()
    month = service.person(person.id).month
    assert (month.up, month.down) == (11, 22)


def test_second_server_down_and_back(service, second, panel, caplog):
    second.down = True
    person = service.add_person("Alex", 1, None, "cli")
    panel.traffic[panel.clients[0]["email"]] = [10, 20]
    service.record_traffic()
    assert service.person(person.id).month.up == 10
    assert caplog.text.count("UNAVAILABLE") == 1
    second.down = False
    service.sync_alternative()
    assert len(own(second)) == 1


def test_parse_traffic():
    stats = [
        ("user>>>p-1>>>traffic>>>uplink", 5),
        ("user>>>p-1>>>traffic>>>downlink", 7),
        ("user>>>p-2>>>traffic>>>uplink", 0),
        ("user>>>p-1>>>online", 1),
    ]
    assert parse_traffic(stats) == {"p-1": (5, 7)}
