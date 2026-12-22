"""Stage layout and status messages with per-stream Windows color detection."""

from collections import Counter
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes
from enum import Enum
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Iterator, TextIO

from .models import Exclusions
from .runlog import RunLog


@contextmanager
def _ansi(stream: TextIO, enabled: bool) -> Iterator[bool]:
    if not enabled or not stream.isatty() or os.environ.get("TERM") == "dumb":
        yield False
        return
    if sys.platform != "win32":
        yield bool(os.environ.get("TERM"))
        return

    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, c.POINTER(wintypes.DWORD)]
    kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.GetConsoleMode.restype = kernel.SetConsoleMode.restype = wintypes.BOOL
    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
    except (OSError, ValueError, AttributeError):
        yield False
        return
    mode = wintypes.DWORD()
    if not kernel.GetConsoleMode(handle, c.byref(mode)):
        yield False
        return
    current = mode.value
    requested = current | 0x0001 | 0x0004  # PROCESSED_OUTPUT | VIRTUAL_TERMINAL_PROCESSING
    changed = requested != current and bool(kernel.SetConsoleMode(handle, requested))
    try:
        yield changed or requested == current
    finally:
        if changed:
            kernel.SetConsoleMode(handle, current)


class Stage(Enum):
    CONFIG = "Loading configuration"
    CATEGORIES = "Connecting to InvenTree and retrieving categories"
    PARTS = "Retrieving components"
    PREPARE = "Preparing and validating data"
    GENERATE = "Generating SQLite snapshot"
    VERIFY = "Verifying SQLite snapshot"
    PUBLISH = "Publishing database"


_UNITS = {Stage.PARTS: "components", Stage.PREPARE: "processed", Stage.GENERATE: "records", Stage.VERIFY: "tables"}
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_SENSITIVE = re.compile(
    r"(?i)\b(?:authorization|(?:set-)?cookie|password|(?:api[_ -]?)?token|secret)\s*['\"]?\s*[:=].*"
    r"|\b(?:basic|bearer|token)\s+(?!authentication\b)[a-z0-9+/_.=-]{8,}"
    r"|https?://[^\s'\"<>]*(?:@|\?|#)[^\s'\"<>]*"
)


def interactive() -> bool:
    if any(os.environ.get(key, "").casefold() not in {"", "0", "false"}
           for key in ("CI", "GITHUB_ACTIONS", "TF_BUILD")):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    except (AttributeError, OSError, ValueError):
        return False


def progress_text(done: int, total: int | None, elapsed: float, unit: str, width: int) -> str:
    if not total:
        return f"{done} {unit} | {elapsed:.1f}s elapsed"
    rate = done / elapsed if elapsed else 0
    stats = f"{done} / {total} {unit}"
    if rate:
        stats += f" | {rate:.0f}/s | ETA: {(total - done) / rate:.0f}s"
    length = min(30, width - len(stats) - 9)
    percent = f"{done * 100 // total:3d}%"
    if length < 5:
        return f"{percent} {stats}"
    filled = done * length // total
    return f"[{'#' * filled}{'-' * (length - filled)}] {percent} {stats}"


class Reporter:
    RULE = "-" * 60
    DETAIL = " " * 15
    COLORS = {"INFO": 36, "OK": 32, "SKIP": 90, "WARNING": 33, "ERROR": 31}

    def __init__(self, command: str, directory: Path, *, verbose: bool, no_color: bool):
        self.command = command
        self.verbose = verbose
        self.color = not no_color and "NO_COLOR" not in os.environ
        self.dynamic = interactive()
        self.stages = tuple(Stage)[:{"inspect": 3, "validate": 6, "sync": 7}[command]]
        self.current: Stage | None = None
        self.started = self.stage_start = self.last_update = time.monotonic()
        self.frame_width = 0
        self.secrets: tuple[str, ...] = ()
        self.warnings = self.errors = 0
        self.retrieved: int | None = None
        self.skipped: int | None = None
        self.skipped_categories = 0
        self.validation_issues = 0
        self.exclusion_reasons: Counter[str] = Counter()
        self.log = RunLog(directory / "logs", command)
        print(f"Altium Library - InvenTree Synchronization\n{self.RULE}", flush=True)

    def clean(self, text: str) -> str:
        for secret in self.secrets:
            if len(secret) < 4:
                text = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[redacted]", text)
            else:
                text = text.replace(secret, "[redacted]")
        return _CONTROLS.sub(lambda m: ascii(m[0])[1:-1], _SENSITIVE.sub("[redacted]", text))

    def _emit(self, text: str, stream: TextIO, *, end: str = "\n") -> None:
        try:
            print(text, file=stream, end=end, flush=True)
        except UnicodeEncodeError:
            print(text.encode(stream.encoding, "backslashreplace").decode(stream.encoding),
                  file=stream, end=end, flush=True)

    def _record(self, level: str, text: str) -> None:
        self.log.write(level, self.clean(text))
        self._log_warning()

    def _log_warning(self) -> None:
        if self.log.warning:
            warning, self.log.warning = self.log.warning, None
            self.warnings += 1
            self._status("WARNING", warning, (), sys.stdout)

    def note(self, text: str) -> None:
        if self.verbose:
            self.status("INFO", text)
        else:
            self._record("INFO", text)

    def _clear(self) -> None:
        if self.frame_width:
            self._emit("\r" + " " * self.frame_width + "\r", sys.stdout, end="")
            self.frame_width = 0

    def _end_stage(self) -> None:
        self._clear()
        if self.current:
            elapsed = time.monotonic() - self.stage_start
            self._record("INFO", f"{self.current.value} duration: {elapsed:.3f} s")

    def stage(self, stage: Stage) -> None:
        self._end_stage()
        self.current = stage
        self.stage_start = self.last_update = time.monotonic()
        heading = f"[{self.stages.index(stage) + 1}/{len(self.stages)}] {stage.value}"
        if self.command == "validate" and stage in (Stage.GENERATE, Stage.VERIFY):
            heading += " in memory"
        with _ansi(sys.stdout, self.color) as color:
            self._emit("\n" + (f"\x1b[36m{heading}\x1b[0m" if color else heading), sys.stdout)
        self._record("INFO", heading)

    def _status(self, level: str, message: str, details: tuple[str, ...],
                stream: TextIO, *, summary: bool = False) -> None:
        self._clear()
        prefix = f"[{level}]"
        with _ansi(stream, self.color) as color:
            tag = f"\x1b[{self.COLORS[level]}m{prefix}\x1b[0m" if color else prefix
            label = tag + " " if summary else "    " + tag + " " * (11 - len(prefix))
            self._emit(label + self.clean(message), stream)
            for detail in details:
                text = self.clean(detail)
                self._emit(self.DETAIL + (f"\x1b[37m{text}\x1b[0m" if color else text), stream)

    def status(self, level: str, message: str, *details: str, count: int = 1, summary: bool = False) -> None:
        if level == "WARNING":
            self.warnings += count
        if level == "ERROR":
            self.errors += count
        stream = sys.stderr if level == "ERROR" or (summary and self.errors) else sys.stdout
        self._status(level, message, details, stream, summary=summary)
        severity = level if level in ("WARNING", "ERROR") else "INFO"
        self._record(severity, " ".join((message, *details)))

    def progress(self, done: int, total: int | None) -> None:
        # Reserve completion for the success message after all checks, including
        # pagination consistency, cross-record checks and transaction commit.
        now = time.monotonic()
        if (total is not None and done >= total) or now - self.last_update < (0.2 if self.dynamic else 10):
            return
        self.last_update = now
        width = shutil.get_terminal_size().columns - 1
        unit = _UNITS[self.current]
        if self.dynamic and width >= 36:
            text = progress_text(done, total, now - self.stage_start, unit, width - len(self.DETAIL))
            line = (self.DETAIL + text)[:width]
            self._emit("\r" + line.ljust(min(width, self.frame_width)), sys.stdout, end="")
            self.frame_width = len(line)
        else:
            amount = str(done) if total is None else f"{done} / {total}"
            self._status("INFO", f"{amount} {unit} in {now - self.stage_start:.1f} s.", (), sys.stdout)

    def server(self, address: str, method: str) -> None:
        self._emit("    Server:    " + self.clean(address), sys.stdout)
        self._record("INFO", f"Server: {address}")
        self.note(f"Authentication method: {method}")

    def version(self, label: str, value: str) -> None:
        self.note(f"{label}: {value}")

    def page(self, endpoint: str, number: int, accepted: int, total: int | None) -> None:
        parts = self.current == Stage.PARTS
        unit = "components" if parts else "categories"
        amount = str(accepted) if total is None else f"{accepted} / {total}"
        self.note(f"GET {endpoint} page {number}: {amount} {unit}.")
        if parts:
            self.retrieved = accepted
            self.progress(accepted, total)

    def retry(self, endpoint: str, status: int, attempt: int, delay: float) -> None:
        self.status("WARNING", f"GET {endpoint}: HTTP {status}. Retry {attempt} in {delay:g} s.")

    def categories(self, path: str, root: int, count: int, scope: int) -> None:
        self.status("OK", "Server connection established.")
        self.status("OK", "Authentication successful.")
        self.status("OK", "Categories retrieved.", f"Root category: {path} (PK {root})",
                    f"Categories retrieved: {count}", f"Categories in scope: {scope}")
        self.stage(Stage.PARTS)
        self.status("INFO", "Retrieving components and parameters...")

    def generated(self, records: int) -> None:
        self.status("OK", "Database tables created.")
        unit = "record" if records == 1 else "records"
        self.status("OK", f"{records} component {unit} written.")
        self.stage(Stage.VERIFY)

    def verified(self) -> None:
        self.status("OK", "Database integrity check passed.")
        self.status("OK", "Schema and records verified.")
        if self.command == "sync":
            self.stage(Stage.PUBLISH)

    def exclusions(self, excluded: Exclusions) -> None:
        self.skipped = len(excluded.part_pks)
        self.skipped_categories = len(excluded.categories)
        self.validation_issues = len(excluded.issues)
        if not self.skipped:
            return
        self.exclusion_reasons = Counter(issue.kind for issue in excluded.issues)
        self.status("WARNING", f"Components excluded from export: {self.skipped}.",
                    *(f"{reason}: {count}" for reason, count in self.exclusion_reasons.items()), count=len(excluded.issues))
        for issue in excluded.issues:
            self._record("WARNING", f"Component excluded from export. {issue.kind} | {issue.describe()} "
                         f"| {issue.suggestion or 'Correct the source record.'}")
        if excluded.categories:
            names = [group.category.name for group in excluded.categories[:3]]
            if self.skipped_categories > len(names):
                names.append(f"and {self.skipped_categories - len(names)} more")
            self.status("WARNING", f"Categories excluded from export: {self.skipped_categories}.",
                        "All components were excluded from " + ", ".join(names) + ".",
                        count=self.skipped_categories)
            for group in excluded.categories:
                self._record("WARNING", f"Category excluded from export. Category pk={group.category.pk} "
                             f"name={group.category.name!r} path={group.path!r}, source components: "
                             f"{group.source_count}. All components were excluded.")
        if self.log.stream:
            self.status("INFO", "See log file for exclusion details.")

    def validation_details(self, text: str) -> None:
        self._record("ERROR", text)

    def finish(self, code: int, stats: dict[str, str | int], *, offline: bool, published: bool) -> None:
        if code and self.current:
            for stage in self.stages[self.stages.index(self.current) + 1:]:
                self.stage(stage)
                self.status("SKIP", "Previous stage failed.")
        self._end_stage()
        stream = sys.stderr if code else sys.stdout
        self._emit("\n" + self.RULE, stream)
        action = {"sync": "Synchronization", "inspect": "Inspection", "validate": "Validation"}[self.command]
        message = action + (" failed." if code else " completed successfully.")
        if code and published:
            message = "Synchronization failed after database publication."
        level = "ERROR" if code else "OK"
        if not code and self.skipped:
            level = "WARNING"
            message = f"{action} completed with warnings."
        self.status(level, message, summary=True, count=0)
        if offline:
            self.status("WARNING", "Existing local database was not modified.", summary=True)
            self.status("OK", "Local database remains available for offline use.", summary=True)
        elapsed = time.monotonic() - self.started
        if self.retrieved is not None:
            if self.command == "inspect":
                stats = {"Components": self.retrieved, **stats}
            else:
                stats = {"Retrieved components": self.retrieved, **stats}
                if self.skipped is not None:
                    stats.update({"Skipped components": self.skipped, "Skipped categories": self.skipped_categories,
                                  "Validation issues": self.validation_issues, **self.exclusion_reasons})
        for key, value in stats.items():
            self._record("INFO", f"{key}: {value}")
        self._record("INFO", f"Warnings: {self.warnings}. Errors: {self.errors}. Elapsed time: {elapsed:.3f} s.")
        self.log.finish(code)
        self._log_warning()
        stats.update({"Warnings": self.warnings, "Errors": self.errors, "Elapsed time": f"{elapsed:.1f} s"})
        width = max(map(len, stats)) + 3
        self._emit("", stream)
        for key, value in stats.items():
            self._emit(self.clean(f"    {key + ':':<{width}}{value}"), stream)
        if self.log.path:
            self._emit("\n" + self.clean(f"    Log: {self.log.path}"), stream)
        self.secrets = ()
