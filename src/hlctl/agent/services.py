"""What runs on the server right now, for people to look at. Problems are found in `checks`."""

import re
import shutil
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from hlctl.agent.checks import DISK_TYPES
from hlctl.agent.views import DiskView, HostView, ServiceView
from hlctl.engine.docker import Container, Docker

ROOT = Path("/")
UNIT = ".service"


def services(docker: Docker, names: Mapping[str, str], root: Path = ROOT) -> list[ServiceView]:
    """Containers and the named systemd services: the named ones first, in that order."""
    found = {c.name: _container(c, root) for c in docker.containers() if c.wanted}
    units = [name for name in names if name.endswith(UNIT)]
    if units:
        found |= {unit.id: unit for unit in _units(units, root)}
    ordered = [n for n in names if n in found] + [n for n in found if n not in names]
    return [found[n].model_copy(update={"name": names.get(n, n)}) for n in ordered]


def _container(container: Container, root: Path) -> ServiceView:
    state = "Up" if container.running else "Down"
    if container.running and container.health in ("unhealthy", "starting"):
        state = container.health.capitalize()
    group = _group_of(container.pid, root) if container.running else None
    return ServiceView(
        id=container.name,
        name=container.name,
        up=state in ("Up", "Starting"),
        state=state,
        since=container.started if container.running else None,
        memory=memory(group, root) if group else None,
        cpu=cpu(group, root) if group else None,
        restarts=container.restarts,
    )


def _units(names: list[str], root: Path) -> list[ServiceView]:
    wanted = "Id,ActiveState,ActiveEnterTimestamp,ControlGroup"
    done = subprocess.run(  # noqa: S603
        ["systemctl", "show", "--timestamp=unix", f"--property={wanted}", "--", *names],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
    )
    return [_unit(block, root) for block in done.stdout.strip().split("\n\n") if block]


def _unit(block: str, root: Path) -> ServiceView:
    values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
    up = values["ActiveState"] == "active"
    entered = values["ActiveEnterTimestamp"].removeprefix("@")
    group = values["ControlGroup"]
    return ServiceView(
        id=values["Id"],
        name=values["Id"],
        up=up,
        state="Up" if up else values["ActiveState"].capitalize(),
        since=datetime.fromtimestamp(int(entered), UTC) if up and entered.isdigit() else None,
        memory=memory(group, root) if up and group else None,
        cpu=cpu(group, root) if up and group else None,
    )


def _group_of(pid: int, root: Path) -> str | None:
    try:
        text = (root / f"proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    return text.strip().rpartition("::")[2] or None


def memory(group: str, root: Path = ROOT) -> int | None:
    """Bytes used by the processes of a control group. Shared memory is split between its
    users. A Raspberry Pi doesn't count memory per group by itself."""
    try:
        pids = (root / "sys/fs/cgroup" / group.lstrip("/") / "cgroup.procs").read_text().split()
    except OSError:
        return None
    total = 0
    for pid in pids:
        try:
            rollup = (root / f"proc/{pid}/smaps_rollup").read_text()
        except OSError:
            continue  # the process has just ended
        if match := re.search(r"^Pss:\s+(\d+)", rollup, re.MULTILINE):
            total += int(match[1]) * 1024
    return total


def cpu(group: str, root: Path = ROOT) -> float | None:
    """Seconds of processor time that a control group has used."""
    try:
        text = (root / "sys/fs/cgroup" / group.lstrip("/") / "cpu.stat").read_text()
    except OSError:
        return None
    match = re.search(r"^usage_usec (\d+)", text, re.MULTILINE)
    return int(match[1]) / 1_000_000 if match else None


def host(root: Path = ROOT) -> HostView:
    rows = dict(re.findall(r"(\w+):\s+(\d+)", (root / "proc/meminfo").read_text()))
    zone = root / "sys/class/thermal/thermal_zone0/temp"
    booted = re.search(r"^btime (\d+)", (root / "proc/stat").read_text(), re.MULTILINE)
    disks: dict[str, DiskView] = {}
    for line in (root / "proc/mounts").read_text().splitlines():
        device, mount, kind = line.split()[:3]
        if kind in DISK_TYPES and device not in disks:
            try:
                usage = shutil.disk_usage(root / mount.lstrip("/"))
            except OSError:
                continue
            disks[device] = DiskView(mount=mount, used=usage.used, total=usage.used + usage.free)
    return HostView(
        name=(root / "proc/sys/kernel/hostname").read_text().strip(),
        memory_total=int(rows["MemTotal"]) * 1024,
        memory_free=int(rows["MemAvailable"]) * 1024,
        temperature=int(zone.read_text()) / 1000 if zone.is_file() else None,
        booted=datetime.fromtimestamp(int(booted[1]), UTC) if booted else None,
        disks=list(disks.values()),
    )
