"""Turn a config repo into the files and containers it describes. No secrets, no side effects."""

import json
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Any, cast

import yaml
from pydantic import BaseModel, ConfigDict

from hlctl import __version__
from hlctl.api import settings as api_settings
from hlctl.dns import config as dns
from hlctl.engine.template import Placeholders
from hlctl.errors import ConfigError
from hlctl.ingress import config as ingress
from hlctl.inventory.loader import Inventory
from hlctl.inventory.models import GenerateSpec, GeoFiles
from hlctl.monitoring import config as monitoring
from hlctl.telegram import settings as telegram_settings
from hlctl.vpn.xray import legacy_config, tcp_config, xhttp_config
from hlctl.web import settings as web_settings

CONTAINER_UID = 10001
GEO = "/var/lib/hl/geo"
CONFIG_LABEL = "hl.config"
PROJECT_LABEL = "hl.project"
# Filled in at apply: a hash of the project's files. When a file or a secret changes, the
# label changes, and Compose recreates the container.
CONFIG_HASH = "{{hl:config}}"
IMAGE = "ghcr.io/mishin-iv/hlctl"


class Stored(BaseModel):
    # Unknown keys are fine: the history may have been written by a newer version.
    model_config = ConfigDict(extra="ignore", frozen=True)


class File(Stored):
    path: str
    text: str
    mode: int = 0o600
    owner: int = 0


class Folder(Stored):
    """Created if missing. Its contents are data and never touched."""

    path: str
    owner: int = 0
    mode: int = 0o700


class Project(Stored):
    """One Compose project. Its files are written before its containers start."""

    name: str
    files: list[File]
    folders: list[Folder] = []
    # A SQLite file the project migrates by itself. It is copied before an update.
    database: str | None = None
    # VPN users notice when it restarts, so a change needs an admin's yes after merging.
    manual: bool = False

    @property
    def compose_file(self) -> str:
        return compose_path(self.name)


class Render(Stored):
    projects: list[Project]
    # Secrets that hlctl creates by itself when they are missing.
    generated: dict[str, GenerateSpec] = {}
    reality_keys: list[str] = []
    geo: GeoFiles | None = None


def compose_path(project: str) -> str:
    return f"/srv/hl/platform/{project}/compose.yaml"


def render(inventory: Inventory) -> Render:
    """Projects come in start order: hl-api gives its people to the VPN servers and serves
    the bots."""
    if inventory.hlctl_version not in (None, __version__):
        raise ConfigError(
            f"hl.lock asks for hlctl {inventory.hlctl_version}, this is {__version__}"
        )
    store = Placeholders()
    projects: list[Project] = []
    if inventory.vpn.legacy is not None:
        settings = legacy_config(inventory.vpn, store)
        # Root without any right but opening port 443, so its files have to be root's own.
        projects.append(_project("hl-legacy", "legacy.json", settings, [GEO], manual=True, uid=0))
    if inventory.vpn.tcp is not None:
        settings = tcp_config(inventory.vpn, store)
        projects.append(_project("hl-tcp", "tcp.json", settings, [GEO], manual=True))
    if inventory.vpn.xhttp is not None:
        settings = xhttp_config(inventory.vpn, store)
        projects.append(_project("hl-xhttp", "xhttp.json", settings, [GEO], manual=True))
    projects.append(
        _project(
            "hl-api",
            "api.json",
            api_settings.build(inventory, store),
            ["/var/lib/hl/api", GEO],
            database="/var/lib/hl/api/hl.db",
        )
    )
    if inventory.bots is not None:
        settings = telegram_settings.build(inventory, store)
        projects.append(_project("hl-telegram", "bots.json", settings))
    if inventory.web is not None:
        settings = web_settings.build(inventory.web, store)
        projects.append(_project("hl-web", "web.json", settings))
    if inventory.ingress is not None:
        found = inventory.ingress
        more = {ingress.WEBSITE: ingress.website(found)}
        projects.append(_ready_made(ingress.WEBSITE, {}, [], more))
        texts = ingress.files(found, inventory.site, inventory.subscription, store)
        # A VPN server needs its website for every new connection, not only for visitors.
        needed = inventory.vpn.tcp is not None and inventory.vpn.tcp.site == ingress.TLS
        traefik = _ready_made(ingress.NAME, texts, [ingress.CERTIFICATES], {})
        projects.append(traefik.model_copy(update={"manual": needed}))
    if inventory.dns is not None:
        node = inventory.node(inventory.dns.node)
        more = {dns.NAME: dns.service(inventory.dns, node, inventory.site)}
        texts = dns.files(inventory.dns, store)
        projects.append(_ready_made(dns.NAME, texts, [dns.LISTS], more))
    if inventory.monitoring is not None:
        name = monitoring.NAME
        more = {"hl-victoria": {"command": [monitoring.retention(inventory.monitoring)]}}
        texts = monitoring.files(store, dns=inventory.dns is not None)
        data = ["/var/lib/hl/victoria", "/var/lib/hl/grafana"]
        projects.append(_ready_made(name, texts, data, more))
    return Render(
        projects=projects,
        generated=store.generated,
        reality_keys=store.reality_keys,
        geo=inventory.subscription.geo_files,
    )


def _project(
    name: str,
    settings_name: str,
    settings: BaseModel,
    data: list[str] | None = None,
    database: str | None = None,
    manual: bool = False,
    uid: int = CONTAINER_UID,
) -> Project:
    text = json.dumps(settings.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    run = f"/var/lib/hl/run/{name}"
    return Project(
        name=name,
        folders=[
            Folder(path=run, owner=uid),
            # The geo files are public, and every server reads them.
            *(
                Folder(path=path, owner=CONTAINER_UID, mode=0o755 if path == GEO else 0o700)
                for path in data or []
            ),
        ],
        files=[
            File(path=f"{run}/{settings_name}", text=text, mode=0o400, owner=uid),
            File(path=compose_path(name), text=_compose(name)),
        ],
        database=database,
        manual=manual,
    )


def _ready_made(
    name: str, texts: dict[str, str], data: list[str], more: dict[str, dict[str, Any]]
) -> Project:
    """A project of other people's images. `texts` are its files, `more` completes its compose
    file."""
    run = f"/var/lib/hl/run/{name}"
    # Every folder by itself, so all of them belong to the containers' user.
    inner = {str(folder) for path in texts for folder in PurePosixPath(path).parents} - {"."}
    folders = [run, *(f"{run}/{path}" for path in sorted(inner)), *data]
    return Project(
        name=name,
        folders=[Folder(path=path, owner=CONTAINER_UID) for path in folders],
        files=[
            *(
                File(path=f"{run}/{path}", text=text, mode=0o400, owner=CONTAINER_UID)
                for path, text in texts.items()
            ),
            File(path=compose_path(name), text=_compose(name, more)),
        ],
    )


def _compose(name: str, more: dict[str, dict[str, Any]] | None = None) -> str:
    """`more` adds to the lists and mappings of a service."""
    source = files("hlctl.deploy").joinpath(f"{name}.yaml").read_text(encoding="utf-8")
    document = cast(dict[str, Any], yaml.safe_load(source))
    for service, additions in (more or {}).items():
        for key, value in additions.items():
            found = document["services"][service][key]
            document["services"][service][key] = (
                found | value if isinstance(value, dict) else found + value
            )
    for service in document["services"].values():
        if service["image"].startswith(f"{IMAGE}:"):
            service["image"] = f"{IMAGE}:v{__version__}"
        service["labels"] = {PROJECT_LABEL: name, CONFIG_LABEL: CONFIG_HASH}
    return "# Written by hlctl. Changes made here are reported and overwritten.\n" + yaml.safe_dump(
        document, sort_keys=False, width=1000
    )
