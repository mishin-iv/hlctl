"""File-based secret store: `<name>.v<N>` files plus a `<name>.current` symlink."""

import hashlib
import os
import re
import secrets
import string
from pathlib import Path

from pydantic import BaseModel, ValidationError

from hlctl.errors import SecretError
from hlctl.inventory.models import SECRET_PATH, GenerateSpec
from hlctl.secrets.reality import RealityKey, new_key

DEFAULT_ROOT = Path("/etc/hl/secrets")
_PATH_ALPHABET = string.ascii_lowercase + string.digits


def generate(spec: GenerateSpec) -> str:
    if spec.kind == "path":
        return "".join(secrets.choice(_PATH_ALPHABET) for _ in range(spec.length))
    return secrets.token_urlsafe(spec.length)[: spec.length]


class SecretStore:
    def __init__(self, root: Path = DEFAULT_ROOT) -> None:
        self.root = root

    def _base(self, path: str) -> Path:
        if not SECRET_PATH.match(path):
            raise SecretError(f"bad secret path: {path}")
        return self.root / path

    def _versions(self, base: Path) -> list[int]:
        pattern = re.compile(re.escape(base.name) + r"\.v(\d+)$")
        if not base.parent.is_dir():
            return []
        return sorted(int(m[1]) for p in base.parent.iterdir() if (m := pattern.match(p.name)))

    def get(self, path: str, version: int | None = None) -> str:
        base = self._base(path)
        suffix = ".current" if version is None else f".v{version}"
        try:
            return base.with_name(base.name + suffix).read_text(encoding="utf-8")
        except FileNotFoundError:
            which = "" if version is None else f" version {version}"
            raise SecretError(f"secret {path}{which} is not set") from None
        except PermissionError:
            raise SecretError(f"no permission to read secret {path} (run as root?)") from None

    def version(self, path: str) -> int:
        """The number of the current version."""
        base = self._base(path)
        try:
            return int(base.with_name(base.name + ".current").readlink().name.rpartition(".v")[2])
        except FileNotFoundError:
            raise SecretError(f"secret {path} is not set") from None

    def get_model[T: BaseModel](self, path: str, kind: type[T]) -> T:
        """Read a secret that is a JSON object."""
        try:
            return kind.model_validate_json(self.get(path))
        except ValidationError:
            # The validation message would quote the secret, so it is dropped.
            fields = ", ".join(kind.model_fields)
            raise SecretError(f"{path} must be JSON with these fields: {fields}") from None

    def exists(self, path: str) -> bool:
        base = self._base(path)
        return base.with_name(base.name + ".current").exists()

    def put(self, path: str, value: str) -> int:
        """Store a new version and make it current. Returns the version number."""
        if not value:
            raise SecretError("refusing to store an empty secret")
        base = self._base(path)
        base.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        number = max(self._versions(base), default=0) + 1
        target = base.with_name(f"{base.name}.v{number}")
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(value)
        temporary = base.with_name(f".{base.name}.current.tmp")
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(target.name)
        temporary.replace(base.with_name(base.name + ".current"))
        return number

    def ensure(self, path: str, spec: GenerateSpec) -> str:
        """Return the secret, creating a random one the first time."""
        if not self.exists(path):
            self.put(path, generate(spec))
        return self.get(path)

    def ensure_digest(self, path: str, spec: GenerateSpec) -> str:
        return hashlib.sha256(self.ensure(path, spec).encode()).hexdigest()

    def ensure_reality(self, path: str) -> RealityKey:
        if not self.exists(path):
            self.put(path, new_key().model_dump_json())
        return self.get_model(path, RealityKey)

    def names(self) -> list[str]:
        suffix = ".current"
        return sorted(
            str(p.relative_to(self.root))[: -len(suffix)] for p in self.root.rglob("*" + suffix)
        )
