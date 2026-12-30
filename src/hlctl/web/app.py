"""The web interface: read-only pages made from the answers of hl-api.

It runs apart from hl-api and holds a token that can only read names, traffic and states."""

from datetime import datetime
from importlib.resources import files
from typing import Annotated, Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import TypeAdapter
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from hlctl import __version__
from hlctl.api.views import Overview
from hlctl.cli.client import ApiClient
from hlctl.errors import HlctlError
from hlctl.format import ago, size
from hlctl.vpn.views import DayUsage, PersonView
from hlctl.web import pages
from hlctl.web.settings import WebSettings

LOOPBACK = "127.0.0.1"
HOSTS = [LOOPBACK, "localhost"]
HEADERS = {
    # No scripts at all. Styles in attributes set the length of bars.
    "content-security-policy": (
        "default-src 'none'; style-src 'self'; style-src-attr 'unsafe-inline'; font-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
}
_people = TypeAdapter(list[PersonView])
_days = TypeAdapter(list[DayUsage])


def _utc(value: datetime, pattern: str = "%d %b, %H:%M") -> str:
    return value.strftime(pattern)


def _ago(value: datetime) -> str:
    return ago(value, pages.now())


def create_app(settings: WebSettings, api: ApiClient | None = None) -> FastAPI:
    app = FastAPI(openapi_url=None)
    # A foreign page can't use a visitor's browser to read this one under another name.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=HOSTS)
    client = api or ApiClient(settings.api_url, settings.api_token.get_secret_value())
    templates = Jinja2Templates(directory=str(files("hlctl.web") / "templates"))
    templates.env.filters.update(size=size, utc=_utc)  # pyright: ignore[reportUnknownMemberType]
    static = str(files("hlctl.web") / "static")
    app.mount("/static", StaticFiles(directory=static), name="static")

    def page(request: Request, name: str, status: int = 200, **values: Any) -> Response:
        context: dict[str, Any] = {"version": __version__, "ago": _ago, "grafana": settings.grafana}
        context |= values
        return templates.TemplateResponse(request, name, context, status)

    @app.middleware("http")
    async def headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.update(HEADERS)
        if not request.url.path.startswith("/static/"):
            response.headers["cache-control"] = "no-store"
        return response

    @app.exception_handler(HlctlError)
    def failed(request: Request, _exc: Exception) -> Response:
        return page(request, "error.html", 503, title="hl-api does not answer")

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def read() -> Overview:
        return Overview.model_validate(client.call("GET", "/v1/overview"))

    @app.get("/")
    def overview(request: Request) -> Response:
        view = read()
        return page(
            request,
            "overview.html",
            here="overview",
            view=view,
            headline=pages.headline(view),
            chart=pages.chart(view.traffic),
            events=[(e, *pages.sentence(e)) for e in view.events],
            memory=pages.memory(view),
        )

    @app.get("/changes")
    def changes(request: Request) -> Response:
        view = read()
        waiting = view.server.approval
        if waiting and waiting.state == "gone":
            waiting = None
        applied = [e for e in view.events if e.action in ("applied", "not-applied")]
        return page(
            request,
            "changes.html",
            here="changes",
            server=view.server,
            waiting=waiting,
            plan=pages.plan(waiting.text) if waiting else [],
            events=[(e, *pages.sentence(e)) for e in applied],
        )

    @app.get("/people")
    def people(
        request: Request,
        q: Annotated[str, Query(max_length=100)] = "",
        show: Literal["all", "online", "waiting", "old", "off"] = "all",
        person: int | None = None,
    ) -> Response:
        everyone = _people.validate_python(client.call("GET", "/v1/vpn/people"))
        rows = pages.people(everyone, q, show)
        if person is not None and person not in {p.id for p in everyone}:
            raise HTTPException(404)
        days = (
            _days.validate_python(
                client.call("GET", f"/v1/vpn/people/{person}/traffic", params={"days": 14})
            )
            if person is not None
            else []
        )
        return page(
            request,
            "people.html",
            here="people",
            rows=rows,
            filters=pages.filters(everyone),
            headline=pages.people_headline(everyone),
            q=q,
            show=show,
            opened=person,
            chart=pages.chart(days),
        )

    return app


def run(settings: WebSettings, port: int) -> None:
    uvicorn.run(
        create_app(settings),
        host=LOOPBACK,
        port=port,
        access_log=False,
        server_header=False,
        log_level="info",
    )
