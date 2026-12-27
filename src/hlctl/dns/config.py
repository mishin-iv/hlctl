"""The settings of the DNS server.

Technitium reads them from its environment, but only while it has no config file. Its config
folder is kept in memory, so every start is a first start and always follows the config repo.
What somebody changes on its page is gone after a restart."""

from typing import Any

from hlctl.inventory.models import Dns, GenerateSpec, Node, Site
from hlctl.secrets.store import SecretStore

NAME = "hl-dns"
PASSWORD_SECRET = "kv/platform/dns/admin-password"  # noqa: S105 (a path, not a secret)
# Where programs on the server itself ask.
LOCAL = ("127.0.0.1", 53)
API_URL = "http://127.0.0.1:5380"
RUN = "/run/hl"
LISTS = "/var/lib/hl/dns/blocklists"


def password(store: SecretStore) -> str:
    return store.ensure(PASSWORD_SECRET, GenerateSpec(kind="token", length=32))


def files(dns: Dns, store: SecretStore) -> dict[str, str]:
    """By path below the folder that the container sees as /run/hl."""
    return {
        "admin-password": password(store),
        "allow.txt": _lines(dns.allow),
        "block.txt": _lines(dns.block),
    }


def service(dns: Dns, node: Node, site: Site) -> dict[str, Any]:
    """What the compose file gets besides the fixed parts."""
    lists = [*dns.block_lists, f"file://{RUN}/block.txt", f"!file://{RUN}/allow.txt"]
    return {
        # Never on every address: Docker opens published ports past the firewall.
        "ports": [
            f"{address}:53:53/{protocol}"
            for address in (node.lan.ipv4, "127.0.0.1")
            for protocol in ("udp", "tcp")
        ],
        "environment": {
            "DNS_SERVER_DOMAIN": f"dns.{site.domain}",
            "DNS_SERVER_BLOCK_LIST_URLS": ",".join(lists),
            "DNS_SERVER_FORWARDERS": ",".join(f"{f.url} ({f.ip})" for f in dns.forwarders),
        },
    }


def _lines(domains: list[str]) -> str:
    return "# Written by hlctl from dns.yaml.\n" + "".join(f"{domain}\n" for domain in domains)
