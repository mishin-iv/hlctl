"""Reads the figures of the DNS server over its HTTP API."""

import logging
from ipaddress import ip_address, ip_network
from threading import Lock
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("hlctl.dns")
# Docker's own networks. The VPN servers ask on 127.0.0.1, and Docker passes that on from here.
_DOCKER = ip_network("172.16.0.0/12")
VPN = "VPN users"
# The names of the server's chart, and ours.
_KINDS = {"Total": "all", "Blocked": "blocked", "Cached": "cached", "Server Failure": "failed"}


class DnsStats(BaseModel):
    """The last hour. The server keeps nothing older, and no list of queries."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    queries: int = Field(alias="totalQueries")
    blocked: int = Field(alias="totalBlocked")
    cached: int = Field(alias="totalCached")
    failed: int = Field(alias="totalServerFailure")
    devices: int = Field(alias="totalClients")
    listed: int = Field(alias="blockListZones")
    by_device: dict[str, int] = {}


class DnsServerApi:
    def __init__(
        self, url: str, password: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(base_url=url, timeout=3, transport=transport)
        self._password = password
        self._token = ""
        self._lock = Lock()
        self._counted_to = ""
        # Questions since this process started. The server has only the last hour.
        self.counted: dict[str, int] = dict.fromkeys(_KINDS.values(), 0)

    def stats(self) -> DnsStats | None:
        """Nothing when the server doesn't answer: its container is watched elsewhere."""
        try:
            answer = self._stats()
            if answer.get("status") == "invalid-token":  # the server forgets it on a restart
                self._log_in()
                answer = self._stats()
            response = answer["response"]
            self._count(response["mainChartData"])
            devices = _devices(response["topClients"])
            return DnsStats.model_validate(response["stats"] | {"by_device": devices})
        except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError) as exc:
            log.warning("the DNS server gave no figures: %s", type(exc).__name__)
            return None

    def close(self) -> None:
        self._http.close()

    def _count(self, chart: dict[str, Any]) -> None:
        """Add the minutes that are new. The last two may still grow."""
        labels: list[str] = chart["labels"][:-2]
        with self._lock:
            if self._counted_to:
                for series in chart["datasets"]:
                    if kind := _KINDS.get(series["label"]):
                        self.counted[kind] += sum(
                            value
                            for label, value in zip(labels, series["data"], strict=False)
                            if label > self._counted_to
                        )
            self._counted_to = max([self._counted_to, *labels])

    def _stats(self) -> dict[str, Any]:
        return self._call(
            "/api/dashboard/stats/get",
            {"type": "LastHour", "utc": "true"},
            {"authorization": f"Bearer {self._token or 'none'}"},
        )

    def _log_in(self) -> None:
        body = {"user": "admin", "pass": self._password}
        self._token = self._call("/api/user/login", body, {})["token"]

    def _call(self, path: str, body: dict[str, str], headers: dict[str, str]) -> dict[str, Any]:
        # The password goes in the body, so it can't end up in a log of addresses.
        response = self._http.post(path, data=body, headers=headers)
        response.raise_for_status()
        return response.json()


def _devices(clients: list[dict[str, Any]]) -> dict[str, int]:
    found: dict[str, int] = {}
    for client in clients:
        address = ip_address(client["name"])
        if address.is_loopback:
            continue  # the health check of the container
        name = VPN if address in _DOCKER else client.get("domain") or str(address)
        found[name] = found.get(name, 0) + client["hits"]
    return found
