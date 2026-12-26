"""Download the pinned geo files that Happ's routing profile needs."""

import hashlib
import os
from pathlib import Path

import httpx

from hlctl.errors import HlctlError
from hlctl.inventory.models import GeoFiles


def _wanted(geo: GeoFiles) -> dict[str, str]:
    return {"geoip.dat": geo.sha256.geoip, "geosite.dat": geo.sha256.geosite}


def outdated(geo: GeoFiles, target_dir: Path) -> list[str]:
    """The names of files that are missing or different."""
    return [
        name
        for name, wanted in _wanted(geo).items()
        if not (target_dir / name).is_file() or _sha256(target_dir / name) != wanted
    ]


def fetch(geo: GeoFiles, target_dir: Path) -> list[str]:
    """Download what is missing or different. Returns the names that changed."""
    changed = outdated(geo, target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in changed:
        target, wanted = target_dir / name, _wanted(geo)[name]
        url = f"https://github.com/{geo.source}/releases/download/{geo.version}/{name}"
        temporary = target_dir / f".{name}.tmp"
        try:
            with (
                httpx.stream("GET", url, follow_redirects=True, timeout=60) as response,
                temporary.open("wb") as out,
            ):
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    out.write(chunk)
            actual = _sha256(temporary)
            if actual != wanted:
                raise HlctlError(f"{name}: expected sha256 {wanted}, got {actual}")
            os.chmod(temporary, 0o644)  # noqa: PTH101
            temporary.replace(target)
        except httpx.HTTPError as exc:
            raise HlctlError(f"{url}: {exc}") from exc
        finally:
            temporary.unlink(missing_ok=True)
    return changed


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
