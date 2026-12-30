"""Everything the first page of the web interface shows, in one answer."""

from hlctl.api.db import PersonStatus, now
from hlctl.api.views import Overview
from hlctl.api.watch import Watch
from hlctl.dns.config import NAME as DNS
from hlctl.dns.technitium import DnsServerApi, DnsStats
from hlctl.format import ago
from hlctl.telegram.outbox import Outbox
from hlctl.vpn.service import PANEL, VpnService
from hlctl.vpn.views import PersonView
from hlctl.vpn.xray import LEGACY, TCP, XHTTP

DAYS = 14
EVENTS = 12


def build(
    service: VpnService, outbox: Outbox, watch: Watch, dns: DnsServerApi | None = None
) -> Overview:
    notes = _notes(service.people(), outbox)
    if dns is not None and (stats := dns.stats()) is not None:
        notes[DNS] = _dns_note(stats)
    return Overview(
        server=watch.status(),
        services=[s.model_copy(update={"note": notes.get(s.id, "")}) for s in watch.services],
        host=watch.host,
        traffic=service.totals(DAYS),
        events=service.events(EVENTS),
    )


def _notes(people: list[PersonView], outbox: Outbox) -> dict[str, str]:
    """The main figure of each service that hl-api knows something about."""
    active = [p for p in people if p.status == PersonStatus.ACTIVE]
    linked = [p for p in active if p.has_subscription]
    fetched = max((p.last_fetch_at for p in linked if p.last_fetch_at), default=None)
    links = _count(len(linked), "link", "links")
    if fetched:
        links += f", last fetched {ago(fetched, now())}"
    telegram = outbox.status()
    messages = "No messages waiting"
    if telegram.waiting:
        messages = f"{_count(telegram.waiting, 'message', 'messages')} waiting"
    if telegram.failed_last_day:
        messages += f", {telegram.failed_last_day} failed today"
    new = _count(len(linked), "person", "people")
    old = _count(sum(p.has_legacy_key for p in active), "person", "people")
    return {
        "hl-api": links,
        "hl-telegram": messages,
        TCP.name: new,
        XHTTP.name: new,
        PANEL: f"{old} with an old key",
        LEGACY.name: f"{old} with an old key",
    }


def _dns_note(stats: DnsStats) -> str:
    if not stats.queries:
        return "No questions in the last hour"
    share = round(100 * stats.blocked / stats.queries)
    return f"{_count(stats.queries, 'question', 'questions')} in an hour, {share}% blocked"


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"
