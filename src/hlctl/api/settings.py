"""The one file hl-api reads. `hlctl api render` builds it from config and secrets."""

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from hlctl.dns import config as dns
from hlctl.errors import ConfigError
from hlctl.inventory.loader import Inventory
from hlctl.inventory.models import DnsServer, GenerateSpec, HappRouting, VpnServer
from hlctl.secrets.store import SecretStore
from hlctl.telegram.outbox import ScheduleSettings
from hlctl.vpn.subscription import ExtraLink, LinkSettings
from hlctl.vpn.xray import REALITY_SECRET

Scope = Literal["vpn:self", "vpn:admin", "telegram:send", "agent", "agent:admin", "read", "metrics"]

TOKENS: dict[str, list[Scope]] = {
    "agent": ["agent"],
    "cli": ["vpn:self", "vpn:admin", "agent:admin"],
    "public-bot": ["vpn:self", "telegram:send"],
    "admin-bot": ["vpn:admin", "telegram:send", "agent:admin"],
    # Sees names, traffic and states. No links or keys, and it can't change anything.
    "web": ["read"],
    # Read by the metrics store: states and traffic, with the names of people.
    "metrics": ["metrics"],
}
PREFIX_SECRET = "kv/platform/vpn/subscription-prefix"  # noqa: S105 (a path, not a secret)


def token_secret(client: str) -> str:
    return f"kv/platform/hl-api/tokens/{client}"


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TokenSettings(Frozen):
    client: str
    sha256: str
    scopes: list[Scope]


class PanelLogin(Frozen):
    username: str
    password: str
    base_path: str = ""


class ThreexuiSettings(Frozen):
    url: str
    inbound_id: int
    tls_verify: bool
    login: PanelLogin


class SubscriptionSettings(Frozen):
    base_url: str
    prefix: str
    title: str
    update_interval_hours: int
    support_url: str
    announce: str
    disabled_announce: str
    routing: HappRouting
    # The same with the DNS server that blocks ads. None: nobody can choose it.
    ad_blocking_routing: HappRouting | None = None
    ad_blocking_default: bool = False


class ConfigPerson(Frozen):
    name: str
    telegram_id: int


class DnsSettings(Frozen):
    url: str
    password: str


class ApiSettings(Frozen):
    tokens: list[TokenSettings]
    threexui: ThreexuiSettings | None = None
    link: LinkSettings
    extra_links: list[ExtraLink] = []
    legacy: bool = False
    tcp: bool = False
    xhttp: bool = False
    subscription: SubscriptionSettings
    people: list[ConfigPerson]
    admins: list[int] = []
    schedules: list[ScheduleSettings] = []
    dns: DnsSettings | None = None
    poll_seconds: int = 10  # reading the traffic; it is stored once a minute


def _extra_links(vpn: VpnServer, store: SecretStore) -> list[ExtraLink]:
    links: list[ExtraLink] = []
    for server in vpn.extra_servers:
        link = ExtraLink(name=server.name, fingerprint=server.fingerprint)
        if server.transport == "xhttp" and vpn.xhttp is not None:
            link.xhttp_path = store.get(vpn.xhttp.path.ref)
        links.append(link)
    return links


def _link(vpn: VpnServer, store: SecretStore) -> LinkSettings:
    link = vpn.link
    if vpn.tcp is not None and vpn.tcp.listed:
        key = store.ensure_reality(REALITY_SECRET)
        public_key, short_id = key.public_key, key.short_id
    else:
        public_key, short_id = store.get(link.public_key.ref), store.get(link.short_id.ref)
    return LinkSettings(
        host=link.host,
        port=link.port,
        server_name=link.server_name,
        public_key=public_key,
        short_id=short_id,
        fingerprint=link.fingerprint,
        spider_x=link.spider_x,
        flow=link.flow,
    )


def _panel(vpn: VpnServer, store: SecretStore) -> ThreexuiSettings | None:
    panel = vpn.threexui
    if panel is None:
        return None
    return ThreexuiSettings(
        url=panel.url,
        inbound_id=panel.inbound_id,
        tls_verify=panel.tls_verify,
        login=store.get_model(panel.login.ref, PanelLogin),
    )


def _ad_blocking_routing(vpn: VpnServer, routing: HappRouting) -> HappRouting | None:
    if vpn.ad_blocking is None:
        return None
    # Plain DNS, because the server has to recognise it. It travels inside the VPN.
    dns = DnsServer(type="dou", ip=vpn.ad_blocking.address)
    return routing.model_copy(update={"remote_dns": dns})


def build(inventory: Inventory, store: SecretStore) -> ApiSettings:
    vpn, sub = inventory.vpn, inventory.subscription
    prefix = store.ensure(PREFIX_SECRET, sub.prefix.generate)
    spec = GenerateSpec(kind="token", length=43)
    tokens = [
        TokenSettings(
            client=name,
            sha256=store.ensure_digest(token_secret(name), spec),
            scopes=scopes,
        )
        for name, scopes in TOKENS.items()
    ]
    return ApiSettings(
        tokens=tokens,
        threexui=_panel(vpn, store),
        link=_link(vpn, store),
        extra_links=_extra_links(vpn, store),
        legacy=vpn.legacy is not None,
        tcp=vpn.tcp is not None,
        xhttp=vpn.xhttp is not None,
        subscription=SubscriptionSettings(
            base_url=f"https://{inventory.site.domain}",
            prefix=prefix,
            title=sub.title,
            update_interval_hours=sub.update_interval_hours,
            support_url=sub.support_url,
            announce=sub.announce,
            disabled_announce=sub.disabled_announce,
            routing=sub.happ_routing,
            ad_blocking_routing=_ad_blocking_routing(vpn, sub.happ_routing),
            ad_blocking_default=vpn.ad_blocking is not None and vpn.ad_blocking.default,
        ),
        people=[
            ConfigPerson(name=p.name, telegram_id=p.telegram_id)
            for p in inventory.people
            if p.groups
        ],
        admins=inventory.admins,
        schedules=[
            ScheduleSettings(
                name=item.name,
                cron=item.cron,
                bot=item.bot,
                recipient=inventory.person(item.to).telegram_id,
                text=item.text,
            )
            for item in inventory.schedules
        ],
        dns=DnsSettings(url=dns.API_URL, password=dns.password(store)) if inventory.dns else None,
    )


def write(settings: BaseModel, path: Path, owner: int | None) -> None:
    """Write atomically, readable only by `owner`."""
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump(settings.model_dump(mode="json"), out, indent=2, ensure_ascii=False)
    if owner is not None:
        os.chown(temporary, owner, owner)
    temporary.replace(path)


def read[T: Frozen](path: Path, kind: type[T]) -> T:
    try:
        return kind.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"{path}: {exc.strerror}") from exc
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, e["loc"])) for e in exc.errors())
        raise ConfigError(f"{path}: invalid settings ({fields})") from None
