"""The only internet-facing code: subscriptions and geo files."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from hlctl.api.db import Meta, now
from hlctl.api.settings import ApiSettings
from hlctl.vpn.service import VpnService
from hlctl.vpn.subscription import (
    extra_link,
    happ_profile,
    happ_routing_link,
    render,
    vless_link,
)


def _not_found() -> Response:
    # Same answer for every miss, so the prefix and tokens can't be told apart.
    return Response(status_code=404)


class RoutingLinks:
    """The Happ profiles as links. Happ reloads a profile when LastUpdated grows, so it moves
    only when a profile changes or the person switches to the other one."""

    def __init__(self, engine: Engine, settings: ApiSettings) -> None:
        sub = settings.subscription
        self._geo_base = f"{sub.base_url}/{sub.prefix}/geo"
        self._normal, self._ad_blocking = sub.routing, sub.ad_blocking_routing
        profiles = [
            happ_profile(r, self._geo_base, 0) for r in (self._normal, self._ad_blocking) if r
        ]
        text = json.dumps(profiles if len(profiles) > 1 else profiles[0], sort_keys=True)
        if sub.ad_blocking_default:
            text += " default"  # people without a choice of their own switch profiles
        digest = hashlib.sha256(text.encode()).hexdigest()
        with Session(engine) as db, db.begin():
            saved = db.get(Meta, "routing-profile")
            old_digest, _, stamp = saved.value.partition(" ") if saved else ("", "", "")
            if old_digest != digest:
                stamp = str(int(now().timestamp()))
                db.merge(Meta(key="routing-profile", value=f"{digest} {stamp}"))
        self._stamp = int(stamp)

    def link(self, ad_block: bool = False, changed_at: datetime | None = None) -> str:
        routing = self._ad_blocking if ad_block and self._ad_blocking else self._normal
        stamp = max(self._stamp, int(changed_at.timestamp()) if changed_at else 0)
        return happ_routing_link(happ_profile(routing, self._geo_base, stamp))


def create_public_app(
    settings: ApiSettings, engine: Engine, service: VpnService, geo_dir: Path
) -> FastAPI:
    app = FastAPI(openapi_url=None)
    sub = settings.subscription
    routing = RoutingLinks(engine, settings)

    @app.exception_handler(404)
    @app.exception_handler(405)
    @app.exception_handler(RequestValidationError)
    def missing(_request: Request, _exc: Exception) -> Response:
        return _not_found()

    @app.get(f"/{sub.prefix}/geo/{{name}}")
    def geo(name: Literal["geoip.dat", "geosite.dat"]) -> Response:
        path = geo_dir / name
        if not path.is_file():
            return _not_found()
        return FileResponse(path, media_type="application/octet-stream")

    @app.get(f"/{sub.prefix}/{{token}}")
    def subscription(token: str, request: Request) -> Response:
        hwid = request.headers.get("x-hwid")
        # The stored value only has to tell devices apart, so it is a salted hash.
        hwid_hash = hashlib.sha256(f"{sub.prefix}:{hwid}".encode()).hexdigest() if hwid else None
        app_name = request.headers.get("user-agent", "")
        feed = service.fetch(token, app_name, hwid_hash)
        if feed is None:
            return _not_found()
        links: list[str] = []
        if feed.uuid:
            links.append(vless_link(settings.link, feed.uuid, sub.title))
            links += [extra_link(settings.link, e, feed.uuid) for e in settings.extra_links]
        rendered = render(
            links=links,
            title=sub.title,
            update_interval_hours=sub.update_interval_hours,
            support_url=sub.support_url,
            announce=sub.announce if feed.uuid else sub.disabled_announce,
            up=feed.month.up,
            down=feed.month.down,
            routing_link=routing.link(feed.ad_block, feed.ad_block_changed_at),
        )
        return Response(content=rendered.body, headers=rendered.headers)

    return app
