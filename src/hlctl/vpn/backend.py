"""What hlctl needs from a VPN server."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class BackendClient:
    uuid: str
    email: str
    enabled: bool
    up: int = 0
    down: int = 0
    telegram_id: int | None = None


class VpnBackend(Protocol):
    def list_clients(self) -> list[BackendClient]:
        """Every client with its total traffic counters."""
        ...

    def add_client(self, uuid: str, email: str) -> None: ...

    def set_enabled(self, uuid: str, enabled: bool) -> None: ...

    def replace_uuid(self, old: str, new: str) -> None:
        """Give a client a new UUID; the old one stops working at once."""
        ...
