"""Private API for the bots and the CLI. Listens on loopback only."""

import hashlib
import hmac
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from hlctl import __version__
from hlctl.api.db import PersonStatus
from hlctl.api.settings import Scope, TokenSettings
from hlctl.errors import BackendError, ConflictError, HlctlError, NotFoundError
from hlctl.vpn.service import (
    AccessView,
    DayUsage,
    ImportView,
    MigrationView,
    PersonView,
    VpnService,
)

_STATUS: dict[type[Exception], int] = {NotFoundError: 404, ConflictError: 409, BackendError: 502}
_bearer = HTTPBearer()


class RequireScope:
    """Dependency that checks the bearer token and returns the caller's name."""

    def __init__(self, tokens: list[TokenSettings], scope: Scope) -> None:
        self._tokens = tokens
        self._scope: Scope = scope

    def __call__(
        self, credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)]
    ) -> str:
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        for token in self._tokens:
            if hmac.compare_digest(token.sha256, digest):
                if self._scope not in token.scopes:
                    raise HTTPException(403, "this token may not do that")
                return token.client
        raise HTTPException(401, "unknown token")


class SelfRequest(BaseModel):
    telegram_id: int = Field(gt=0)
    username: str | None = Field(default=None, max_length=64)
    name: str = ""


class SelfReset(BaseModel):
    telegram_id: int = Field(gt=0)


class NewPerson(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    telegram_id: int | None = Field(default=None, gt=0)
    username: str | None = Field(default=None, max_length=64)


def create_private_app(service: VpnService, tokens: list[TokenSettings]) -> FastAPI:
    app = FastAPI(title="hl-api", version=__version__)

    @app.exception_handler(HlctlError)
    def failed(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, _STATUS.get(type(exc), 500))

    admin_caller = RequireScope(tokens, "vpn:admin")
    own = [Depends(RequireScope(tokens, "vpn:self"))]
    admin = [Depends(admin_caller)]

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/vpn/self", dependencies=own)
    def request_access(body: SelfRequest) -> AccessView:
        return service.request_access(body.telegram_id, body.username, body.name)

    @app.get("/v1/vpn/self/status", dependencies=own)
    def own_status(telegram_id: int) -> PersonView:
        return service.own_access(telegram_id)

    @app.post("/v1/vpn/self/reset", dependencies=own)
    def own_reset(body: SelfReset) -> AccessView:
        return service.reset_own(body.telegram_id)

    @app.get("/v1/vpn/people", dependencies=admin)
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

    @app.get("/v1/vpn/people/{person_id}/traffic", dependencies=admin)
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

    @app.get("/v1/vpn/migration", dependencies=admin)
    def migration() -> MigrationView:
        return service.migration()

    @app.post("/v1/vpn/legacy-import")
    def import_legacy(actor: str = Depends(admin_caller)) -> ImportView:
        return service.import_legacy(actor)

    return app
