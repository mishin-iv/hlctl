"""The history of successful applies. Holds templates and secret versions, never secrets."""

import shutil
from datetime import datetime
from pathlib import Path

from pydantic import Field

from hlctl.engine.render import Render, Stored
from hlctl.errors import NotFoundError

KEEP = 50


class Generation(Stored):
    number: int
    created: datetime
    hlctl: str
    commit: str | None
    rollback_of: int | None = None
    render: Render
    secrets: dict[str, int]
    # Database format per project, to refuse a rollback that old code couldn't read.
    schemas: dict[str, str] = Field(default_factory=dict)
    images: dict[str, str] = Field(default_factory=dict)
    plan: str


class Generations:
    def __init__(self, root: Path) -> None:
        self.root = root

    def numbers(self) -> list[int]:
        if not self.root.is_dir():
            return []
        return sorted(int(p.name) for p in self.root.iterdir() if p.name.isdigit())

    def get(self, number: int) -> Generation:
        try:
            text = (self.root / str(number) / "generation.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            raise NotFoundError(f"there is no generation {number}") from None
        return Generation.model_validate_json(text)

    def last(self) -> Generation | None:
        numbers = self.numbers()
        return self.get(numbers[-1]) if numbers else None

    def next_number(self) -> int:
        return max(self.numbers(), default=0) + 1

    def save(self, generation: Generation) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.root / ".new"
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir(mode=0o700)
        (temporary / "generation.json").write_text(
            generation.model_dump_json(indent=2), encoding="utf-8"
        )
        temporary.rename(self.root / str(generation.number))
        for number in self.numbers()[:-KEEP]:
            shutil.rmtree(self.root / str(number))
