"""Rendered files hold placeholders, never secrets. They are filled in on the server.

A placeholder names a secret and how to use it:

    {{kv/platform/x}}           the value
    {{kv/platform/x#user}}      one field of a JSON value ("#user?" may be missing)
    {{sha256:kv/platform/x}}    its hash
"""

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from hlctl.errors import SecretError
from hlctl.inventory.models import GenerateSpec
from hlctl.secrets.reality import RealityKey
from hlctl.secrets.store import SecretStore

PLACEHOLDER = re.compile(r"\{\{(sha256:)?(kv(?:/[a-z0-9][a-z0-9-]*)+)(?:#([a-z_]+)(\?)?)?\}\}")


class Placeholders(SecretStore):
    """Stands in for the secret store while rendering. Remembers what was asked for."""

    def __init__(self) -> None:
        super().__init__(Path("/nonexistent"))
        self.generated: dict[str, GenerateSpec] = {}
        self.reality_keys: list[str] = []

    def get(self, path: str, version: int | None = None) -> str:
        return f"{{{{{path}}}}}"

    def ensure(self, path: str, spec: GenerateSpec) -> str:
        self.generated[path] = spec
        return self.get(path)

    def ensure_digest(self, path: str, spec: GenerateSpec) -> str:
        self.generated[path] = spec
        return f"{{{{sha256:{path}}}}}"

    def ensure_reality(self, path: str) -> RealityKey:
        if path not in self.reality_keys:
            self.reality_keys.append(path)
        return self.get_model(path, RealityKey)

    def get_model[T: BaseModel](self, path: str, kind: type[T]) -> T:
        fields = {
            name: f"{{{{{path}#{name}{'' if field.is_required() else '?'}}}}}"
            for name, field in kind.model_fields.items()
        }
        return kind.model_validate(fields)

    def put(self, path: str, value: str) -> int:
        raise SecretError("secrets can't be changed while rendering")


def references(text: str) -> set[str]:
    return {match[2] for match in PLACEHOLDER.finditer(text)}


def fill(text: str, value_of: Callable[[str], str]) -> str:
    """Replace every placeholder. The text is JSON, so values are escaped for a JSON string.
    An empty value stands for a secret that doesn't exist yet."""

    def value(match: re.Match[str]) -> str:
        digest, path, field, optional = match.groups()
        result = value_of(path)
        if field and result:
            result = _field(path, result, field, optional is not None)
        if digest:
            result = hashlib.sha256(result.encode()).hexdigest()
        return json.dumps(result, ensure_ascii=False)[1:-1]

    return PLACEHOLDER.sub(value, text)


def _field(path: str, secret: str, field: str, optional: bool) -> str:
    # No message here may quote the secret.
    try:
        parsed = json.loads(secret)
    except ValueError:
        raise SecretError(f"{path} must be JSON") from None
    values = cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {}
    found = values.get(field, "" if optional else None)
    if not isinstance(found, str):
        raise SecretError(f"{path} must be JSON with a text field {field!r}")
    return found
