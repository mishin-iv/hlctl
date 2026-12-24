"""Small client for the private hl-api listener."""

from typing import Any

import httpx

from hlctl.errors import HlctlError


class ApiClient:
    def __init__(self, url: str, token: str) -> None:
        self._http = httpx.Client(
            base_url=url, headers={"authorization": f"Bearer {token}"}, timeout=30
        )

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HlctlError(f"hl-api is unreachable: {exc}") from exc
        if response.status_code == 204:
            return None
        try:
            body: Any = response.json()
        except ValueError:
            raise HlctlError(f"hl-api answered {response.status_code}") from None
        if response.is_error:
            detail: Any = body.get("detail", body) if isinstance(body, dict) else body  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            raise HlctlError(f"hl-api: {detail}")
        return body
