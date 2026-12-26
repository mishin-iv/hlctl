"""The one file hl-api reads. `hlctl api render` builds it from config and secrets."""

import hashlib
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from hlctl.errors import ConfigError, SecretError
from hlctl.inventory.loader import Inventory
from hlctl.inventory.models import GenerateSpec, HappRouting, VpnServer
from hlctl.secrets.store import SecretStore
from hlctl.telegram.outbox import ScheduleSettings
from hlctl.vpn.subscription import ExtraLink, LinkSettings

Scope = Literal["vpn:self", "vpn:admin", "telegram:send"]

TOKENS: dict[str, list[Scope]] = {
    "cli": ["vpn:self", "vpn:admin"],
    "public-bot": ["vpn:self", "telegram:send"],
    "admin-bot": ["vpn:admin", "telegram:send"],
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


class ConfigPerson(Frozen):
    name: str
    telegram_id: int


class ApiSettings(Frozen):
    tokens: list[TokenSettings]
    threexui: ThreexuiSettings
    link: LinkSettings
    extra_links: list[ExtraLink] = []
    xhttp: bool = False
    subscription: SubscriptionSettings
    people: list[ConfigPerson]
    admins: list[int] = []
    schedules: list[ScheduleSettings] = []
    poll_seconds: int = 300


def _extra_links(vpn: VpnServer, store: SecretStore) -> list[ExtraLink]:
    links: list[ExtraLink] = []
    for server in vpn.extra_servers:
        link = ExtraLink(name=server.name, fingerprint=server.fingerprint)
        if server.transport == "xhttp" and vpn.xhttp is not None:
            link.xhttp_path = store.get(vpn.xhttp.path.ref)
        links.append(link)
    return links


def build(inventory: Inventory, store: SecretStore) -> ApiSettings:
    vpn, sub = inventory.vpn, inventory.subscription
    try:
        login = PanelLogin.model_validate_json(store.get(vpn.threexui.login.ref))
    except ValidationError:
        # The validation message would quote the secret, so it is dropped.
        raise SecretError(
            f"{vpn.threexui.login.ref} must be JSON with username, password and base_path"
        ) from None
    prefix = store.ensure(PREFIX_SECRET, sub.prefix.generate)
    spec = GenerateSpec(kind="token", length=43)
    tokens = [
        TokenSettings(
            client=name,
            sha256=hashlib.sha256(store.ensure(token_secret(name), spec).encode()).hexdigest(),
            scopes=scopes,
        )
        for name, scopes in TOKENS.items()
    ]
    return ApiSettings(
        tokens=tokens,
        threexui=ThreexuiSettings(
            url=vpn.threexui.url,
            inbound_id=vpn.threexui.inbound_id,
            tls_verify=vpn.threexui.tls_verify,
            login=login,
        ),
        link=LinkSettings(
            host=vpn.link.host,
            port=vpn.link.port,
            server_name=vpn.link.server_name,
            public_key=store.get(vpn.link.public_key.ref),
            short_id=store.get(vpn.link.short_id.ref),
            fingerprint=vpn.link.fingerprint,
            spider_x=vpn.link.spider_x,
            flow=vpn.link.flow,
        ),
        extra_links=_extra_links(vpn, store),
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
