"""The configs of the VPN servers that hlctl runs itself, each in its own container.

`hl-legacy` holds port 443 with the key of an older server, so old links keep working.
`hl-tcp` speaks Reality. It listens on loopback: traffic comes from whatever holds port 443.
`hl-xhttp` gets its traffic from the fallback of a Reality server, which has already removed
the encryption, so it listens in plain text and must stay on loopback."""

from dataclasses import dataclass, replace
from typing import Any

from pydantic import RootModel

from hlctl.dns.config import LOCAL as LOCAL_DNS
from hlctl.errors import ConfigError
from hlctl.inventory.models import VpnServer
from hlctl.secrets.store import SecretStore

REALITY_SECRET = "kv/platform/vpn/reality-tcp"  # noqa: S105 (a path, not a secret)


@dataclass(frozen=True)
class LocalServer:
    name: str
    port: int
    tag: str
    listen: str | None = "127.0.0.1"

    @property
    def api_target(self) -> str:
        # An abstract socket: no port that VPN users could reach, no file left after a crash.
        return f"unix-abstract:{self.name}"


LEGACY = LocalServer("hl-legacy", 443, "legacy", listen=None)
TCP = LocalServer("hl-tcp", 8093, "tcp")
XHTTP = LocalServer("hl-xhttp", 8092, "xhttp")


class XrayConfig(RootModel[dict[str, Any]]):
    pass


def legacy_config(vpn: VpnServer, store: SecretStore) -> XrayConfig:
    old = vpn.legacy
    if old is None:
        raise ConfigError("vpn/xray.yaml has no legacy section")
    stream = _reality(
        old.site,
        old.server_names,
        store.get(old.private_key.ref),
        [store.get(short_id.ref) for short_id in old.short_ids],
    )
    return _config(vpn, replace(LEGACY, port=old.port), _reality_settings(vpn), stream)


def tcp_config(vpn: VpnServer, store: SecretStore) -> XrayConfig:
    """Starts without clients: hl-api adds them within seconds."""
    if vpn.tcp is None:
        raise ConfigError("vpn/xray.yaml has no tcp section")
    key = store.ensure_reality(REALITY_SECRET)
    stream = _reality(vpn.tcp.site, [vpn.link.server_name], key.private_key, [key.short_id])
    return _config(vpn, TCP, _reality_settings(vpn), stream)


def _reality_settings(vpn: VpnServer) -> dict[str, Any]:
    settings: dict[str, Any] = {"clients": [], "decryption": "none"}
    if vpn.xhttp is not None:
        settings["fallbacks"] = [{"dest": f"127.0.0.1:{XHTTP.port}"}]
    return settings


def _reality(site: str, names: list[str], key: str, short_ids: list[str]) -> dict[str, Any]:
    return {
        "network": "tcp",
        "security": "reality",
        "realitySettings": {
            # Everyone without a key goes there, whatever name they ask for.
            "dest": site,
            "serverNames": names,
            "privateKey": key,
            "shortIds": short_ids,
        },
    }


def xhttp_config(vpn: VpnServer, store: SecretStore) -> XrayConfig:
    if vpn.xhttp is None:
        raise ConfigError("vpn/xray.yaml has no xhttp section")
    path = store.get(vpn.xhttp.path.ref)
    clients: list[dict[str, str]] = []
    if vpn.xhttp.shared_uuid is not None:
        clients.append({"id": store.get(vpn.xhttp.shared_uuid.ref), "email": "shared"})
    settings: dict[str, Any] = {"clients": clients, "decryption": "none"}
    stream = {
        "network": "xhttp",
        "security": "none",
        "xhttpSettings": {"path": path, "mode": "auto"},
    }
    return _config(vpn, XHTTP, settings, stream)


def _config(
    vpn: VpnServer, server: LocalServer, settings: dict[str, Any], stream: dict[str, Any]
) -> XrayConfig:
    # Private addresses are always blocked: other services listen on the host's network.
    rules: list[dict[str, Any]] = [
        {"ip": ["geoip:private", *vpn.block_ip], "outboundTag": "blocked"},
        {"protocol": ["bittorrent"], "outboundTag": "blocked"},
    ]
    outbounds: list[dict[str, Any]] = [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "blocked", "protocol": "blackhole"},
    ]
    if vpn.ad_blocking is not None:
        # The only way to something on this machine: one address and port, always ending at
        # the DNS server. It has to come before the rule that blocks private addresses.
        dns = {"ip": [vpn.ad_blocking.address], "port": 53, "outboundTag": "dns"}
        rules.insert(0, dns)
        outbounds.append(_dns_outbound())
    if vpn.block_sites:
        rules.append({"domain": vpn.block_sites, "outboundTag": "blocked"})
    return XrayConfig(
        {
            "log": {"loglevel": "warning", "access": "none"},
            "api": {
                "tag": "api",
                "listen": f"@{server.name}",
                "services": ["HandlerService", "StatsService"],
            },
            "stats": {},
            "policy": {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}},
            "inbounds": [
                {
                    "tag": server.tag,
                    **({"listen": server.listen} if server.listen else {}),
                    "port": server.port,
                    "protocol": "vless",
                    "settings": settings,
                    "streamSettings": stream,
                    # The real site name is used, so apps that send IPv6 addresses work
                    # on a server without IPv6.
                    "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
                }
            ],
            "outbounds": outbounds,
            "routing": {"domainStrategy": "IPIfNonMatch", "rules": rules},
        }
    )


def _dns_outbound() -> dict[str, Any]:
    host, port = LOCAL_DNS
    return {
        "tag": "dns",
        "protocol": "freedom",
        "settings": {
            "redirect": f"{host}:{port}",
            # Xray refuses private addresses here by itself, so this one is allowed by name.
            "finalRules": [{"action": "allow", "ip": [host], "port": port}, {"action": "block"}],
        },
    }
