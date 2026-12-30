"""Files on the server."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Content:
    data: bytes
    mode: int
    owner: int


class Host:
    """`root` is another folder in tests. Owners are only managed by root."""

    def __init__(self, root: Path = Path("/")) -> None:
        self.root = root
        self._owners = os.geteuid() == 0

    def path(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def read(self, path: str) -> Content | None:
        real = self.path(path)
        try:
            data, status = real.read_bytes(), real.stat()
        except FileNotFoundError:
            return None
        return Content(data, status.st_mode & 0o777, status.st_uid)

    def same(self, live: Content | None, wanted: Content) -> bool:
        return (
            live is not None
            and (live.data, live.mode) == (wanted.data, wanted.mode)
            and (live.owner == wanted.owner or not self._owners)
        )

    def folder(self, path: str, owner: int, mode: int = 0o700) -> None:
        real = self.path(path)
        if not real.is_dir():
            real.mkdir(mode=0o700, parents=True)
            real.chmod(mode)
            self._own(real, owner)

    def write(self, path: str, content: Content) -> None:
        """Replace the file in one step, so nobody reads half of it."""
        real = self.path(path)
        real.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = real.with_name(f".{real.name}.tmp")
        temporary.unlink(missing_ok=True)
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "wb") as out:
            out.write(content.data)
            out.flush()
            os.fsync(out.fileno())
        temporary.chmod(content.mode)
        self._own(temporary, content.owner)
        temporary.replace(real)

    def delete(self, path: str) -> None:
        self.path(path).unlink(missing_ok=True)

    def _own(self, path: Path, owner: int) -> None:
        if self._owners:
            os.chown(path, owner, owner)
