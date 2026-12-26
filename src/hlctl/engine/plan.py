"""What an apply would do, in words a person can check on a phone."""

import re
from dataclasses import dataclass, field
from difflib import unified_diff

_HASH_LINE = re.compile(r"^\s*hl\.config: .*\n", re.MULTILINE)


@dataclass(frozen=True)
class FileChange:
    path: str
    action: str  # create, update, delete
    diff: str = ""
    note: str = ""


@dataclass(frozen=True)
class ProjectChange:
    name: str
    action: str  # create, update, start, remove
    note: str = ""


@dataclass
class Plan:
    new_secrets: list[str] = field(default_factory=list[str])
    files: list[FileChange] = field(default_factory=list[FileChange])
    projects: list[ProjectChange] = field(default_factory=list[ProjectChange])

    @property
    def empty(self) -> bool:
        return not (self.new_secrets or self.files or self.projects)

    def text(self) -> str:
        if self.empty:
            return "No changes."
        lines: list[str] = []
        for project in self.projects:
            lines.append(_line(project.action, f"containers of {project.name}", project.note))
        for path in self.new_secrets:
            lines.append(f"create secret {path} (random)")
        for change in self.files:
            lines.append(_line(change.action, change.path, change.note))
            lines += [f"    {line}" for line in change.diff.splitlines()]
        return "\n".join(lines)


def _line(action: str, what: str, note: str) -> str:
    return f"{action} {what}" + (f" ({note})" if note else "")


def diff(old: str, new: str) -> str:
    """Compare two templates, so a secret can't appear. The hash label only repeats the rest."""
    lines = unified_diff(
        _HASH_LINE.sub("", old).splitlines(), _HASH_LINE.sub("", new).splitlines(), n=1, lineterm=""
    )
    return "\n".join(line for line in list(lines)[2:] if not line.startswith("@@"))
