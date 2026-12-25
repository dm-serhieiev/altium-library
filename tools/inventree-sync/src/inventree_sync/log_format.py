"""Shared layout for the plain-text synchronization log."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import os
import re
import unicodedata
from typing import Literal

WIDTH = 100
VALUE_COLUMN = 30
INDENT = 4
STATUS_WIDTH = 9
MAJOR_RULE = "=" * WIDTH
MINOR_RULE = "-" * WIDTH

# Keep explicitly quoted values together, including Windows paths with spaces.
_WORDS = re.compile(r"""[^\s"'<>]*(?:"[^"]*"|'[^']*')[^\s]*|\S+""")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")


def escape_controls(text: str) -> str:
    return _CONTROLS.sub(lambda match: ascii(match[0])[1:-1], text)


@dataclass(frozen=True, slots=True)
class Field:
    label: str
    value: object
    kind: Literal["text", "literal", "category"] = "text"


def _width(text: str) -> int:
    return sum(0 if unicodedata.combining(char) or unicodedata.category(char) == "Cf"
               else 2 if unicodedata.east_asian_width(char) in {"W", "F"}
               else 1 for char in text)


class LogFormat:
    def __init__(self, root: Path, clean: Callable[[str], str] = escape_controls):
        self.root = root.absolute()
        self.clean = clean
        self._internal_path = re.compile(
            r"(?<![\w.\\/])" + re.escape(str(self.root).rstrip("/\\")) + r"[/\\]",
            re.IGNORECASE if os.name == "nt" else 0,
        )

    def prose(self, value: str) -> str:
        """Display repository paths in existing contextual diagnostic messages."""
        return self._internal_path.sub("", self.clean(value))

    def path(self, value: Path) -> str:
        if value.is_absolute():
            normalized = Path(os.path.normpath(value))
            if normalized.is_relative_to(self.root):
                return str(normalized.relative_to(self.root))
        return str(value)

    @staticmethod
    def separator(character: str, indent: int = 0) -> str:
        return " " * indent + character * (WIDTH - 2 * indent)

    @staticmethod
    def heading(title: str, *, major: bool = True) -> tuple[str, ...]:
        if major:
            return (MAJOR_RULE, title, MAJOR_RULE, "")
        return (title, MINOR_RULE)

    @staticmethod
    def session_time(when: datetime) -> str:
        zone = when.strftime("%z")
        return f"{when:%Y-%m-%d %H:%M:%S} {zone[:3]}:{zone[3:]}"

    @staticmethod
    def _wrap(words: Iterable[str], prefix: str, continued: str, limit: int) -> Iterator[str]:
        line = prefix
        has_value = False
        for word in words:
            separator = " " if has_value else ""
            if _width(line) + len(separator) + _width(word) > limit:
                if has_value:
                    yield line
                    line = continued
                    separator = ""
                elif line.strip() and _width(continued) + _width(word) > limit:
                    yield line.rstrip()
                    line = continued
            line += separator + word
            has_value = True
        yield line.rstrip()

    def text(self, text: str, indent: int = 0, *, right: int = 0) -> Iterator[str]:
        prefix = " " * indent
        yield from self._wrap(_WORDS.findall(self.prose(text)), prefix, prefix, WIDTH - right)

    @staticmethod
    def _category_segments(path: str, width: int) -> Iterator[str]:
        segments = path.split(" / ")
        for index, segment in enumerate(segments):
            if index < len(segments) - 1:
                segment += " /"
            if _width(segment) <= width:
                yield segment
            else:
                yield from _WORDS.findall(segment)

    def category_path(self, path: str, indent: int) -> Iterator[str]:
        prefix = " " * indent
        continuation = prefix + " "
        limit = WIDTH - indent
        words = self._category_segments(f"({self.clean(path)})", limit - len(continuation))
        yield from self._wrap(words, prefix, continuation, limit)

    def field(
        self, field: Field, indent: int = 0, *, right: int = 0, value_column: int = VALUE_COLUMN,
    ) -> Iterator[str]:
        label = self.clean(field.label) + ":"
        length = _width(label)
        prefix = " " * indent + label + " " * max(1, value_column - length)
        continued = " " * _width(prefix)
        limit = WIDTH - right
        value = field.value
        if isinstance(value, Path) or field.kind == "literal":
            text = self.clean(self.path(value) if isinstance(value, Path) else str(value))
            if len(continued) + _width(text) > limit:
                yield prefix.rstrip()
                yield continued + text
            else:
                yield prefix + text
        elif field.kind == "category":
            words = self._category_segments(self.clean(str(value)), limit - len(continued))
            yield from self._wrap(words, prefix, continued, limit)
        else:
            yield from self._wrap(_WORDS.findall(self.prose(str(value))), prefix, continued, limit)

    def fields(
        self, fields: Iterable[Field], indent: int = 0, *, right: int = 0,
        alignment: Literal["global", "local", "compact"] = "global",
    ) -> Iterator[str]:
        visible = tuple(field for field in fields if field.value is not None)
        column = VALUE_COLUMN
        if alignment == "local" and visible:
            column = max(_width(self.clean(field.label) + ":") for field in visible) + 2
        elif alignment == "compact":
            column = 0
        for field in visible:
            yield from self.field(field, indent, right=right, value_column=column)

    def event(
        self, when: datetime, status: str, message: str,
        details: Iterable[str] = (), fields: Iterable[Field] = (),
    ) -> Iterator[str]:
        prefix = f"[{when:%H:%M:%S}] {('[' + status + ']'):<{STATUS_WIDTH}} "
        yield from self._wrap(_WORDS.findall(self.prose(message)), prefix, " " * len(prefix), WIDTH)
        for detail in details:
            yield from self.text(detail, len(prefix))
        yield from self.fields(fields, len(prefix), alignment="compact")
