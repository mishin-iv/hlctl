"""The config of the separate Xray container that serves XHTTP.

It gets its traffic from the fallback of the main Reality listener, which has already
removed the encryption, so it listens in plain text and must stay on loopback."""

from typing import Any

from pydantic import RootModel

from hlctl.errors import ConfigError
from hlctl.inventory.models import VpnServer
from hlctl.secrets.store import SecretStore

PORT = 8092
TAG = "xhttp"
# An abstract socket: no port that VPN users could reach, no file left after a crash.
SOCKET = "hl-xhttp"
API_TARGET = f"unix-abstract:{SOCKET}"


class XrayConfig(RootModel[dict[str, Any]]):
    pass


def xray_config(vpn: VpnServer, store: SecretStore) -> XrayConfig:
    if vpn.xhttp is None:
        raise ConfigError("vpn/xray.yaml has no xhttp section")
    path = store.get(vpn.xhttp.path.ref)
    clients: list[dict[str, str]] = []
    if vpn.xhttp.shared_uuid is not None:
        clients.append({"id": store.get(vpn.xhttp.shared_uuid.ref), "email": "shared"})
    # Private addresses are always blocked: other services listen on the host's network.
    rules: list[dict[str, Any]] = [
        {"ip": ["geoip:private", *vpn.xhttp.block_ip], "outboundTag": "blocked"},
        {"protocol": ["bittorrent"], "outboundTag": "blocked"},
    ]
    if vpn.xhttp.block_sites:
        rules.append({"domain": vpn.xhttp.block_sites, "outboundTag": "blocked"})
    return XrayConfig(
        {
            "log": {"loglevel": "warning", "access": "none"},
            "api": {
                "tag": "api",
                "listen": f"@{SOCKET}",
                "services": ["HandlerService", "StatsService"],
            },
            "stats": {},
            "policy": {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}},
            "inbounds": [
                {
                    "tag": TAG,
                    "listen": "127.0.0.1",
                    "port": PORT,
                    "protocol": "vless",
                    "settings": {"clients": clients, "decryption": "none"},
                    "streamSettings": {
                        "network": "xhttp",
                        "security": "none",
                        "xhttpSettings": {"path": path, "mode": "auto"},
                    },
                    # The real site name is used, so apps that send IPv6 addresses work
                    # on a server without IPv6.
                    "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
                }
            ],
            "outbounds": [
                {"tag": "direct", "protocol": "freedom"},
                {"tag": "blocked", "protocol": "blackhole"},
            ],
            "routing": {"domainStrategy": "IPIfNonMatch", "rules": rules},
        }
    )
