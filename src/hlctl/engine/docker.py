"""The few Docker commands the engine needs."""

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from hlctl.engine.render import CONFIG_LABEL, PROJECT_LABEL
from hlctl.errors import HlctlError

COMPOSE_LABEL = "com.docker.compose.project"


@dataclass(frozen=True)
class Container:
    name: str
    project: str | None  # the hl.project label
    config: str | None  # the hl.config label
    image: str
    running: bool
    health: str | None  # None without a health check
    started: datetime
    restarts: int = 0
    wanted: bool = True  # Docker is told to keep it running
    id: str = ""
    pid: int = 0


class Docker:
    def __init__(self) -> None:
        self._environment: dict[str, str] | None = None

    def _run(self, *args: str, timeout: int = 60) -> str:
        if self._environment is None:
            # A new Compose refuses an old server unless it is told the server's version.
            version = self._call(["version", "--format", "{{.Server.APIVersion}}"], None, 30)
            self._environment = {**os.environ, "DOCKER_API_VERSION": version.strip()}
        return self._call(list(args), self._environment, timeout)

    @staticmethod
    def _call(args: list[str], environment: dict[str, str] | None, timeout: int) -> str:
        what = f"docker {' '.join(args[:2])}"
        try:
            done = subprocess.run(  # noqa: S603
                ["docker", *args],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=timeout,
                env=environment,
            )
        except FileNotFoundError:
            raise HlctlError("docker is not installed") from None
        except subprocess.TimeoutExpired:
            raise HlctlError(f"{what}: no answer in {timeout} s") from None
        if done.returncode != 0:
            raise HlctlError(f"{what}: {done.stderr.strip()[-500:]}")
        return done.stdout

    def containers(self, compose_project: str | None = None) -> list[Container]:
        only = ["--filter", f"label={COMPOSE_LABEL}={compose_project}"] if compose_project else []
        ids = self._run("ps", "-aq", *only).split()
        if not ids:
            return []
        found: list[dict[str, Any]] = json.loads(self._run("inspect", "--type=container", *ids))
        return sorted((_container(item) for item in found), key=lambda c: c.name)

    def pull(self, image: str) -> None:
        """Download an image unless it is here already."""
        if not self._run("image", "ls", "-q", image).strip():
            self._run("pull", "-q", image, timeout=900)

    def up(self, compose_file: Path, recreate: bool) -> None:
        force = ["--force-recreate"] if recreate else []
        self._run(
            *["compose", "-f", str(compose_file), "up", "-d", "--remove-orphans", *force],
            timeout=300,
        )

    def stop(self, compose_file: Path) -> None:
        self._run("compose", "-f", str(compose_file), "stop", timeout=120)

    def down(self, project: str) -> None:
        """Remove a project's containers. Its volumes stay."""
        self._run("compose", "-p", project, "down", timeout=120)


def _container(item: dict[str, Any]) -> Container:
    state: dict[str, Any] = item["State"]
    labels: dict[str, str] = item["Config"].get("Labels") or {}
    health: dict[str, Any] = state.get("Health") or {}
    # Docker writes nanoseconds, which Python can't parse. Seconds are enough.
    started = datetime.fromisoformat(state["StartedAt"][:19] + "+00:00")
    return Container(
        id=item["Id"],
        name=item["Name"].removeprefix("/"),
        project=labels.get(PROJECT_LABEL),
        config=labels.get(CONFIG_LABEL),
        image=item["Config"]["Image"],
        running=state["Running"] and not state["Restarting"],
        health=health.get("Status"),
        started=started,
        restarts=item["RestartCount"],
        pid=state["Pid"],
        wanted=item["HostConfig"]["RestartPolicy"]["Name"] in ("always", "unless-stopped"),
    )
