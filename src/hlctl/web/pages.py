"""What the pages say. Turns the answers of hl-api into sentences, bars and rows."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from hlctl.api.views import Overview
from hlctl.format import size
from hlctl.vpn.views import DayUsage, EventView, PersonView

SILENT_MINUTES = 5
_UNITS = [(10**12, "TB"), (10**9, "GB"), (10**6, "MB"), (1, "bytes")]


def now() -> datetime:
    return datetime.now(UTC)


def _people(number: int) -> str:
    return "1 person" if number == 1 else f"{number} people"


# Overview


def headline(view: Overview) -> str:
    down = [s.name for s in view.services if not s.up]
    seen = view.server.seen_at
    if seen is None or (now() - seen).total_seconds() > SILENT_MINUTES * 60:
        first = "The agent on the server is silent, so this page may be out of date."
    elif down:
        first = f"{', '.join(down)} {'is' if len(down) == 1 else 'are'} not up."
    elif view.server.alerts:
        count = len(view.server.alerts)
        first = "One thing needs a look." if count == 1 else f"{count} things need a look."
    else:
        first = "Everything is up."
    waiting = view.server.approval
    if waiting and waiting.state == "waiting":
        first += " One change is waiting for you."
    return first


@dataclass(frozen=True)
class Bar:
    label: str
    title: str
    value: str
    percent: float


@dataclass(frozen=True)
class Chart:
    unit: str
    bars: list[Bar]


def chart(days: list[DayUsage]) -> Chart:
    """One unit for the whole chart, so the numbers can be compared at a glance."""
    totals = [d.up + d.down for d in days]
    top = max(totals, default=0) or 1
    scale, unit = next((s, u) for s, u in _UNITS if top >= s)
    # Whole numbers when they are precise enough.
    digits = 0 if top >= 10 * scale else 1
    return Chart(
        unit,
        [
            Bar(
                label=f"{date.fromisoformat(d.day).day}",
                title=f"{date.fromisoformat(d.day):%d %b}: {size(d.down)} down, {size(d.up)} up",
                value=f"{total / scale:.{digits}f}" if total else "",
                percent=round(100 * total / top, 1),
            )
            for d, total in zip(days, totals, strict=True)
        ],
    )


@dataclass(frozen=True)
class Part:
    name: str
    bytes: int
    percent: float


def memory(view: Overview) -> list[Part]:
    """Services first, then everything else on the server, then what is free."""
    if view.host is None:
        return []
    total, free = view.host.memory_total, view.host.memory_free
    parts = [(s.name, s.memory) for s in view.services if s.memory]
    parts.sort(key=lambda part: -part[1])
    system = max(total - free - sum(value for _, value in parts), 0)
    parts += [("System", system), ("Free", free)]
    return [Part(name, value, round(100 * value / total, 1)) for name, value in parts]


_SENTENCES = {
    "request-access": "{} asked for VPN access",
    "claim-legacy": "{} moved from an old key to a link",
    "approve": "{} got VPN access",
    "decline": "{} was declined",
    "enable": "{} was switched on",
    "disable": "{} was switched off",
    "reset": "{} got a new link",
    "ads-off": "Ads are blocked for {}",
    "ads-on": "Ads are no longer blocked for {}",
    "import-legacy": "The old keys were imported",
    "approved": "Change {} was approved",
    "applied": "Change {} was applied",
    "not-applied": "Change {} was not applied",
    "address": "The DNS records follow the home address {}",
}


def sentence(event: EventView) -> tuple[str, bool]:
    """The text, and whether it is bad news."""
    commit = event.action in ("approved", "applied", "not-applied")
    subject = event.subject[:7] if commit else event.subject
    text = _SENTENCES.get(event.action, event.action + ": {}")
    return text.format(subject), event.action == "not-applied"


# Changes


@dataclass
class Step:
    """One line of a plan, with the changed lines of its file."""

    parts: list[tuple[str, str]]  # (kind, text)
    diff: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


def plan(markdown: str) -> list[Step]:
    """The agent's plan is Markdown of a known shape: list items and diffs."""
    steps: list[Step] = []
    fence = ""
    for line in markdown.splitlines():
        if fence:
            if line.strip() == fence:
                fence = ""
            elif steps:
                kind = {"+": "p", "-": "m"}.get(line[:1], "")
                steps[-1].diff.append((kind, line))
        elif line.startswith("```"):
            fence = line[: len(line) - len(line.lstrip("`"))]
        elif line.strip():
            steps.append(Step(_inline(line.removeprefix("- "))))
    return steps


def _inline(text: str) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    for number, piece in enumerate(text.split("`")):
        if number % 2:
            parts.append(("code", piece))
            continue
        parts += [("strong" if n % 2 else "", p) for n, p in enumerate(piece.split("**"))]
    return [part for part in parts if part[1]]


# People


def access(person: PersonView) -> str:
    if person.status == "pending":
        return "Waits for approval"
    if person.status == "disabled":
        return "Switched off"
    if person.has_subscription:
        return "New link"
    return "Old key" if person.has_legacy_key else "No key yet"


def on_old_key(person: PersonView) -> bool:
    return access(person) == "Old key"


_FILTERS: dict[str, tuple[str, Callable[[PersonView], bool]]] = {
    "all": ("Everyone", lambda _: True),
    "online": ("Connected", lambda p: p.online),
    "waiting": ("Waiting", lambda p: p.status == "pending"),
    "old": ("Still on an old key", on_old_key),
    "off": ("Switched off", lambda p: p.status == "disabled"),
}


def filters(people: list[PersonView]) -> list[tuple[str, str, int]]:
    return [
        (key, title, sum(1 for p in people if wanted(p)))
        for key, (title, wanted) in _FILTERS.items()
    ]


@dataclass(frozen=True)
class Row:
    id: int
    name: str
    username: str
    access: str
    month: str
    person: PersonView


def people(everyone: list[PersonView], query: str, show: str) -> list[Row]:
    needle = query.strip().lstrip("@").lower()
    wanted = _FILTERS[show][1]
    found = [
        p
        for p in everyone
        if wanted(p) and needle in f"{p.username or ''} {p.display_name}".lower()
    ]
    found.sort(
        key=lambda p: (p.status != "pending", not p.online, -(p.month.up + p.month.down), p.id)
    )
    return [
        Row(
            id=p.id,
            name=p.display_name or p.username or f"Person {p.id}",
            username=f"@{p.username}" if p.username and p.display_name else "",
            access=access(p),
            month=size(p.month.up + p.month.down),
            person=p,
        )
        for p in found
    ]


def people_headline(everyone: list[PersonView]) -> str:
    active = [p for p in everyone if p.status == "active"]
    old = sum(on_old_key(p) for p in active)
    waiting = sum(p.status == "pending" for p in everyone)
    text = f"{_people(len(active))} can use the VPN"
    text += f", {old} still on an old key." if old else "."
    online = sum(p.online for p in everyone)
    text += f" {_people(online)} {'is' if online == 1 else 'are'} connected now."
    if waiting:
        text += f" {_people(waiting)} {'waits' if waiting == 1 else 'wait'} for you."
    return text
