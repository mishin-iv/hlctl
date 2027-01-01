"""Read and cross-check a config repo."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import Field, TypeAdapter, ValidationError

from hlctl.errors import ConfigError
from hlctl.inventory.models import (
    Dns,
    Health,
    Ingress,
    Lock,
    Monitoring,
    Node,
    Person,
    ScheduleItem,
    Schedules,
    Site,
    Subscription,
    TelegramBots,
    TextsFile,
    VpnServer,
    Web,
)
from hlctl.telegram import texts as telegram_texts

AnyDocument = Annotated[
    Site
    | Lock
    | Health
    | Web
    | Monitoring
    | Dns
    | Ingress
    | Node
    | Person
    | VpnServer
    | Subscription
    | Schedules
    | TelegramBots
    | TextsFile,
    Field(discriminator="kind"),
]
_adapter: TypeAdapter[AnyDocument] = TypeAdapter(AnyDocument)

OPTIONAL = (
    "hl.lock",
    "health.yaml",
    "web.yaml",
    "monitoring.yaml",
    "dns.yaml",
    "ingress.yaml",
)
FOLDERS = ("nodes", "people", "vpn", "telegram", "telegram/texts")


@dataclass
class Inventory:
    site: Site
    vpn: VpnServer
    subscription: Subscription
    nodes: list[Node] = field(default_factory=list[Node])
    people: list[Person] = field(default_factory=list[Person])
    schedules: list[ScheduleItem] = field(default_factory=list[ScheduleItem])
    bots: TelegramBots | None = None
    texts: dict[str, str] = field(default_factory=dict[str, str])
    hlctl_version: str | None = None
    health: Health = field(default_factory=lambda: Health(apiVersion="hl/v1", kind="Health"))
    web: Web | None = None
    monitoring: Monitoring | None = None
    dns: Dns | None = None
    ingress: Ingress | None = None

    @property
    def observed(self) -> bool:
        """Somebody looks at the services, so the agent collects their state."""
        return self.web is not None or self.monitoring is not None

    @property
    def admins(self) -> list[int]:
        return [p.telegram_id for p in self.people if "admins" in p.groups]

    def node(self, name: str) -> Node:
        return next(n for n in self.nodes if n.name == name)

    def person(self, name: str) -> Person:
        return next(p for p in self.people if p.name == name)


def _read(path: Path) -> AnyDocument:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    try:
        return _adapter.validate_python(raw)
    except ValidationError as exc:
        lines = [
            f"{path}: {'.'.join(str(p) for p in err['loc'][1:]) or 'file'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ConfigError("\n".join(lines)) from exc


def load(root: Path) -> Inventory:
    """Load every document under `root`, reporting all problems at once."""
    site_file = root / "site.yaml"
    if not site_file.is_file():
        raise ConfigError(f"{site_file}: not found")
    files = [site_file, *(p for n in OPTIONAL for p in root.glob(n))]
    for folder in FOLDERS:
        files += sorted((root / folder).glob("*.yaml"))

    problems: list[str] = []
    documents: list[AnyDocument] = []
    for path in files:
        try:
            documents.append(_read(path))
        except ConfigError as exc:
            problems.append(str(exc))

    def of[T](kind: type[T]) -> list[T]:
        return [doc for doc in documents if isinstance(doc, kind)]

    sites, servers, subs = of(Site), of(VpnServer), of(Subscription)
    nodes, people = of(Node), of(Person)
    schedules = [item for document in of(Schedules) for item in document.items]
    if problems:
        raise ConfigError("\n".join(problems))
    for label, found in (("Site", sites), ("VpnServer", servers), ("Subscription", subs)):
        if len(found) != 1:
            problems.append(f"expected exactly one {label}, found {len(found)}")
    problems += _duplicates("node name", [n.name for n in nodes])
    problems += _duplicates("person name", [p.name for p in people])
    problems += _duplicates("telegram_id", [str(p.telegram_id) for p in people])
    problems += _duplicates("schedule name", [s.name for s in schedules])
    for schedule in schedules:
        if schedule.to not in {p.name for p in people}:
            problems.append(f"schedule {schedule.name!r}: {schedule.to!r} is not in people/")
    for document in (*servers, *of(Dns)):
        if document.node not in {n.name for n in nodes}:
            problems.append(f"{document.kind}: node {document.node!r} is not in nodes/")
    if any(server.ad_blocking for server in servers) and not of(Dns):
        problems.append("VpnServer: ad_blocking needs dns.yaml")
    for ingress in of(Ingress):
        for own in (
            {sites[0].domain, f"www.{sites[0].domain}"} & ingress.routes.keys() if sites else ()
        ):
            problems.append(f"Ingress: {own} already leads to the website")
        for name in ingress.follow_address if sites else ():
            if not f".{name}".endswith(f".{sites[0].domain}"):
                problems.append(f"Ingress: follow_address: {name} is not in {sites[0].domain}")
    if not any("admins" in p.groups for p in people):
        problems.append("people/: at least one person must be in group 'admins'")
    bots, texts = of(TelegramBots), {t.language: t.texts for t in of(TextsFile)}
    if len(bots) > 1:
        problems.append(f"expected at most one TelegramBots, found {len(bots)}")
    problems += _telegram(bots[0] if bots else None, texts, schedules)
    if problems:
        raise ConfigError("\n".join(problems))
    return Inventory(
        sites[0],
        servers[0],
        subs[0],
        nodes,
        people,
        schedules,
        bots[0] if bots else None,
        dict(texts[bots[0].language]) if bots else {},
        next((lock.hlctl for lock in of(Lock)), None),
        *of(Health)[:1],
        web=next(iter(of(Web)), None),
        monitoring=next(iter(of(Monitoring)), None),
        dns=next(iter(of(Dns)), None),
        ingress=next(iter(of(Ingress)), None),
    )


def _telegram(
    bots: TelegramBots | None, texts: dict[str, dict[str, str]], schedules: list[ScheduleItem]
) -> list[str]:
    problems = [
        f"schedule {s.name!r}: the {s.bot} bot is not in TelegramBots"
        for s in schedules
        if bots is None or getattr(bots, s.bot) is None
    ]
    if bots is None:
        return problems
    if bots.language not in texts:
        return [*problems, f"TelegramBots: there are no texts in {bots.language!r}"]
    keys = [s.text for s in schedules]
    found = telegram_texts.check(texts[bots.language], bots.public is not None, keys)
    return problems + [f"telegram/texts, {bots.language}: {p}" for p in found]


def _duplicates(label: str, values: list[str]) -> list[str]:
    return [f"duplicate {label}: {v}" for v in sorted({v for v in values if values.count(v) > 1})]
