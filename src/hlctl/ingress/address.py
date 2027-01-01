"""Keeps DNS records at Cloudflare on the home address, which the provider may change."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address
from typing import Any

import httpx

from hlctl.errors import BackendError

CLOUDFLARE = "https://api.cloudflare.com/client/v4"
# Two companies have to agree, so that a mistake of one can't move the site.
SERVICES = ("https://api.ipify.org", "https://checkip.amazonaws.com")
COMMENT = "hl: follows the home address"


@dataclass(frozen=True)
class Move:
    """What one record needs."""

    id: str
    name: str
    old: str
    changes: dict[str, Any]

    def __str__(self) -> str:
        parts = [f"{self.old} → {self.changes['content']}"] if "content" in self.changes else []
        parts += [f"lifetime {self.changes['ttl']} s"] if "ttl" in self.changes else []
        return f"{self.name}: {', '.join(parts)}"


def home_address(transport: httpx.BaseTransport | None = None) -> str:
    """The public IPv4 address, if both services say the same."""
    # Over IPv4, otherwise a service could answer with an IPv6 address.
    transport = transport or httpx.HTTPTransport(local_address="0.0.0.0")  # noqa: S104
    found: list[IPv4Address] = []
    with httpx.Client(timeout=10, transport=transport) as client:
        for url in SERVICES:
            host = httpx.URL(url).host
            try:
                answer = client.get(url).raise_for_status().text.strip()
                found.append(IPv4Address(answer))
            except httpx.HTTPError as exc:
                raise BackendError(f"{host} does not answer ({type(exc).__name__})") from exc
            except AddressValueError as exc:
                raise BackendError(f"{host} did not answer with an address") from exc
    if len(set(found)) > 1:
        raise BackendError(f"{' and '.join(SERVICES)} see different addresses")
    if not found[0].is_global:
        raise BackendError(f"{found[0]} is not a public address")
    return str(found[0])


class Records:
    """The A records of one zone. Never creates or deletes one."""

    def __init__(self, zone: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self._zone, self._path = zone, ""
        headers = {"Authorization": f"Bearer {token}"}
        self._http = httpx.Client(
            base_url=CLOUDFLARE, headers=headers, timeout=15, transport=transport
        )

    def __enter__(self) -> "Records":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def compare(self, names: Sequence[str], address: str) -> tuple[list[Move], dict[str, str]]:
        """What to change, and why a name can't follow."""
        rows = self._call("GET", self._records(), params={"type": "A", "per_page": 1000})
        moves: list[Move] = []
        problems: dict[str, str] = {}
        for name in names:
            found = [row for row in rows if row["name"] == name]
            if len(found) != 1:
                problems[name] = f"{name} has {len(found) or 'no'} A records instead of one."
                continue
            row = found[0]
            changes: dict[str, Any] = {}
            if row["content"] != address:
                changes["content"] = address
            # Cloudflare sets the lifetime of a proxied record itself.
            if not row["proxied"] and row["ttl"] != 60:
                changes["ttl"] = 60
            if changes:
                if not row.get("comment"):
                    changes["comment"] = COMMENT
                moves.append(Move(row["id"], name, row["content"], changes))
        return moves, problems

    def apply(self, moves: Iterable[Move]) -> tuple[list[Move], dict[str, str]]:
        """What was changed, and what went wrong with the others."""
        done: list[Move] = []
        problems: dict[str, str] = {}
        for move in moves:
            try:
                self._call("PATCH", f"{self._records()}/{move.id}", json=move.changes)
                done.append(move)
            except BackendError as exc:
                problems[move.name] = f"The DNS record of {move.name} can't be changed: {exc}"
        return done, problems

    def _records(self) -> str:
        if not self._path:
            zones = self._call("GET", "/zones", params={"name": self._zone})
            if len(zones) != 1:
                raise BackendError(f"the Cloudflare token has no access to {self._zone}")
            self._path = f"/zones/{zones[0]['id']}/dns_records"
        return self._path

    def _call(self, method: str, path: str, **options: Any) -> Any:
        try:
            response = self._http.request(method, path, **options)
            answer = response.json()
            if response.is_success and answer["success"]:
                return answer["result"]
            reason = "; ".join(str(error["message"]) for error in answer["errors"])
        except httpx.HTTPError as exc:
            raise BackendError(f"Cloudflare does not answer ({type(exc).__name__})") from exc
        except (ValueError, LookupError, TypeError) as exc:
            raise BackendError("Cloudflare gave an answer that hlctl can't read") from exc
        raise BackendError(f"Cloudflare says: {reason or response.status_code}"[:500])
