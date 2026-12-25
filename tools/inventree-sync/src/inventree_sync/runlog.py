"""One private, timestamped log per invocation, independent of root logging."""

from datetime import datetime
from pathlib import Path
import re
import stat
from typing import Callable, Iterable, TextIO

from . import __version__
from .log_format import Field, LogFormat, MAJOR_RULE, VALUE_COLUMN


_NAME = re.compile(r"inventree-sync_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(?:_\d+)?\.log")
_STAMP = rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\] inventree-sync "
_START = re.compile(_STAMP + rb"[0-9.]+ started \((?:sync|inspect|validate)\)\.")
_END = re.compile(_STAMP + rb"completed\. Exit code: [0-4]\.")
_TITLE = "ALTIUM LIBRARY - INVENTREE SYNCHRONIZATION"
_LEGACY_TITLE = b"Altium Library - InvenTree Synchronization"
_LEGACY_RULE = b"=" * 60
_SUMMARY = "SYNCHRONIZATION SUMMARY"


def _completed(path: Path) -> bool:
    # Both sentinels are application records. A crash, a live writer or an
    # unrelated file with a matching name alone never qualifies for deletion.
    with path.open("rb") as stream:
        first = stream.readline(256).rstrip()
        if first == MAJOR_RULE.encode("ascii"):
            if stream.readline(256).rstrip() != _TITLE.encode("ascii"):
                return False
            if stream.readline(256).rstrip() != first or stream.readline(256).strip():
                return False
            if not re.fullmatch(rb"Application *: +inventree-sync [0-9.]+", stream.readline(256).rstrip()):
                return False
            if not re.fullmatch(rb"Started *: +\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d",
                                stream.readline(256).rstrip()):
                return False
            if not re.fullmatch(rb"Command *: +(?:sync|inspect|validate)", stream.readline(256).rstrip()):
                return False
            stream.seek(max(0, stream.seek(0, 2) - 512))
            tail = stream.read().splitlines()
            return (len(tail) >= 3 and tail[-1] == first and tail[-2] == b""
                    and bool(re.fullmatch(rb"Exit code *: +[0-4]", tail[-3]))
                    and len(tail[-3]) == VALUE_COLUMN + 1)
        if first == _LEGACY_RULE:
            if stream.readline(256).rstrip() != _LEGACY_TITLE or stream.readline(256).rstrip() != first:
                return False
            if stream.readline(256).rstrip() != b"SESSION INFORMATION":
                return False
            if not re.fullmatch(rb"Started: +\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d\d:\d\d",
                                stream.readline(256).rstrip()):
                return False
            if not re.fullmatch(rb"Application: +inventree-sync [0-9.]+", stream.readline(256).rstrip()):
                return False
            if not re.fullmatch(rb"Command: +(?:sync|inspect|validate)", stream.readline(256).rstrip()):
                return False
        elif not _START.fullmatch(first):
            return False
        stream.seek(max(0, stream.seek(0, 2) - 256))
        tail = stream.read().splitlines()
        return bool(tail and _END.fullmatch(tail[-1]))


def _retain(directory: Path) -> None:
    completed = []
    for path in directory.iterdir():
        if not _NAME.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _completed(path):
                completed.append((info.st_mtime_ns, path, info))
        except FileNotFoundError:
            continue  # Concurrent pruning.
    for _, path, original in sorted(completed, reverse=True)[20:]:
        try:
            current = path.lstat()
            if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) == (
                original.st_dev, original.st_ino, original.st_mtime_ns, original.st_size
            ) and stat.S_ISREG(current.st_mode) and current.st_nlink == 1:
                path.unlink()
        except FileNotFoundError:
            continue


class RunLog:
    """Append chronological events and formatted reports to one private file."""

    def __init__(self, directory: Path, command: str, *, formatter: LogFormat | None = None,
                 defer_execution: bool = False, clock: Callable[[], datetime] | None = None):
        self.format = formatter if formatter is not None else LogFormat(directory.parent)
        self._clock = clock if clock is not None else lambda: datetime.now().astimezone()
        started = self._clock()
        self._local_day = started.date(), started.utcoffset()
        self._pending: list[str] | None = []
        self.path: Path | None = None
        self.stream: TextIO | None = None
        self.warning: str | None = None

        try:
            directory.mkdir(exist_ok=True)
            stamp = started.strftime("%Y-%m-%d_%H-%M-%S")
            suffix = 0
            while True:
                name = f"inventree-sync_{stamp}" + (f"_{suffix}" if suffix else "") + ".log"
                path = directory / name
                try:
                    self.stream = path.open("x", encoding="utf-8", errors="backslashreplace", newline="\n")
                    self.path = path
                    break
                except FileExistsError:
                    suffix += 1
            self._lines(self.format.heading(_TITLE))
            self._lines(self.format.fields((
                Field("Application", f"inventree-sync {__version__}"),
                Field("Started", self.format.session_time(started)),
                Field("Command", command),
                Field("Repository root", str(self.format.root), "literal"),
            )))
            if not defer_execution:
                self.begin_execution()
        except OSError:
            self.warning = f"Cannot create a synchronization log in {directory}."

    def begin_execution(self, session: Iterable[Field] = ()) -> None:
        if self._pending is None:
            return
        pending, self._pending = self._pending, None
        self._lines(self.format.fields(session))
        self.section("EXECUTION LOG", ())
        if pending:
            self._append("".join(pending))

    def _lines(self, lines: Iterable[str]) -> bool:
        return all(self._append(line + "\n") for line in lines)

    def _append(self, text: str) -> bool:
        if not self.stream:
            return False
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            self.warning = "Cannot write synchronization log. Log details may be incomplete."
            self._close()
            return False
        return True

    def write(self, level: str, message: str, *, details: Iterable[str] = (),
              fields: Iterable[Field] = (), gap: bool = False) -> None:
        if not self.stream:
            return
        now = self._clock()
        day = now.date(), now.utcoffset()
        lines = [""] if gap else []
        if day != self._local_day:
            lines.extend(self.format.event(now, "INFO", f"Local date and time: {self.format.session_time(now)}"))
            self._local_day = day
        lines.extend(self.format.event(now, level, message, details, fields))
        event = "\n".join(lines) + "\n"
        if self._pending is not None:
            self._pending.append(event)
        else:
            self._append(event)

    def section(self, title: str, lines: Iterable[str]) -> bool:
        self.begin_execution()
        return self._lines(("", *self.format.heading(title))) and self._lines(lines)

    def _close(self) -> None:
        if self.stream:
            try:
                self.stream.close()
            except OSError:
                self.warning = "Cannot close synchronization log. Log details may be incomplete."
            self.stream = None

    def finish(self, code: int, lines: Iterable[str] = ()) -> bool:
        if self.stream and self.path:
            complete = (
                self.section(_SUMMARY, lines)
                and self._lines(self.format.fields((Field("Exit code", code),)))
                and self._lines(("", MAJOR_RULE))
            )
            self._close()
            saved = complete and self.warning is None
            try:
                _retain(self.path.parent)
            except OSError:
                self.warning = "Cannot finish synchronization log retention."
            return saved
        return False
