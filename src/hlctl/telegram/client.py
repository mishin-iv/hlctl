"""Async client of the private hl-api listener, as the bots use it."""

from typing import Any

import httpx
from pydantic import TypeAdapter

from hlctl.agent.views import AlertView, ApprovalView, ServerStatus
from hlctl.errors import BackendError, ConflictError, HlctlError, NotFoundError
from hlctl.telegram.views import Audience, BroadcastView, Delivery, Message, TelegramStatus
from hlctl.vpn.views import AccessView, MigrationView, PersonView

LONG_POLL = 25
_messages = TypeAdapter(list[Message])
_people = TypeAdapter(list[PersonView])


class HlApi:
    def __init__(
        self, url: str, token: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=url,
            headers={"authorization": f"Bearer {token}"},
            timeout=LONG_POLL + 15,
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> bytes:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise BackendError(f"hl-api is unreachable: {exc!r}") from exc
        if response.is_success:
            return response.content
        try:
            detail = str(response.json()["detail"])
        except (ValueError, KeyError, TypeError):
            detail = f"hl-api answered {response.status_code}"
        kinds: dict[int, type[HlctlError]] = {404: NotFoundError, 409: ConflictError}
        raise kinds.get(response.status_code, BackendError)(detail)

    # Public bot

    async def request_access(self, telegram_id: int, username: str | None, name: str) -> AccessView:
        body = {"telegram_id": telegram_id, "username": username, "name": name}
        return AccessView.model_validate_json(await self._call("POST", "/v1/vpn/self", json=body))

    async def own_access(self, telegram_id: int) -> AccessView:
        params = {"telegram_id": telegram_id}
        return AccessView.model_validate_json(
            await self._call("GET", "/v1/vpn/self", params=params)
        )

    async def own_status(self, telegram_id: int) -> PersonView:
        params = {"telegram_id": telegram_id}
        answer = await self._call("GET", "/v1/vpn/self/status", params=params)
        return PersonView.model_validate_json(answer)

    async def reset_own(self, telegram_id: int) -> AccessView:
        body = {"telegram_id": telegram_id}
        answer = await self._call("POST", "/v1/vpn/self/reset", json=body)
        return AccessView.model_validate_json(answer)

    # Admin bot

    async def people(self, query: str = "", status: str | None = None) -> list[PersonView]:
        params = {"q": query} | ({"status": status} if status else {})
        return _people.validate_json(await self._call("GET", "/v1/vpn/people", params=params))

    async def person(self, person_id: int) -> PersonView:
        return PersonView.model_validate_json(
            await self._call("GET", f"/v1/vpn/people/{person_id}")
        )

    async def activate(self, person_id: int) -> None:
        await self._call("POST", f"/v1/vpn/people/{person_id}/activate")

    async def disable(self, person_id: int) -> None:
        await self._call("POST", f"/v1/vpn/people/{person_id}/disable")

    async def set_ad_block(self, person_id: int, on: bool) -> None:
        await self._call("PUT", f"/v1/vpn/people/{person_id}/ad-block", json={"on": on})

    async def migration(self) -> MigrationView:
        return MigrationView.model_validate_json(await self._call("GET", "/v1/vpn/migration"))

    async def telegram_status(self) -> TelegramStatus:
        return TelegramStatus.model_validate_json(await self._call("GET", "/v1/telegram/status"))

    async def draft_broadcast(self, text: str) -> BroadcastView:
        answer = await self._call("POST", "/v1/vpn/broadcasts", json={"text": text})
        return BroadcastView.model_validate_json(answer)

    async def broadcast(self, broadcast_id: int) -> BroadcastView:
        answer = await self._call("GET", f"/v1/vpn/broadcasts/{broadcast_id}")
        return BroadcastView.model_validate_json(answer)

    async def send_broadcast(self, broadcast_id: int, audience: Audience) -> BroadcastView:
        path = f"/v1/vpn/broadcasts/{broadcast_id}/send"
        return BroadcastView.model_validate_json(
            await self._call("POST", path, json={"audience": audience})
        )

    async def server(self) -> ServerStatus:
        return ServerStatus.model_validate_json(await self._call("GET", "/v1/agent/status"))

    async def approval(self, approval_id: int) -> ApprovalView:
        answer = await self._call("GET", f"/v1/approvals/{approval_id}")
        return ApprovalView.model_validate_json(answer)

    async def approve(self, approval_id: int) -> ApprovalView:
        answer = await self._call("POST", f"/v1/approvals/{approval_id}/approve")
        return ApprovalView.model_validate_json(answer)

    async def mute(self, alert_id: int, hours: int | None) -> AlertView:
        body = {"hours": hours}
        answer = await self._call("POST", f"/v1/alerts/{alert_id}/mute", json=body)
        return AlertView.model_validate_json(answer)

    # Outbox, both bots

    async def pending(self, wait: int = LONG_POLL) -> list[Message]:
        params = {"wait": wait}
        return _messages.validate_json(
            await self._call("GET", "/v1/telegram/outbox", params=params)
        )

    async def report(self, message_id: int, delivery: Delivery) -> None:
        body = delivery.model_dump()
        await self._call("PATCH", f"/v1/telegram/outbox/{message_id}", json=body)
