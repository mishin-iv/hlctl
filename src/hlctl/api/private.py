"""Private API for the bots and the CLI. Listens on loopback only."""

import hashlib
import hmac
import time
from threading import Event
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from hlctl import __version__
from hlctl.agent.views import (
    AlertView,
    ApplyResult,
    ApprovalView,
    Mute,
    Report,
    ReportAnswer,
    ServerStatus,
)
from hlctl.api import metrics
from hlctl.api import overview as overviews
from hlctl.api.db import PersonStatus
from hlctl.api.settings import Scope, TokenSettings
from hlctl.api.views import Overview
from hlctl.api.watch import Watch
from hlctl.dns.technitium import DnsServerApi
from hlctl.errors import BackendError, ConflictError, HlctlError, NotFoundError
from hlctl.telegram.outbox import Outbox
from hlctl.telegram.views import (
    BotName,
    BroadcastView,
    Delivery,
    Message,
    NewBroadcast,
    SendBroadcast,
    TelegramStatus,
)
from hlctl.vpn.service import VpnService
from hlctl.vpn.views import AccessView, DayUsage, ImportView, MigrationView, PersonView

_STATUS: dict[type[Exception], int] = {NotFoundError: 404, ConflictError: 409, BackendError: 502}
_BOTS: dict[str, BotName] = {"public-bot": "public", "admin-bot": "admin"}
_bearer = HTTPBearer()


class RequireScope:
    """Dependency that checks the bearer token and returns the caller's name.
    One of the scopes is enough."""

    def __init__(self, tokens: list[TokenSettings], *scopes: Scope) -> None:
        self._tokens = tokens
        self._scopes = set(scopes)

    def __call__(
        self, credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)]
    ) -> str:
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        for token in self._tokens:
            if hmac.compare_digest(token.sha256, digest):
                if self._scopes.isdisjoint(token.scopes):
                    raise HTTPException(403, "this token may not do that")
                return token.client
        raise HTTPException(401, "unknown token")


class SelfRequest(BaseModel):
    telegram_id: int = Field(gt=0)
    username: str | None = Field(default=None, max_length=64)
    name: str = ""


class SelfReset(BaseModel):
    telegram_id: int = Field(gt=0)


class AdBlock(BaseModel):
    on: bool


class NewPerson(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    telegram_id: int | None = Field(default=None, gt=0)
    username: str | None = Field(default=None, max_length=64)


def create_private_app(
    service: VpnService,
    outbox: Outbox,
    watch: Watch,
    tokens: list[TokenSettings],
    stop: Event,
    dns: DnsServerApi | None = None,
) -> FastAPI:
    app = FastAPI(title="hl-api", version=__version__)

    @app.exception_handler(HlctlError)
    def failed(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, _STATUS.get(type(exc), 500))

    admin_caller = RequireScope(tokens, "vpn:admin")
    own = [Depends(RequireScope(tokens, "vpn:self"))]
    admin = [Depends(admin_caller)]
    reader = [Depends(RequireScope(tokens, "vpn:admin", "read"))]

    sender = RequireScope(tokens, "telegram:send")

    def calling_bot(client: Annotated[str, Depends(sender)]) -> BotName:
        """A bot sees and confirms only its own messages."""
        if client not in _BOTS:
            raise HTTPException(403, "this token does not belong to a bot")
        return _BOTS[client]

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/vpn/self", dependencies=own)
    def request_access(body: SelfRequest) -> AccessView:
        return service.request_access(body.telegram_id, body.username, body.name)

    @app.get("/v1/vpn/self", dependencies=own)
    def own_access(telegram_id: int) -> AccessView:
        return service.own_access(telegram_id)

    @app.get("/v1/vpn/self/status", dependencies=own)
    def own_status(telegram_id: int) -> PersonView:
        return service.own_status(telegram_id)

    @app.post("/v1/vpn/self/reset", dependencies=own)
    def own_reset(body: SelfReset) -> AccessView:
        return service.reset_own(body.telegram_id)

    @app.get("/v1/vpn/people", dependencies=reader)
    def people(q: str = "", status: PersonStatus | None = None) -> list[PersonView]:
        return service.people(q, status)

    @app.post("/v1/vpn/people", status_code=201)
    def add(body: NewPerson, actor: str = Depends(admin_caller)) -> PersonView:
        return service.add_person(body.name, body.telegram_id, body.username, actor)

    @app.get("/v1/vpn/people/{person_id}", dependencies=admin)
    def person(person_id: int) -> PersonView:
        return service.person(person_id)

    @app.get("/v1/vpn/people/{person_id}/access", dependencies=admin)
    def access(person_id: int) -> AccessView:
        return service.access(person_id)

    @app.get("/v1/vpn/people/{person_id}/traffic", dependencies=reader)
    def traffic(person_id: int, days: Annotated[int, Query(ge=1, le=366)] = 30) -> list[DayUsage]:
        return service.daily(person_id, days)

    @app.post("/v1/vpn/people/{person_id}/activate")
    def activate(person_id: int, actor: str = Depends(admin_caller)) -> AccessView:
        return service.activate(person_id, actor)

    @app.post("/v1/vpn/people/{person_id}/disable", status_code=204)
    def disable(person_id: int, actor: str = Depends(admin_caller)) -> None:
        service.disable(person_id, actor)

    @app.post("/v1/vpn/people/{person_id}/reset")
    def reset(person_id: int, actor: str = Depends(admin_caller)) -> AccessView:
        return service.reset(person_id, actor)

    @app.put("/v1/vpn/people/{person_id}/ad-block")
    def ad_block(person_id: int, body: AdBlock, actor: str = Depends(admin_caller)) -> PersonView:
        return service.set_ad_block(person_id, body.on, actor)

    @app.get("/v1/vpn/migration", dependencies=admin)
    def migration() -> MigrationView:
        return service.migration()

    @app.post("/v1/vpn/legacy-import")
    def import_legacy(actor: str = Depends(admin_caller)) -> ImportView:
        return service.import_legacy(actor)

    @app.get("/v1/telegram/outbox")
    def pending_messages(
        bot: Annotated[BotName, Depends(calling_bot)],
        wait: Annotated[int, Query(ge=0, le=25)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> list[Message]:
        """Long poll: answers as soon as there is something to send."""
        deadline = time.monotonic() + wait
        while True:
            messages = outbox.pending(bot, limit)
            if messages or time.monotonic() >= deadline or stop.wait(1):
                return messages

    @app.patch("/v1/telegram/outbox/{message_id}", status_code=204)
    def report(
        message_id: int, body: Delivery, bot: Annotated[BotName, Depends(calling_bot)]
    ) -> None:
        outbox.report(bot, message_id, body)

    @app.get("/v1/telegram/status", dependencies=admin)
    def telegram_status() -> TelegramStatus:
        return outbox.status()

    @app.post("/v1/vpn/broadcasts", status_code=201)
    def draft_broadcast(body: NewBroadcast, actor: str = Depends(admin_caller)) -> BroadcastView:
        return outbox.draft(body.text, actor)

    @app.get("/v1/vpn/broadcasts/{broadcast_id}", dependencies=admin)
    def broadcast(broadcast_id: int) -> BroadcastView:
        return outbox.broadcast(broadcast_id)

    @app.post("/v1/vpn/broadcasts/{broadcast_id}/send", dependencies=admin)
    def send_broadcast(broadcast_id: int, body: SendBroadcast) -> BroadcastView:
        return outbox.send(broadcast_id, body.audience)

    @app.get("/metrics", dependencies=[Depends(RequireScope(tokens, "metrics"))])
    def metric() -> Response:
        text = metrics.build(service, outbox, watch, dns)
        return Response(text, media_type=metrics.CONTENT_TYPE)

    @app.get("/metrics/live", dependencies=[Depends(RequireScope(tokens, "metrics"))])
    def live_metric() -> Response:
        return Response(metrics.live(service), media_type=metrics.CONTENT_TYPE)

    @app.get("/v1/overview", dependencies=reader)
    def overview() -> Overview:
        return overviews.build(service, outbox, watch, dns)

    agent = [Depends(RequireScope(tokens, "agent"))]
    agent_admin_caller = RequireScope(tokens, "agent:admin")
    agent_admin = [Depends(agent_admin_caller)]

    @app.put("/v1/agent/report", dependencies=agent)
    def agent_report(body: Report) -> ReportAnswer:
        return watch.report(body)

    @app.post("/v1/agent/results", dependencies=agent, status_code=204)
    def agent_result(body: ApplyResult) -> None:
        watch.result(body)

    @app.get("/v1/agent/status", dependencies=agent_admin)
    def agent_status() -> ServerStatus:
        return watch.status()

    @app.get("/v1/approvals/{approval_id}", dependencies=agent_admin)
    def approval(approval_id: int) -> ApprovalView:
        return watch.approval(approval_id)

    @app.post("/v1/approvals/{approval_id}/approve")
    def approve(approval_id: int, actor: str = Depends(agent_admin_caller)) -> ApprovalView:
        return watch.approve(approval_id, actor)

    @app.post("/v1/alerts/{alert_id}/mute", dependencies=agent_admin)
    def mute(alert_id: int, body: Mute) -> AlertView:
        return watch.mute(alert_id, body.hours)

    return app
