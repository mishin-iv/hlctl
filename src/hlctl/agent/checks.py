"""Is the server healthy? Every check returns the problems it sees at this moment."""

import re
import shutil
import socket
import ssl
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from hlctl.agent.views import Problem
from hlctl.engine.docker import Container, Docker
from hlctl.errors import HlctlError
from hlctl.inventory.models import Health

DISK_TYPES = {"ext4", "vfat", "fuseblk", "ntfs3", "xfs", "btrfs", "exfat"}


@dataclass
class Check:
    look: Callable[[], list[Problem]]
    every: int = 1  # rounds; a round is about a minute
    # A problem counts after this many looks in a row.
    hold: int = 1
    seen: dict[str, int] = field(default_factory=dict[str, int])
    problems: list[Problem] = field(default_factory=list[Problem])


class Checks:
    """Remembers how long each problem has lasted."""

    def __init__(self, checks: list[Check]) -> None:
        self._checks, self._round = checks, 0

    def run(self) -> list[Problem]:
        for check in self._checks:
            if self._round % check.every == 0:
                found = check.look()
                check.seen = {p.key: check.seen.get(p.key, 0) + 1 for p in found}
                check.problems = [p for p in found if check.seen[p.key] >= check.hold]
        self._round += 1
        return [problem for check in self._checks for problem in check.problems]


def containers(docker: Docker) -> Callable[[], list[Problem]]:
    restarts: dict[str, list[tuple[datetime, int]]] = {}

    def look() -> list[Problem]:
        try:
            found = [c for c in docker.containers() if c.wanted]
        except HlctlError as exc:
            return [Problem(key="docker", text=f"Docker does not answer: {exc}"[:1000])]
        problems: list[Problem] = []
        for container in found:
            state = _state(container)
            if state is None and _loops(restarts.setdefault(container.id, []), container.restarts):
                state = "keeps restarting"
            if state:
                text = f"Container {container.name} {state}."
                problems.append(Problem(key=f"container:{container.name}"[:100], text=text))
        for gone in restarts.keys() - {c.id for c in found}:
            del restarts[gone]
        return problems

    return look


def _state(container: Container) -> str | None:
    if not container.running:
        return "is not running"
    return "is unhealthy" if container.health == "unhealthy" else None


def _loops(history: list[tuple[datetime, int]], count: int) -> bool:
    """More than 3 restarts in 10 minutes."""
    moment = datetime.now(UTC)
    history.append((moment, count))
    while moment - history[0][0] > timedelta(minutes=10):
        history.pop(0)
    return count - history[0][1] > 3


def http(urls: dict[str, str], transport: httpx.BaseTransport | None = None) -> list[Problem]:
    problems: list[Problem] = []
    for name, url in urls.items():
        try:
            with (
                httpx.Client(timeout=10, transport=transport) as client,
                client.stream("GET", url) as response,
            ):
                status = response.status_code
            reason = None if status == 200 else f"answers {status}"
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # The message may quote the address, and one address holds a secret.
            reason = f"does not answer ({type(exc).__name__})"
        if reason:
            problems.append(Problem(key=f"http:{name}"[:100], text=f"{name} {reason}."))
    return problems


def certificate(url: str, days: int) -> list[Problem]:
    """An invalid certificate already fails the HTTP check. This one warns before that."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return []
    try:
        with (
            socket.create_connection((parts.hostname, parts.port or 443), timeout=10) as raw,
            ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname) as tls,
        ):
            end = str((tls.getpeercert() or {})["notAfter"])
    except (OSError, KeyError):
        return []
    left = datetime.fromtimestamp(ssl.cert_time_to_seconds(end), UTC) - datetime.now(UTC)
    if left > timedelta(days=days):
        return []
    text = f"The certificate of {parts.hostname} ends in {left.days} days."
    return [Problem(key=f"certificate:{parts.hostname}"[:100], text=text)]


def host(limits: Health, root: Path = Path("/")) -> list[Problem]:
    problems: list[Problem] = []
    for line in (root / "proc/mounts").read_text().splitlines():
        _, mount, kind = line.split()[:3]
        if kind not in DISK_TYPES:
            continue
        try:
            usage = shutil.disk_usage(root / mount.lstrip("/"))
        except OSError:
            problems.append(Problem(key=f"disk:{mount}"[:100], text=f"Disk {mount} is not there."))
            continue
        # As df counts it: space kept for root is not free.
        percent = 100 * usage.used / ((usage.used + usage.free) or 1)
        if percent > limits.disk_percent:
            text = f"Disk {mount} is {percent:.0f}% full."
            problems.append(Problem(key=f"disk:{mount}"[:100], text=text))

    rows = re.findall(r"(\w+):\s+(\d+)", (root / "proc/meminfo").read_text())
    memory = {name: int(value) for name, value in rows}
    if memory.get("SwapTotal"):
        percent = 100 - 100 * memory["SwapFree"] / memory["SwapTotal"]
        if percent > limits.swap_percent:
            problems.append(Problem(key="swap", text=f"Swap is {percent:.0f}% full."))
    percent = 100 - 100 * memory["MemAvailable"] / memory["MemTotal"]
    if percent > limits.memory_percent:
        problems.append(Problem(key="memory", text=f"Memory is {percent:.0f}% full."))

    zone = root / "sys/class/thermal/thermal_zone0/temp"
    if zone.is_file() and (degrees := int(zone.read_text()) / 1000) > limits.temperature:
        problems.append(Problem(key="temperature", text=f"The processor is at {degrees:.0f} °C."))
    for sensor in (root / "sys/class/hwmon").glob("hwmon*/in0_lcrit_alarm"):
        if sensor.read_text().strip() == "1":
            problems.append(Problem(key="power", text="The power supply is too weak."))
    return problems


def units() -> list[Problem]:
    done = subprocess.run(
        ["systemctl", "--failed", "--no-legend", "--plain"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
    )
    names = [line.split()[0] for line in done.stdout.splitlines() if line.strip()]
    return [Problem(key=f"unit:{n}"[:100], text=f"The system service {n} failed.") for n in names]
