"""Installed hlctl versions, side by side. Each config is handled by the version it names."""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx

from hlctl.agent.github import download
from hlctl.errors import HlctlError

SOURCE = "https://github.com/mishin-iv/hlctl/archive/refs/tags"
KEEP = 3


@dataclass(frozen=True)
class Result:
    code: int
    output: str
    error: str


class Versions:
    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def link(self) -> Path:
        """The version that systemd starts."""
        return self.root / "current"

    def command(self, version: str) -> Path:
        return self.root / version / ".venv" / "bin" / "hlctl"

    def install(self, version: str) -> None:
        folder = self.root / version
        ready = folder / ".ready"
        if ready.exists():
            return
        with httpx.Client(timeout=60) as http:
            download(http, f"{SOURCE}/v{version}.tar.gz", folder)
        environment = {
            **os.environ,
            "UV_PYTHON_INSTALL_DIR": str(self.root / "python"),
            "UV_CACHE_DIR": str(self.root / "cache"),
        }
        # The lock file of the release decides the version of every dependency.
        done = subprocess.run(
            ["uv", "sync", "--locked", "--no-dev", "--no-editable", "--quiet"],  # noqa: S607
            cwd=folder,
            env=environment,
            capture_output=True,
            text=True,
            timeout=900,
        )
        if done.returncode != 0:
            raise HlctlError(f"hlctl {version} can't be installed: {done.stderr.strip()[-500:]}")
        ready.touch()

    def run(self, version: str, *args: str) -> Result:
        self.install(version)
        done = subprocess.run(  # noqa: S603
            [str(self.command(version)), *args],
            capture_output=True,
            text=True,
            timeout=3600,
            stdin=subprocess.DEVNULL,
        )
        return Result(done.returncode, done.stdout, done.stderr.strip())

    def switch(self, version: str) -> None:
        """Make a version the one that starts next, and remove old ones."""
        temporary = self.root / ".current.tmp"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(version)
        temporary.replace(self.link)
        installed = [p.parent for p in self.root.glob("*/.ready") if not p.parent.is_symlink()]
        others = [folder for folder in installed if folder.name != version]
        others.sort(key=lambda p: (p / ".ready").stat().st_mtime)
        for folder in others[: -(KEEP - 1)]:
            shutil.rmtree(folder)
