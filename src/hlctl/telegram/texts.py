"""Texts of the public bot and of scheduled messages.

They live in the config repo as Jinja2 templates, because they are personal and
in the language of the people who read them. The result is Telegram HTML.
"""

from collections.abc import Iterable, Mapping
from html.parser import HTMLParser
from typing import Any, Literal

from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

Style = Literal["message", "caption", "button", "command"]
# Telegram's limits, in characters after formatting is removed.
LIMITS: dict[Style, int] = {"message": 4096, "caption": 1024, "button": 64, "command": 256}
TAGS = frozenset(
    "a b blockquote code del em i ins pre s span strike strong tg-spoiler u".split()  # noqa: SIM905
)

# Example values of every variable. Texts are tried with all first values, then all second ones.
ACCESS = {"url": ("https://example.org/a/b", "https://example.org/a/b"), "migrating": (True, False)}
STATUS = {
    "traffic_gb": (12.3, 0.0),
    "last_update": ("2026-01-31 09:30 UTC", ""),
    "devices": (2, 0),
    "old_key_only": (False, True),
}

Variables = Mapping[str, tuple[Any, Any]]
PUBLIC: dict[str, tuple[Style, Variables]] = {
    "start": ("message", {}),
    "help": ("message", {}),
    "access": ("message", ACCESS),
    "qr_caption": ("caption", {}),
    "pending": ("message", {}),
    "approved": ("message", {}),
    "declined": ("message", {}),
    "disabled": ("message", {}),
    "no_access": ("message", {}),
    "status": ("message", STATUS),
    "reset_question": ("message", {}),
    "reset_done": ("message", {}),
    "reset_cancelled": ("message", {}),
    "error": ("message", {}),
    "button_get": ("button", {}),
    "button_reset": ("button", {}),
    "button_cancel": ("button", {}),
    "command_get": ("command", {}),
    "command_status": ("command", {}),
    "command_reset": ("command", {}),
    "command_help": ("command", {}),
}


class Texts:
    def __init__(self, templates: Mapping[str, str]) -> None:
        # StrictUndefined: a mistyped variable is an error, not an empty space.
        self._jinja = SandboxedEnvironment(
            autoescape=True, undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True
        )
        self._templates = templates

    def render(self, key: str, /, **variables: Any) -> str:
        return self._jinja.from_string(self._templates[key]).render(variables).strip()


def check(templates: Mapping[str, str], public: bool, scheduled: Iterable[str]) -> list[str]:
    """Problems that would otherwise appear only when a person gets the message."""
    expected: dict[str, tuple[Style, Variables]] = dict(PUBLIC) if public else {}
    for key in scheduled:
        expected.setdefault(key, ("message", {}))
    known = PUBLIC.keys() | expected.keys()
    problems = [f"text {key!r} is missing" for key in expected if key not in templates]
    problems += [f"text {key!r} is not used anywhere" for key in templates if key not in known]
    texts = Texts(templates)
    for key, (style, variables) in expected.items():
        if key not in templates:
            continue
        found: list[str] = []
        for which in (0, 1):
            try:
                result = texts.render(key, **{k: v[which] for k, v in variables.items()})
            except (TemplateError, TypeError, ValueError) as exc:
                found.append(f"text {key!r}: {exc}")
            else:
                found += [f"text {key!r}: {p}" for p in _check_html(result, style)]
        problems += dict.fromkeys(found)
    return problems


def _check_html(text: str, style: Style) -> list[str]:
    parser = _TelegramHtml()
    parser.feed(text)
    parser.close()
    problems = parser.problems + [f"<{tag}> is not closed" for tag in parser.open]
    if style in {"button", "command"} and (parser.tags or "&" in text):
        problems.append("must be plain text")
    length = len("".join(parser.text))
    if not length:
        problems.append("is empty")
    if length > LIMITS[style]:
        problems.append(f"has {length} characters, at most {LIMITS[style]} are allowed")
    return problems


class _TelegramHtml(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open: list[str] = []
        self.text: list[str] = []
        self.problems: list[str] = []
        self.tags = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags += 1
        if tag not in TAGS:
            self.problems.append(f"Telegram does not support <{tag}>")
        else:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in TAGS:
            return
        if not self.open or self.open.pop() != tag:
            self.problems.append(f"</{tag}> does not match")

    def handle_data(self, data: str) -> None:
        self.text.append(data)
