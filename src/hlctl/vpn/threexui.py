"""3x-ui v2.4.11 adapter. Uses four endpoints: login, list, addClient, updateClient."""

import json
from dataclasses import dataclass
from threading import Lock
from typing import Any, cast
from urllib.parse import quote

import httpx

from hlctl.errors import BackendError, NotFoundError
from hlctl.vpn.backend import BackendClient


@dataclass(frozen=True)
class Login:
    username: str
    password: str
    base_path: str = ""


def _telegram_id(value: object) -> int | None:
    """The panel writes a number, older tools wrote text; 0 and "" mean unknown."""
    text = str(value or "").strip()
    return int(text) or None if text.isascii() and text.isdigit() else None


class ThreexuiBackend:
    def __init__(
        self,
        url: str,
        inbound_id: int,
        login: Login,
        *,
        flow: str,
        tls_verify: bool = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._login = login
        self._inbound_id = inbound_id
        self._flow = flow
        self._lock = Lock()
        self._logged_in = False
        self._http = httpx.Client(
            base_url=url.rstrip("/") + "/" + login.base_path.strip("/"),
            verify=tls_verify,
            timeout=10,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any] | None:
        """One request. None means the panel didn't answer with its JSON envelope."""
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise BackendError(f"3x-ui is unreachable: {type(exc).__name__}") from exc
        if response.status_code != 200:
            return None
        try:
            body: Any = response.json()
        except ValueError:
            return None
        if isinstance(body, dict) and "success" in body:
            return cast(dict[str, Any], body)
        return None

    def _authenticate(self) -> None:
        self._http.cookies.clear()
        body = self._send(
            "POST",
            "login",
            data={"username": self._login.username, "password": self._login.password},
        )
        if not body or not body["success"]:
            raise BackendError("3x-ui refused the login")
        self._logged_in = True

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        """Call an endpoint. An expired session is answered without the JSON
        envelope (a redirect or 404), so it is safe to log in and send again."""
        with self._lock:
            body = None
            if self._logged_in:
                body = self._send(method, path, **kwargs)
            if body is None:
                self._authenticate()
                body = self._send(method, path, **kwargs)
        if body is None:
            raise BackendError("3x-ui gave an unexpected answer")
        if not body["success"]:
            raise BackendError(f"3x-ui: {body.get('msg') or 'request failed'}")
        return body.get("obj")

    def _inbound(self) -> dict[str, Any]:
        inbounds = cast(list[dict[str, Any]], self._call("GET", "panel/api/inbounds/list") or [])
        for inbound in inbounds:
            if inbound["id"] == self._inbound_id:
                return inbound
        raise BackendError(f"3x-ui has no inbound {self._inbound_id}")

    def _raw_clients(self, inbound: dict[str, Any]) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], json.loads(inbound["settings"])["clients"])

    def list_clients(self) -> list[BackendClient]:
        inbound = self._inbound()
        rows = cast(list[dict[str, Any]], inbound.get("clientStats") or [])
        stats = {row["email"]: row for row in rows}
        result: list[BackendClient] = []
        for raw in self._raw_clients(inbound):
            counters = stats.get(raw["email"], {})
            result.append(
                BackendClient(
                    uuid=raw["id"],
                    email=raw["email"],
                    enabled=bool(raw.get("enable", True)),
                    up=int(counters.get("up", 0)),
                    down=int(counters.get("down", 0)),
                    telegram_id=_telegram_id(raw.get("tgId")),
                )
            )
        return result

    def _body(self, client: dict[str, Any]) -> dict[str, Any]:
        return {"id": self._inbound_id, "settings": json.dumps({"clients": [client]})}

    def add_client(self, uuid: str, email: str) -> None:
        client = {
            "id": uuid,
            "flow": self._flow,
            "email": email,
            "limitIp": 0,
            "totalGB": 0,
            "expiryTime": 0,
            "enable": True,
            "tgId": 0,
            "subId": "",
            "reset": 0,
        }
        self._call("POST", "panel/api/inbounds/addClient", json=self._body(client))

    def _update(self, uuid: str, changes: dict[str, Any]) -> None:
        # The panel replaces the whole entry, so start from what it has now.
        for raw in self._raw_clients(self._inbound()):
            if raw["id"] == uuid:
                path = f"panel/api/inbounds/updateClient/{quote(uuid, safe='')}"
                self._call("POST", path, json=self._body({**raw, **changes}))
                return
        raise NotFoundError("the VPN server doesn't know this client")

    def set_enabled(self, uuid: str, enabled: bool) -> None:
        self._update(uuid, {"enable": enabled})

    def replace_uuid(self, old: str, new: str) -> None:
        self._update(old, {"id": new})
