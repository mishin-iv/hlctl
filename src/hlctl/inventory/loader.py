"""Read and cross-check a config repo."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import Field, TypeAdapter, ValidationError

from hlctl.errors import ConfigError
from hlctl.inventory.models import (
    Node,
    Person,
    ScheduleItem,
    Schedules,
    Site,
    Subscription,
    VpnServer,
)

AnyDocument = Annotated[
    Site | Node | Person | VpnServer | Subscription | Schedules, Field(discriminator="kind")
]
_adapter: TypeAdapter[AnyDocument] = TypeAdapter(AnyDocument)

FOLDERS = ("nodes", "people", "vpn", "telegram")


@dataclass
class Inventory:
    site: Site
    vpn: VpnServer
    subscription: Subscription
    nodes: list[Node] = field(default_factory=list[Node])
    people: list[Person] = field(default_factory=list[Person])
    schedules: list[ScheduleItem] = field(default_factory=list[ScheduleItem])

    @property
    def admins(self) -> list[int]:
        return [p.telegram_id for p in self.people if "admins" in p.groups]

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
    files = [site_file]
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
    for server in servers:
        if server.node not in {n.name for n in nodes}:
            problems.append(f"VpnServer: node {server.node!r} is not in nodes/")
    if not any("admins" in p.groups for p in people):
        problems.append("people/: at least one person must be in group 'admins'")
    if problems:
        raise ConfigError("\n".join(problems))
    return Inventory(sites[0], servers[0], subs[0], nodes, people, schedules)


def _duplicates(label: str, values: list[str]) -> list[str]:
    return [f"duplicate {label}: {v}" for v in sorted({v for v in values if values.count(v) > 1})]
