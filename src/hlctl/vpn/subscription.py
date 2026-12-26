"""Render what a VPN app downloads: the share link, headers and Happ routing profile."""

import base64
import json
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from pydantic import BaseModel

from hlctl.inventory.models import HappRouting


class LinkSettings(BaseModel):
    host: str
    port: int
    server_name: str
    public_key: str
    short_id: str
    fingerprint: str
    spider_x: str
    flow: str


def vless_link(link: LinkSettings, uuid: str, title: str, xhttp_path: str | None = None) -> str:
    # Vision (the flow) works on plain TCP only.
    transport = (
        {"type": "xhttp", "path": xhttp_path, "mode": "auto"}
        if xhttp_path
        else {"type": "tcp", "flow": link.flow}
    )
    query = urlencode(
        {
            **transport,
            "security": "reality",
            "pbk": link.public_key,
            "fp": link.fingerprint,
            "sni": link.server_name,
            "sid": link.short_id,
            "spx": link.spider_x,
        },
        quote_via=quote,
        safe="",
    )
    return f"vless://{quote(uuid, safe='')}@{link.host}:{link.port}?{query}#{quote(title, safe='')}"


class ExtraLink(BaseModel):
    """Differences from the main link. `uuid` and `xhttp_path` are set for XHTTP only."""

    name: str
    fingerprint: str
    uuid: str | None = None
    xhttp_path: str | None = None


def extra_link(link: LinkSettings, extra: ExtraLink, uuid: str) -> str:
    changed = link.model_copy(update={"fingerprint": extra.fingerprint})
    return vless_link(changed, extra.uuid or uuid, extra.name, extra.xhttp_path)


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def header_text(value: str) -> str:
    """HTTP headers are ASCII; anything else goes as `base64:…`."""
    if value.isascii() and value.isprintable():
        return value
    return "base64:" + _b64(value)


def happ_profile(routing: HappRouting, geo_base_url: str, last_updated: int) -> dict[str, object]:
    """Happ's routing profile. Happ expects booleans as strings."""
    return {
        "Name": routing.name,
        "GlobalProxy": "true",
        "RemoteDNSType": _DNS_TYPES[routing.remote_dns.type],
        "RemoteDNSDomain": routing.remote_dns.address,
        "RemoteDNSIP": routing.remote_dns.ip,
        "DomesticDNSType": _DNS_TYPES[routing.domestic_dns.type],
        "DomesticDNSDomain": routing.domestic_dns.address,
        "DomesticDNSIP": routing.domestic_dns.ip,
        "Geoipurl": f"{geo_base_url}/geoip.dat",
        "Geositeurl": f"{geo_base_url}/geosite.dat",
        "LastUpdated": str(last_updated),
        "DnsHosts": routing.dns_hosts,
        "DirectSites": routing.direct_sites,
        "DirectIp": routing.direct_ip,
        "ProxySites": [],
        "ProxyIp": [],
        "BlockSites": routing.block_sites,
        "BlockIp": routing.block_ip,
        "DomainStrategy": "IPIfNonMatch",
        "FakeDNS": "false",
    }


_DNS_TYPES = {"doh": "DoH", "dou": "DoU"}


def happ_routing_link(profile: dict[str, object]) -> str:
    compact = json.dumps(profile, separators=(",", ":"), ensure_ascii=False)
    return "happ://routing/onadd/" + _b64(compact)


@dataclass(frozen=True)
class Rendered:
    body: str
    headers: dict[str, str]


def render(
    *,
    links: list[str],
    title: str,
    update_interval_hours: int,
    support_url: str,
    announce: str,
    up: int,
    down: int,
    routing_link: str,
) -> Rendered:
    headers = {
        "content-type": "text/plain; charset=utf-8",
        "cache-control": "no-store",
        "profile-title": header_text(title),
        "profile-update-interval": str(update_interval_hours),
        "subscription-userinfo": f"upload={up}; download={down}; total=0; expire=0",
        "routing": routing_link,
    }
    if support_url:
        headers["support-url"] = support_url
    if announce:
        headers["announce"] = header_text(announce)
    return Rendered(body=_b64("\n".join(links)), headers=headers)
