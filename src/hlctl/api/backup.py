"""Nightly copy of the hl-api database."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from hlctl.errors import HlctlError


def backup(database: Path, target_dir: Path, keep: int) -> Path:
    """Copy a live database, check the copy, then drop the oldest ones."""
    if not database.is_file():
        raise HlctlError(f"{database}: not found")
    if not target_dir.is_dir():
        raise HlctlError(f"{target_dir}: not a directory (is the disk mounted?)")
    target = target_dir / f"hl-{datetime.now(UTC):%Y%m%d}.db"
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.unlink(missing_ok=True)
    temporary.touch(mode=0o600)
    try:
        with (
            closing(sqlite3.connect(database)) as source,
            closing(sqlite3.connect(temporary)) as copy,
        ):
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            (result,) = copy.execute("PRAGMA integrity_check").fetchone()
        if result != "ok":
            raise HlctlError(f"the copy is damaged: {result}")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted(target_dir.glob("hl-????????.db"))[:-keep]:
        old.unlink()
    return target
