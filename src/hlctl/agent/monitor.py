"""Looks after the server between applies and reports to hl-api."""

import logging
from pathlib import Path
from subprocess import SubprocessError

import httpx

from hlctl.agent import checks, services
from hlctl.agent.checks import Check, Checks
from hlctl.agent.views import (
    ApplyResult,
    HostView,
    Problem,
    Report,
    ReportAnswer,
    ServiceView,
)
from hlctl.api.settings import PREFIX_SECRET, token_secret
from hlctl.cli.client import ApiClient
from hlctl.engine.docker import Docker
from hlctl.engine.engine import Engine
from hlctl.errors import ConflictError, HlctlError
from hlctl.ingress import address
from hlctl.inventory.loader import Inventory, load
from hlctl.inventory.models import Health
from hlctl.secrets.store import SecretStore

log = logging.getLogger("hlctl.agent")

API_URL = "http://127.0.0.1:8091"
# These carry every other alert to Telegram, so the agent writes about them by itself.
CARRIERS = {"docker", "container:hl-api", "container:hl-telegram"}
API_ROUNDS = 3


class Monitor:
    def __init__(self, config: Path, store: SecretStore, docker: Docker) -> None:
        self._config, self._store, self._docker = config, store, docker
        self._engine = Engine(store, docker)
        self._loaded: Path | None = None
        self._inventory: Inventory | None = None
        self._checks = Checks([])
        self._silent = 0  # rounds in which hl-api didn't answer
        self._told: dict[str, str] = {}
        self._beats = 0
        self._news: ApplyResult | None = None  # a new home address nobody was told about yet

    def look(self) -> list[Problem]:
        self._reload()
        self._heartbeat()
        problems = self._checks.run()
        if self._news and self.result(self._news):
            self._news = None
        return problems

    def services(self) -> list[ServiceView]:
        """For the web interface and the metrics. Without both nothing is collected."""
        if self._inventory is None or not self._inventory.observed:
            return []
        web = self._inventory.web
        try:
            return services.services(self._docker, web.services if web else {})
        except (HlctlError, OSError, KeyError, ValueError, SubprocessError) as exc:
            log.warning("can't list the services: %s", type(exc).__name__)
            return []

    def host(self) -> HostView | None:
        if self._inventory is None or not self._inventory.observed:
            return None
        try:
            host = services.host()
        except (OSError, KeyError, ValueError) as exc:
            log.warning("can't measure the server: %s", type(exc).__name__)
            return None
        # The name from the config repo, unless there are several servers to choose from.
        nodes = self._inventory.nodes
        return host.model_copy(update={"name": nodes[0].name}) if len(nodes) == 1 else host

    def report(self, report: Report) -> ReportAnswer:
        """Never fails: without hl-api the agent writes to the admins itself."""
        answer = ReportAnswer()
        urgent = {p.key: p.text for p in report.problems if p.key in CARRIERS}
        try:
            body = report.model_dump(mode="json")
            answer = ReportAnswer.model_validate(
                self._api().call("PUT", "/v1/agent/report", json=body)
            )
            self._silent = 0
        except HlctlError as exc:
            self._silent += 1
            log.warning("%s", exc)
            if self._silent >= API_ROUNDS and "container:hl-api" not in urgent:
                urgent["api"] = "hl-api does not answer."
        self._write(urgent)
        return answer

    def result(self, result: ApplyResult) -> bool:
        try:
            self._api().call("POST", "/v1/agent/results", json=result.model_dump())
        except HlctlError as exc:
            log.warning("%s", exc)
            return False
        return True

    def _api(self) -> ApiClient:
        return ApiClient(API_URL, self._store.get(token_secret("agent")))

    # Checks

    def _reload(self) -> None:
        """Follow the applied config."""
        now = self._config.resolve()
        if now == self._loaded:
            return
        self._loaded = now
        try:
            self._inventory = load(now)
        except HlctlError as exc:
            # Only before the first apply. The checks of the server itself need no config.
            log.info("no applied config yet: %s", str(exc).splitlines()[0])
            self._inventory = None
        self._checks = Checks(self._build(self._inventory))

    def _build(self, inventory: Inventory | None) -> list[Check]:
        limits = inventory.health if inventory else Health(apiVersion="hl/v1", kind="Health")
        built = [
            Check(checks.containers(self._docker), hold=2),
            Check(lambda: checks.host(limits), hold=5),
            Check(checks.units, hold=2),
            Check(self._drift, every=30),
        ]
        if inventory:
            site = f"https://{inventory.site.domain}/"
            urls = {inventory.site.domain: site, **limits.http}
            if self._store.exists(PREFIX_SECRET):
                # The same way in as a subscription, without counting as somebody's visit.
                prefix = self._store.get(PREFIX_SECRET)
                urls["The subscription service"] = f"{site}{prefix}/geo/geoip.dat"
            days = limits.certificate_days
            built += [
                Check(lambda: checks.http(urls), hold=3),
                Check(lambda: checks.certificate(site, days), every=360),
            ]
            if inventory.ingress and inventory.ingress.follow_address:
                built.append(Check(self._follow_address, every=5, hold=3))
        return built

    def _follow_address(self) -> list[Problem]:
        """Move the DNS records when the provider gave this home another address."""
        inventory = self._inventory
        if inventory is None or inventory.ingress is None:
            return []
        ingress = inventory.ingress
        try:
            now = address.home_address()
            token = self._store.get(ingress.cloudflare_token.ref)
            with address.Records(inventory.site.domain, token) as records:
                moves, problems = records.compare(ingress.follow_address, now)
                done, failed = records.apply(moves)
        except HlctlError as exc:
            text = f"The DNS records can't follow the home address: {exc}"
            return [Problem(key="address", text=text[:1000])]
        if done:
            lines = "\n".join(map(str, done))
            log.info("DNS records changed: %s", lines)
            text = f"The DNS records follow the home address {now}.\n{lines}"
            self._news = ApplyResult(topic="address", commit=now, ok=True, text=text[:2000])
        return [
            Problem(key=f"dns:{name}"[:100], text=text[:1000])
            for name, text in (problems | failed).items()
        ]

    def _drift(self) -> list[Problem]:
        try:
            drift = self._engine.drift()
        except ConflictError:
            return []  # nothing applied yet
        except HlctlError as exc:
            return [Problem(key="drift", text=f"The check for manual changes failed: {exc}"[:1000])]
        if drift.empty:
            return []
        names = [p.name for p in drift.projects] + [f.path for f in drift.files] + drift.downloads
        text = f"Changed outside hlctl: {', '.join(names)}. “hlctl drift” shows how."
        return [Problem(key="drift", text=text[:1000])]

    def _heartbeat(self) -> None:
        self._beats += 1
        if self._inventory is None or self._inventory.health.heartbeat is None:
            return
        if self._beats % 5 == 1:
            try:
                url = self._store.get(self._inventory.health.heartbeat.ref)
                httpx.get(url, timeout=10).raise_for_status()
            except (HlctlError, httpx.HTTPError, httpx.InvalidURL) as exc:
                # Not the message: it quotes the address, which is a secret.
                log.warning("heartbeat failed: %s", type(exc).__name__)

    # Straight to Telegram

    def _write(self, urgent: dict[str, str]) -> None:
        for key, text in urgent.items():
            if key not in self._told and self._send(f"⚠️ {text} (written by the agent)"):
                self._told[key] = text
        for key in self._told.keys() - urgent.keys():
            if self._send(f"✅ Over: {self._told[key]}"):
                del self._told[key]

    def _send(self, text: str) -> bool:
        inventory = self._inventory
        if inventory is None or inventory.bots is None or inventory.bots.admin is None:
            return False
        sent = False
        try:
            token = self._store.get(inventory.bots.admin.token.ref)
            for admin in inventory.admins:
                url = f"https://api.telegram.org/bot{token}/sendMessage"
                body = {"chat_id": admin, "text": text}
                sent = httpx.post(url, json=body, timeout=10).is_success or sent
        except (HlctlError, httpx.HTTPError) as exc:
            log.warning("Telegram can't be reached: %s", type(exc).__name__)
        return sent


def github_problem(rounds: int) -> list[Problem]:
    if rounds < 15:
        return []
    return [Problem(key="github", text="The agent can't follow GitHub, so merges are not applied.")]
