"""What hl-api and the agent know, in the text format that Prometheus and VictoriaMetrics read."""

from collections.abc import Iterable, Mapping

from hlctl import __version__
from hlctl.api.db import PersonStatus
from hlctl.api.watch import Watch
from hlctl.dns.technitium import DnsServerApi
from hlctl.telegram.outbox import Outbox
from hlctl.vpn.service import VpnService
from hlctl.vpn.views import PersonView

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
type Sample = tuple[Mapping[str, str], float | None]


class Page:
    def __init__(self) -> None:
        self._lines: list[str] = []

    def add(self, name: str, kind: str, about: str, samples: Iterable[Sample]) -> None:
        rows = [
            f"{name}{_labels(labels)} {value}" for labels, value in samples if value is not None
        ]
        if rows:
            self._lines.extend((f"# HELP {name} {about}", f"# TYPE {name} {kind}", *rows))

    def text(self) -> str:
        return "\n".join(self._lines) + "\n"


def live(service: VpnService) -> str:
    """Who uses the VPN and how much. A page of its own, because it is read very often."""
    page = Page()
    about = "Uses the VPN right now."
    online = sorted(service.person_online().items())
    page.add("hl_vpn_person_online", "gauge", about, [({"person": k}, int(v)) for k, v in online])
    for name, about, rows in (
        ("hl_vpn_person_bytes_total", "Traffic of a person.", service.person_bytes()),
        ("hl_vpn_server_bytes_total", "Traffic of a VPN server.", service.server_bytes()),
    ):
        label = "person" if "person" in name else "server"
        both = [
            ({label: who, "direction": direction}, value)
            for who, (up, down) in sorted(rows.items())
            for direction, value in (("up", up), ("down", down))
        ]
        page.add(name, "counter", about, both)
    return page.text()


def build(
    service: VpnService, outbox: Outbox, watch: Watch, dns: DnsServerApi | None = None
) -> str:
    page = Page()
    add = page.add

    status = watch.status()
    add("hl_info", "gauge", "The running version.", [({"version": __version__}, 1)])
    add("hl_alerts", "gauge", "Problems right now.", [({}, len(status.alerts))])
    waiting = status.approval is not None and status.approval.state == "waiting"
    add("hl_change_waiting", "gauge", "A change waits for approval.", [({}, int(waiting))])
    if status.seen_at:
        seen = status.seen_at.timestamp()
        add("hl_agent_seen_seconds", "gauge", "When the agent last reported.", [({}, seen)])

    # Nothing is better than an old state that looks like the current one.
    found = [({"service": s.id, "name": s.name}, s) for s in watch.services] if watch.fresh else []
    add("hl_service_up", "gauge", "The service works.", [(n, int(s.up)) for n, s in found])
    about = "Memory of its processes, shared memory split between its users."
    add("hl_service_memory_bytes", "gauge", about, [(n, s.memory) for n, s in found])
    about = "Processor time since it started."
    add("hl_service_cpu_seconds_total", "counter", about, [(n, s.cpu) for n, s in found])
    about = "Restarts by Docker after a crash."
    add("hl_service_restarts_total", "counter", about, [(n, s.restarts) for n, s in found])
    started = [(n, s.since.timestamp() if s.since else None) for n, s in found]
    add("hl_service_start_seconds", "gauge", "When it started.", started)

    people: dict[str, int] = dict.fromkeys(("waiting", "off", "link", "old key", "none"), 0)
    for person in service.people():
        people[_access(person)] += 1
    about = "People by how they get in."
    add("hl_vpn_people", "gauge", about, [({"access": k}, n) for k, n in people.items()])
    telegram = outbox.status()
    add("hl_telegram_waiting", "gauge", "Messages not sent yet.", [({}, telegram.waiting)])
    if dns is not None and (stats := dns.stats()) is not None:
        for name, about in (
            ("queries", "DNS questions in the last hour."),
            ("blocked", "Of them, blocked."),
            ("cached", "Of them, answered from memory."),
            ("failed", "Of them, without an answer."),
            ("devices", "Addresses that asked in the last hour."),
            ("listed", "Domains on the block lists."),
        ):
            add(f"hl_dns_{name}", "gauge", about, [({}, getattr(stats, name))])
        about = "DNS questions of the last hour by who asks. VPN users can't be told apart."
        rows = [({"device": name}, hits) for name, hits in sorted(stats.by_device.items())]
        add("hl_dns_device_questions", "gauge", about, rows)
        about = "DNS questions, minute by minute."
        rows = [({"kind": kind}, number) for kind, number in dns.counted.items()]
        add("hl_dns_questions_total", "counter", about, rows)
    return page.text()


def _access(person: PersonView) -> str:
    if person.status == PersonStatus.PENDING:
        return "waiting"
    if person.status != PersonStatus.ACTIVE:
        return "off"
    if person.has_subscription:
        return "link"
    return "old key" if person.has_legacy_key else "none"


def _labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{key}="{_escape(value)}"' for key, value in labels.items()) + "}"


def _escape(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")
