"""Models of the files in a config repo. Unknown keys are rejected."""

import re
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from cronsim import CronSim, CronSimError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

API_VERSION = "hl/v1"

Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=63)]
TextKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=63)]
Domain = Annotated[
    str, StringConstraints(pattern=r"^([a-z0-9_]([a-z0-9_-]*[a-z0-9])?\.)+[a-z0-9-]*[a-z0-9]$")
]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

SECRET_PATH = re.compile(r"^kv(/[a-z0-9][a-z0-9-]*)+$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SecretRef(Strict):
    """A value that lives in the secret store, never in the config repo."""

    ref: str

    @field_validator("ref")
    @classmethod
    def _path(cls, value: str) -> str:
        if not SECRET_PATH.match(value):
            raise ValueError("must look like kv/<area>/<name>")
        return value


class GenerateSpec(Strict):
    kind: Literal["path", "token"]
    length: int = Field(default=32, ge=12, le=128)


class Generated(Strict):
    """A random value that hlctl creates once and keeps in the secret store."""

    generate: GenerateSpec


class Document(Strict):
    apiVersion: Literal["hl/v1"]


class Site(Document):
    kind: Literal["Site"]
    domain: str
    timezone: Literal["UTC"] = "UTC"


class Lock(Document):
    """`hl.lock`: the hlctl version this config is written for."""

    kind: Literal["Lock"]
    hlctl: str = Field(pattern=r"^\d+\.\d+\.\d+$")


class Health(Document):
    """`health.yaml`: when the admins hear about the server. Every value has a default."""

    kind: Literal["Health"]
    # Extra addresses that must answer 200. The site and the subscriptions are always checked.
    http: dict[Name, str] = {}
    disk_percent: int = Field(default=85, ge=1, le=100)
    memory_percent: int = Field(default=92, ge=1, le=100)
    swap_percent: int = Field(default=75, ge=1, le=100)
    temperature: int = Field(default=75, ge=30, le=110)
    certificate_days: int = Field(default=14, ge=1, le=60)
    # An address called every 5 minutes, so an outside service notices when the server is down.
    heartbeat: SecretRef | None = None


class Web(Document):
    """`web.yaml`: turns the web interface on."""

    kind: Literal["Web"]
    # What to call the containers and systemd services (`x.service`), in this order.
    # Containers that are not listed come last, under their own name.
    services: dict[str, str] = {}
    # Where the reader's browser finds Grafana. Adds links to its dashboards.
    grafana: str | None = Field(default=None, pattern=r"^https?://[\w.:-]+$")


class Monitoring(Document):
    """`monitoring.yaml`: turns on the metrics and their dashboards."""

    kind: Literal["Monitoring"]
    retention_days: int = Field(default=90, ge=1, le=1000)


class Forwarder(Strict):
    """A public resolver, asked over HTTPS."""

    url: str = Field(pattern=r"^https://[^\s,()]+$")
    # Its address, so that finding it needs no DNS.
    ip: str

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        return str(ip_address(value))


class Dns(Document):
    """`dns.yaml`: turns on the DNS server with ad blocking for the home network."""

    kind: Literal["Dns"]
    # It answers on the LAN address of this node.
    node: Name
    # All are asked at the same time and the fastest answer wins.
    forwarders: list[Forwarder] = Field(min_length=1)
    # Lists of domains, downloaded once a day.
    block_lists: list[Annotated[str, StringConstraints(pattern=r"^https://[^\s,]+$")]] = []
    # These win over every list. A domain includes everything below it.
    allow: list[Domain] = []
    block: list[Domain] = []


class Route(Strict):
    """Where a name leads. Exactly one of the two."""

    # A web server on this machine. Traefik gets the certificate and removes the encryption.
    to: str | None = Field(default=None, pattern=r"^http://[\w.-]+:\d{1,5}$")
    # Host and port of a web server with a certificate of its own. It gets the connection as it is.
    passthrough: str | None = Field(default=None, pattern=r"^[\w.-]+:\d{1,5}$")

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.to is None) == (self.passthrough is None):
            raise ValueError("needs either to or passthrough")
        return self


class Ingress(Document):
    """`ingress.yaml`: turns on Traefik, for the website, the subscriptions and more names."""

    kind: Literal["Ingress"]
    # May change the DNS records of the zone. Let's Encrypt asks for one as a proof.
    cloudflare_token: SecretRef
    acme_server: str = Field(
        default="https://acme-v02.api.letsencrypt.org/directory", pattern=r"^https://"
    )
    # The folder with the files of the site's own domain.
    website: str = Field(pattern=r"^/[\w./-]+$")
    routes: dict[Domain, Route] = {}
    # A records at Cloudflare that always get the public address of this server. They must exist.
    follow_address: list[Domain] = []


class Lan(Strict):
    ipv4: str

    @field_validator("ipv4")
    @classmethod
    def _ip(cls, value: str) -> str:
        return str(ip_address(value))


class Node(Document):
    kind: Literal["Node"]
    name: Name
    os: Literal["linux"]
    model: str
    roles: list[str]
    lan: Lan


class Person(Document):
    kind: Literal["Person"]
    name: Name
    telegram_id: int = Field(gt=0)
    groups: list[Literal["admins", "vpn"]] = []


class ThreexuiConfig(Strict):
    url: str
    inbound_id: int = Field(gt=0)
    login: SecretRef
    tls_verify: bool = True

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("must be an http(s) URL")
        return value.rstrip("/")


class LinkConfig(Strict):
    """What a client needs to connect. Reality values are secret references."""

    host: str
    port: int = Field(default=443, gt=0, lt=65536)
    server_name: str
    public_key: SecretRef
    short_id: SecretRef
    fingerprint: str = "chrome"
    spider_x: str = "/"
    flow: str = "xtls-rprx-vision"


class TcpConfig(Strict):
    """A Reality server in its own container, with its own key. hl-api gives it the people."""

    # Where a visitor without a key ends up: host and port of the real website, with TLS.
    site: str = Field(pattern=r"^[\w.-]+:\d{1,5}$")
    # Whether subscriptions use this server's key instead of the one in `link`. Off, the
    # server runs and can be tried, and nobody is sent to it.
    listed: bool = False


class LegacyConfig(Strict):
    """Takes over a server with its key, so its links keep working. Needs `backend: xray` once
    the panel is gone; before that it can run next to the panel on another port."""

    # Where connections with another key go: the server of `tcp`, or the website.
    site: str = Field(pattern=r"^[\w.-]+:\d{1,5}$")
    port: int = Field(default=443, gt=0, lt=65536)
    # Every name and short id that an old link may have.
    server_names: list[str] = Field(min_length=1)
    private_key: SecretRef
    short_ids: list[SecretRef] = Field(min_length=1)


class XhttpConfig(Strict):
    """A separate Xray behind the main port's fallback. hl-api gives it the same people."""

    path: SecretRef
    # One more key that belongs to nobody, to phase out a link that was shared.
    shared_uuid: SecretRef | None = None


class AdBlocking(Strict):
    """Lets VPN users have the DNS server of `dns.yaml`. Needs that file.

    Their app gets `address` as its DNS server. The servers of hlctl catch questions to that
    address and pass them to hl-dns. Take a public server that blocks ads too: it answers when
    somebody connects through another server."""

    address: str
    # For everybody with a subscription who has not chosen otherwise.
    default: bool = False

    @field_validator("address")
    @classmethod
    def _public(cls, value: str) -> str:
        address = ip_address(value)
        # Apps send private addresses past the VPN.
        if not address.is_global or address.version != 4:
            raise ValueError("must be a public IPv4 address")
        return str(address)


class ExtraServer(Strict):
    """One more entry in every subscription, to try another way to connect."""

    name: str = Field(min_length=1, max_length=40)
    fingerprint: str = "chrome"
    transport: Literal["tcp", "xhttp"] = "tcp"


class VpnServer(Document):
    kind: Literal["VpnServer"]
    node: Name
    # Who holds the old keys: the 3x-ui panel, or nobody but hlctl itself.
    backend: Literal["threexui", "xray"]
    threexui: ThreexuiConfig | None = None
    link: LinkConfig
    extra_servers: list[ExtraServer] = []
    legacy: LegacyConfig | None = None
    tcp: TcpConfig | None = None
    xhttp: XhttpConfig | None = None
    ad_blocking: AdBlocking | None = None
    # What the servers of hlctl refuse to open. Private addresses are always blocked.
    block_sites: list[str] = []
    block_ip: list[str] = []

    @model_validator(mode="after")
    def _xhttp_is_set(self) -> Self:
        if self.xhttp is None and any(s.transport == "xhttp" for s in self.extra_servers):
            raise ValueError("a server with transport xhttp needs the xhttp section")
        return self

    @model_validator(mode="after")
    def _backend_is_set(self) -> Self:
        if (self.backend == "threexui") != (self.threexui is not None):
            raise ValueError("the threexui section belongs to backend: threexui, and only to it")
        if self.backend == "xray" and self.legacy is None and self.tcp is None:
            raise ValueError("backend: xray needs the legacy or the tcp section")
        return self


class DnsServer(Strict):
    type: Literal["doh", "dou"]
    address: str = ""
    ip: str

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        return str(ip_address(value))


class HappRouting(Strict):
    name: str = "Homelab"
    direct_sites: list[str] = []
    direct_ip: list[str] = []
    block_sites: list[str] = []
    block_ip: list[str] = []
    remote_dns: DnsServer
    domestic_dns: DnsServer
    dns_hosts: dict[str, str] = {}


class GeoSums(Strict):
    geoip: Sha256
    geosite: Sha256


class GeoFiles(Strict):
    source: Annotated[str, StringConstraints(pattern=r"^[\w.-]+/[\w.-]+$")]
    version: str = Field(pattern=r"^[\w.-]+$")
    sha256: GeoSums


class Subscription(Document):
    kind: Literal["Subscription"]
    prefix: Generated
    # Happ shows at most 25 characters of a title and 200 of an announcement.
    title: str = Field(min_length=1, max_length=25)
    update_interval_hours: int = Field(default=6, ge=1, le=168)
    support_url: str = ""
    announce: str = Field(default="", max_length=200)
    disabled_announce: str = Field(default="Access is disabled.", max_length=200)
    happ_routing: HappRouting
    geo_files: GeoFiles


class ScheduleItem(Strict):
    name: Name
    cron: str
    bot: Literal["public", "admin"] = "admin"
    to: Name
    text: TextKey

    @field_validator("cron")
    @classmethod
    def _cron(cls, value: str) -> str:
        if len(value.split()) != 5:
            raise ValueError("must have five fields, in UTC")
        try:
            next(CronSim(value, datetime.now(UTC)))
        except (CronSimError, StopIteration):
            raise ValueError("is not a valid cron expression") from None
        return value


class Schedules(Document):
    """Messages sent at fixed times. All times are UTC."""

    kind: Literal["Schedules"]
    items: list[ScheduleItem]


class BotConfig(Strict):
    token: SecretRef


class TelegramBots(Document):
    """The bots to run. Leave one out while its token is still used elsewhere."""

    kind: Literal["TelegramBots"]
    language: str = Field(pattern=r"^[a-z]{2}$")
    public: BotConfig | None = None
    admin: BotConfig | None = None


class TextsFile(Document):
    kind: Literal["Texts"]
    language: str = Field(pattern=r"^[a-z]{2}$")
    texts: dict[TextKey, str]
