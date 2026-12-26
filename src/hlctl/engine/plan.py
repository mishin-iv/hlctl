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
    manual: bool = False


@dataclass
class Plan:
    new_secrets: list[str] = field(default_factory=list[str])
    files: list[FileChange] = field(default_factory=list[FileChange])
    projects: list[ProjectChange] = field(default_factory=list[ProjectChange])
    downloads: list[str] = field(default_factory=list[str])

    @property
    def empty(self) -> bool:
        return not (self.new_secrets or self.files or self.projects or self.downloads)

    def text(self) -> str:
        if self.empty:
            return "No changes."
        lines: list[str] = []
        for project in self.projects:
            lines.append(_line(project.action, f"containers of {project.name}", project.note))
        lines += self._other()
        for change in self.files:
            lines.append(_line(change.action, change.path, change.note))
            lines += [f"    {line}" for line in change.diff.splitlines()]
        return "\n".join(lines)

    def markdown(self) -> str:
        """The same for a comment on GitHub. Four backticks, because a diff may hold three."""
        if self.empty:
            return "No changes."
        lines = [
            "- " + _line(f"**{p.action}**", f"containers of `{p.name}`", p.note)
            for p in self.projects
        ]
        lines += [f"- {line}" for line in self._other()]
        for change in self.files:
            lines.append("- " + _line(change.action, f"`{change.path}`", change.note))
            if change.diff:
                lines += ["", "````diff", change.diff, "````", ""]
        return "\n".join(lines)

    @property
    def manual(self) -> list[str]:
        return [p.name for p in self.projects if p.manual]

    def _other(self) -> list[str]:
        return [f"create secret {path} (random)" for path in self.new_secrets] + [
            f"download {name}" for name in self.downloads
        ]


def _line(action: str, what: str, note: str) -> str:
    return f"{action} {what}" + (f" ({note})" if note else "")


def diff(old: str, new: str) -> str:
    """Compare two templates, so a secret can't appear. The hash label only repeats the rest."""
    lines = unified_diff(
        _HASH_LINE.sub("", old).splitlines(), _HASH_LINE.sub("", new).splitlines(), n=1, lineterm=""
    )
    return "\n".join(line for line in list(lines)[2:] if not line.startswith("@@"))
