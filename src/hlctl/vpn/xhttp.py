"""The config of the separate Xray container that serves XHTTP.

It gets its traffic from the fallback of the main Reality listener, which has already
removed the encryption, so it listens in plain text and must stay on loopback."""

from typing import Any

from pydantic import RootModel

from hlctl.errors import ConfigError
from hlctl.inventory.models import VpnServer
from hlctl.secrets.store import SecretStore

PORT = 8092


class XrayConfig(RootModel[dict[str, Any]]):
    pass


def xray_config(vpn: VpnServer, store: SecretStore) -> XrayConfig:
    if vpn.xhttp is None:
        raise ConfigError("vpn/xray.yaml has no xhttp section")
    path, uuid = store.get(vpn.xhttp.path.ref), store.get(vpn.xhttp.uuid.ref)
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
            "inbounds": [
                {
                    "listen": "0.0.0.0",  # noqa: S104 (inside the container)
                    "port": PORT,
                    "protocol": "vless",
                    "settings": {"clients": [{"id": uuid}], "decryption": "none"},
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
