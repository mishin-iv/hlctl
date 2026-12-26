"""Run hl-api: a public and a private listener plus the traffic poller."""

import logging
import os
from pathlib import Path
from threading import Event, Thread

import uvicorn

from hlctl.api.db import make_engine, migrate
from hlctl.api.private import create_private_app
from hlctl.api.public import create_public_app
from hlctl.api.settings import ApiSettings
from hlctl.api.watch import Watch
from hlctl.errors import HlctlError
from hlctl.telegram.outbox import Outbox
from hlctl.vpn.service import VpnService
from hlctl.vpn.threexui import Login, ThreexuiBackend
from hlctl.vpn.xhttp import API_TARGET, TAG
from hlctl.vpn.xray_api import XrayServer

LOOPBACK = "127.0.0.1"
log = logging.getLogger("hlctl.api")


def poll_forever(service: VpnService, seconds: int, stop: Event) -> None:
    failing = False
    while not stop.is_set():
        try:
            service.record_traffic()
            if failing:
                log.info("traffic poll works again")
            failing = False
        except HlctlError as exc:
            if not failing:
                log.warning("traffic poll failed: %s", exc)
            failing = True
        except Exception:
            log.exception("traffic poll crashed")
        stop.wait(seconds)


def tick_forever(outbox: Outbox, watch: Watch, service: VpnService, stop: Event) -> None:
    while not stop.is_set():
        try:
            outbox.tick()
        except Exception:
            log.exception("schedules crashed")
        try:
            watch.tick()
        except Exception:
            log.exception("the check of the agent crashed")
        try:
            # The second server starts empty, so it is filled again soon after a restart.
            service.sync_alternative()
        except Exception:
            log.exception("syncing the second VPN server crashed")
        stop.wait(20)


def serve(
    settings: ApiSettings, data_dir: Path, geo_dir: Path, public_port: int, private_port: int
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO, which would include client UUIDs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    os.umask(0o077)  # the database holds every key
    engine = make_engine(data_dir / "hl.db")
    migrate(engine)
    panel = settings.threexui
    backend = ThreexuiBackend(
        panel.url,
        panel.inbound_id,
        Login(panel.login.username, panel.login.password, panel.login.base_path),
        flow=settings.link.flow,
        tls_verify=panel.tls_verify,
    )
    sub = settings.subscription
    alternative = XrayServer(API_TARGET, TAG) if settings.xhttp else None
    base = f"{sub.base_url}/{sub.prefix}"
    service = VpnService(engine, backend, base, settings.admins, alternative)
    outbox = Outbox(engine, settings.admins, settings.schedules)
    watch = Watch(engine, settings.admins)
    stop = Event()
    service.sync_config_people([(p.telegram_id, p.name) for p in settings.people])

    # Subscription tokens are part of the URL, so the public listener has no access log.
    public = uvicorn.Server(
        uvicorn.Config(
            create_public_app(settings, engine, service, geo_dir),
            host=LOOPBACK,
            port=public_port,
            access_log=False,
            server_header=False,
            log_config=None,
        )
    )
    private = uvicorn.Server(
        uvicorn.Config(
            create_private_app(service, outbox, watch, settings.tokens, stop),
            host=LOOPBACK,
            port=private_port,
            access_log=False,
            log_config=None,
        )
    )

    def run_public() -> None:
        try:
            public.run()
        finally:
            # One listener without the other is useless: let the container restart.
            private.should_exit = True

    threads = [
        Thread(target=run_public, name="public"),
        Thread(target=poll_forever, args=(service, settings.poll_seconds, stop), name="poller"),
        Thread(target=tick_forever, args=(outbox, watch, service, stop), name="schedules"),
    ]
    for thread in threads:
        thread.start()
    try:
        private.run()
    finally:
        stop.set()
        public.should_exit = True
        for thread in threads:
            thread.join(timeout=15)
        backend.close()
        if alternative is not None:
            alternative.close()
        engine.dispose()
