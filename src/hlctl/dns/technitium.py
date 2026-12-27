"""Reads the figures of the DNS server over its HTTP API."""

import logging
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("hlctl.dns")


class DnsStats(BaseModel):
    """The last hour. The server keeps nothing older, and no list of queries."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    queries: int = Field(alias="totalQueries")
    blocked: int = Field(alias="totalBlocked")
    cached: int = Field(alias="totalCached")
    failed: int = Field(alias="totalServerFailure")
    devices: int = Field(alias="totalClients")
    listed: int = Field(alias="blockListZones")


class DnsServerApi:
    def __init__(
        self, url: str, password: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(base_url=url, timeout=3, transport=transport)
        self._password = password
        self._token = ""

    def stats(self) -> DnsStats | None:
        """Nothing when the server doesn't answer: its container is watched elsewhere."""
        try:
            answer = self._stats()
            if answer.get("status") == "invalid-token":  # the server forgets it on a restart
                self._log_in()
                answer = self._stats()
            return DnsStats.model_validate(answer["response"]["stats"])
        except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError) as exc:
            log.warning("the DNS server gave no figures: %s", type(exc).__name__)
            return None

    def close(self) -> None:
        self._http.close()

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
