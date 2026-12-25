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
import textwrap
from threading import Event, Thread
import time
from typing import Iterator, TextIO

from .log_format import Field, INDENT, LogFormat, escape_controls
from .models import Exclusions, ValidationIssue
from .runlog import RunLog
from .validation_report import category_lines, component_lines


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
    CONNECT = "Connecting to InvenTree"
    CATEGORIES = "Retrieving categories"
    PARTS = "Retrieving components"
    PREPARE = "Preparing and validating data"
    GENERATE = "Generating SQLite snapshot"
    VERIFY = "Verifying SQLite snapshot"
    PUBLISH = "Publishing database"


_UNITS = {Stage.PARTS: "components", Stage.PREPARE: "processed", Stage.GENERATE: "records", Stage.VERIFY: "tables"}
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
    DETAIL = " " * 15
    COLORS = {"INFO": 36, "OK": 32, "SKIP": 90, "WARNING": 33, "ERROR": 31}

    def __init__(self, command: str, directory: Path, *, verbose: bool, no_color: bool):
        self.command = command
        self.verbose = verbose
        self.color = not no_color and "NO_COLOR" not in os.environ
        self.dynamic = interactive()
        self.heading_width = max(1, shutil.get_terminal_size().columns - 1)
        self.stages = tuple(Stage)[:{"inspect": 4, "validate": 7, "sync": 8}[command]]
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
        self.authentication_attempts = self.http_retries = 0
        self._connected = False
        self._versions: dict[str, str] = {}
        self._page: tuple[int, int | None, float] | None = None
        self._excluded = Exclusions()
        self.fatal_issues: tuple[ValidationIssue, ...] = ()
        self.failure: tuple[str, ...] = ()
        root = directory.parent if directory.name.casefold() == "tools" else directory
        self.log = RunLog(directory / "logs", command, formatter=LogFormat(root, self.clean), defer_execution=True)
        self.configuration = directory / "config.toml"
        self._title("Altium Library - InvenTree Synchronization", sys.stdout)

    def remember_secret(self, value: str) -> None:
        for form in (value, repr(value)[1:-1]):
            if form and form not in self.secrets:
                self.secrets += (form,)

    def clean(self, text: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            if len(secret) < 4:
                text = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[redacted]", text)
            else:
                text = text.replace(secret, "[redacted]")
        return escape_controls(_SENSITIVE.sub("[redacted]", text))

    def _emit(self, text: str, stream: TextIO, *, end: str = "\n") -> None:
        try:
            print(text, file=stream, end=end, flush=True)
        except UnicodeEncodeError:
            print(text.encode(stream.encoding, "backslashreplace").decode(stream.encoding),
                  file=stream, end=end, flush=True)

    def _record(self, level: str, text: str, *, details: tuple[str, ...] = (),
                fields: tuple[Field, ...] = (), gap: bool = False) -> None:
        self.log.write(level, text, details=details, fields=fields, gap=gap)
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
            width = min(self.frame_width, max(0, shutil.get_terminal_size().columns - 1))
            self._emit("\r" + " " * width + "\r", sys.stdout, end="")
            self.frame_width = 0

    def _end_stage(self) -> None:
        self._clear()
        if self.current:
            elapsed = time.monotonic() - self.stage_start
            self._record("INFO", f"{self.current.value} duration: {elapsed:.3f} s")

    def stage(self, stage: Stage) -> None:
        self._end_stage()
        self.current = stage
        self._page = None
        self.stage_start = self.last_update = time.monotonic()
        self._heading(stage)

    def _emit_heading(self, text: str, stream: TextIO) -> None:
        with _ansi(stream, self.color) as color:
            self._emit(f"\x1b[36m{text}\x1b[0m" if color else text, stream)

    def _title(self, title: str, stream: TextIO) -> None:
        rule = "=" * self.heading_width
        lines = textwrap.wrap(title, width=self.heading_width)
        self._emit_heading("\n".join((rule, *lines, rule)), stream)
        self._emit("", stream)

    def _heading(self, stage: Stage, *, skipped: bool = False) -> None:
        heading = f"[{self.stages.index(stage) + 1}/{len(self.stages)}] {stage.value}"
        if self.command == "validate" and stage in (Stage.GENERATE, Stage.VERIFY):
            heading += " in memory"
        if skipped:
            heading += " (skipped)"
        if stage is not self.stages[0]:
            self._emit("", sys.stdout)
        self._emit_heading(heading, sys.stdout)
        self._record("SKIP" if skipped else "INFO", heading, gap=True)

    def _status(self, level: str, message: str, details: tuple[str, ...],
                stream: TextIO) -> None:
        self._clear()
        prefix = f"[{level}]"
        with _ansi(stream, self.color) as color:
            tag = f"\x1b[{self.COLORS[level]}m{prefix}\x1b[0m" if color else prefix
            label = "    " + tag + " " * (11 - len(prefix))
            self._emit(label + self.clean(message), stream)
            for detail in details:
                text = self.clean(detail)
                self._emit(self.DETAIL + (f"\x1b[37m{text}\x1b[0m" if color else text), stream)

    def status(self, level: str, message: str, *details: str, count: int = 1,
               summary: bool = False, fields: tuple[Field, ...] = ()) -> None:
        if level == "WARNING":
            self.warnings += count
        if level == "ERROR":
            self.errors += count
        stream = sys.stderr if level == "ERROR" or (summary and self.errors) else sys.stdout
        console_details = details + tuple(f"{field.label}: {field.value}" for field in fields)
        self._status(level, message, console_details, stream)
        self._record(level, message, details=details, fields=fields)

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

    @contextmanager
    def waiting(self) -> Iterator[None]:
        """Draw while the caller blocks in Requests. The worker owns no HTTP state."""
        stop = Event()
        start = time.monotonic()

        def animate() -> None:
            interval = 0.2 if self.dynamic else 10.0
            frame = 0
            while not stop.wait(interval):
                elapsed = time.monotonic() - start
                try:
                    self._waiting_frame(elapsed, frame)
                except (OSError, ValueError):
                    # Console write errors cannot change the API result.
                    return
                frame += 1

        worker = Thread(target=animate, name="inventree-http-wait", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
            self._clear()

    def _waiting_frame(self, elapsed: float, frame: int) -> None:
        message = "Waiting for server response" if self._page is None else "Waiting for next page"
        wait = f"{message}... {elapsed:.1f}s"
        progress = ""
        if self._page is not None:
            done, total, measured = self._page
            unit = "components" if self.current == Stage.PARTS else "categories"
            if total is not None and done < total:
                progress = f"{done} / {total} {unit} | {done * 100 // total}%"
            else:
                progress = f"{done} {unit} | {measured:.1f}s elapsed"
        if not self.dynamic:
            detail = (progress,) if progress else ()
            self._status("INFO", wait, detail, sys.stdout)
            return

        width = max(1, shutil.get_terminal_size().columns - 1)
        spinner = "|/-" + chr(92)
        prefix = f"{spinner[frame % len(spinner)]} "
        indent = self.DETAIL if width >= len(self.DETAIL) + len(wait) + 2 else ""
        measured_text = f"{progress} | {wait}" if progress else wait
        if len(indent + prefix + measured_text) > width:
            indent = ""
        if progress and len(prefix + measured_text) > width and self._page is not None:
            done, total, _ = self._page
            amount = f"{done}/{total} {done * 100 // total}%" if total and done < total else str(done)
            measured_text = f"{amount} | Next page... {elapsed:.1f}s"
        if len(prefix + measured_text) > width:
            measured_text = wait
        target = (indent + prefix + measured_text)[:width]
        self._emit("\r" + target.ljust(min(width, self.frame_width)), sys.stdout, end="")
        self.frame_width = len(target)

    def connected(self) -> None:
        if not self._connected:
            self._connected = True
            self.status("OK", "Server connection established.")

    def authenticated(self) -> None:
        self.connected()
        fields = tuple(Field(label, value) for label, value in self._versions.items())
        self.status("OK", "Authentication successful.", fields=fields)
        self.stage(Stage.CATEGORIES)
        self.status("INFO", "Retrieving category hierarchy...")

    def session(self, address: str | None = None, method: str | None = None, database: Path | None = None) -> None:
        auth = {"basic": "Username/password", "token": "API token"}.get(method) if method else None
        self.log.begin_execution((
            Field("Server", address, "literal"), Field("Authentication", auth),
            Field("Configuration", self.configuration), Field("Database", database),
        ))
        self._log_warning()

    def server(self, address: str, method: str) -> None:
        self._emit("    Server:    " + self.clean(address), sys.stdout)
        name = "Basic" if method == "basic" else "Token"
        self._emit(f"    Auth:      {name} Authentication", sys.stdout)
        self.status("INFO", "Connecting to server...")

    def version(self, label: str, value: str) -> None:
        if label in self._versions:
            return
        self._versions[label] = value
        if self.current != Stage.CONNECT:
            self.status("INFO", "Server version information received.", fields=(Field(label, value),))

    def page(self, endpoint: str, number: int, accepted: int, total: int | None) -> None:
        parts = self.current == Stage.PARTS
        unit = "components" if parts else "categories"
        amount = str(accepted) if total is None else f"{accepted} / {total}"
        self._page = accepted, total, time.monotonic() - self.stage_start
        self.note(f"GET {endpoint} page {number}: {amount} {unit}.")
        if parts:
            self.retrieved = accepted
            self.progress(accepted, total)

    def retry(self, endpoint: str, status: int, attempt: int, delay: float) -> None:
        self.http_retries += 1
        self.status("WARNING", f"GET {endpoint}: HTTP {status}. Retry {attempt} in {delay:g} s.")

    def categories(self, path: str, root: int, count: int, scope: int) -> None:
        self.status("OK", "Categories retrieved.", fields=(
            Field("Root category", path, "category"), Field("Root category PK", root),
            Field("Categories retrieved", count), Field("Categories in scope", scope),
        ))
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
        self._excluded = excluded
        self.skipped = len(excluded.part_pks)
        self.skipped_categories = len(excluded.categories)
        self.validation_issues = len(excluded.issues)
        if not self.skipped:
            return
        self.exclusion_reasons = Counter(issue.kind for issue in excluded.issues)
        self.status("WARNING", f"Components excluded from export: {self.skipped}.",
                    *(f"{reason}: {count}" for reason, count in self.exclusion_reasons.items()), count=len(excluded.issues))
        if excluded.categories:
            names = [group.category.name for group in excluded.categories[:3]]
            if self.skipped_categories > len(names):
                names.append(f"and {self.skipped_categories - len(names)} more")
            self.status("WARNING", f"Categories excluded from export: {self.skipped_categories}.",
                        "All components were excluded from " + ", ".join(names) + ".",
                        count=self.skipped_categories)
    def interrupted_diagnostics(self, fatal: tuple[ValidationIssue, ...], excluded: Exclusions) -> None:
        self.fatal_issues = fatal
        self.exclusions(excluded)
        self.validation_issues = len(fatal) + len(excluded.issues)

    def finish(self, code: int, stats: dict[str, str | int], *, offline: bool, published: bool,
               snapshot: str | None = None) -> None:
        self._end_stage()
        if code and self.current:
            for stage in self.stages[self.stages.index(self.current) + 1:]:
                self._heading(stage, skipped=True)
                self.status("SKIP", "Previous stage failed.")
        stream = sys.stderr if code else sys.stdout
        self._emit("", stream)
        self._title("Synchronization summary", stream)
        action = {"sync": "Synchronization", "inspect": "Inspection", "validate": "Validation"}[self.command]
        message = action + (" failed." if code else " completed successfully.")
        if code and published:
            message = "Synchronization failed after database publication."
        level = "ERROR" if code else "OK"
        if not code and (self.skipped or self.authentication_attempts > 1):
            level = "WARNING"
            message = f"{action} completed with warnings."
        self._status(level, message, (), stream)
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
        auth_retries = max(0, self.authentication_attempts - 1)
        result = ("FAILED AFTER PUBLICATION" if published else "FAILED") if code else (
            "SUCCESS WITH WARNINGS" if self.warnings else "SUCCESS"
        )
        if self.command != "inspect" or self.failure or self.fatal_issues:
            self.log.section("COMPONENT VALIDATION REPORT",
                             component_lines(self._excluded, self.fatal_issues, self.failure, self.log.format))
        if self.command != "inspect":
            self.log.section("EXCLUDED CATEGORIES", category_lines(self._excluded, self.log.format))
        saved = self.log.finish(code, self._summary(
            result, stats, snapshot, published=published, auth_retries=auth_retries, elapsed=elapsed,
        ))
        self._log_warning()
        if (self._excluded.issues or self.fatal_issues) and saved:
            self._status("INFO", "See log file for component details.", (), stream)
        elif (self._excluded.issues or self.fatal_issues) and not saved:
            issue = (self.fatal_issues or self._excluded.issues)[0]
            self.status("WARNING", "Complete component details could not be logged.", issue.describe())
        if self.authentication_attempts or self.http_retries:
            stats.update({"Authentication retries": auth_retries, "HTTP retries": self.http_retries})
        stats.update({"Warnings": self.warnings, "Errors": self.errors, "Elapsed time": f"{elapsed:.1f} s"})
        width = max(map(len, stats)) + 3
        self._emit("", stream)
        for key, value in stats.items():
            self._emit(self.clean(f"    {key + ':':<{width}}{value}"), stream)
        if self.log.path:
            suffix = "" if saved else " (incomplete)"
            self._emit("\n" + self.clean(f"    Log: {self.log.path}{suffix}"), stream)
        self.secrets = ()


    def _summary(self, result: str, stats: dict[str, str | int], snapshot: str | None, *,
                 published: bool, auth_retries: int, elapsed: float) -> Iterator[str]:
        fmt = self.log.format
        yield from fmt.fields((Field("Result", result), Field("Database publication", snapshot)))
        if self.failure:
            yield from fmt.field(Field("Failure", " ".join(item for item in self.failure if item)))

        affected = self._excluded.part_pks | {issue.part.pk for issue in self.fatal_issues}
        validation_ran = bool(affected) or self.skipped is not None
        tables = stats.get("Database tables")
        sections = (
            ("Components", (
                Field("Retrieved", self.retrieved),
                Field("Eligible", stats.get("Exportable components")),
                Field("Exported", stats.get("Exported components") if published else None),
                Field("Excluded", self.skipped),
            )),
            ("Database", (
                Field("Tables created" if published else "Tables validated", tables
                      if published or (self.command == "validate" and tables) else None),
                Field("Categories excluded", self.skipped_categories if self.skipped is not None else None),
                Field("Database size", stats.get("Database size") if published else None),
            )),
            ("Validation", (
                Field("Affected components", len(affected) if validation_ran else None),
                Field("Total issues", self.validation_issues if validation_ran else None),
            )),
            ("Authentication", (
                Field("Attempts", self.authentication_attempts or None),
                Field("Retries", auth_retries if self.authentication_attempts else None),
            )),
            ("Execution", (
                Field("HTTP retries", self.http_retries),
                Field("Warnings", self.warnings),
                Field("Errors", self.errors),
                Field("Elapsed time", f"{elapsed:.1f} s"),
            )),
        )
        for section, fields in sections:
            if all(field.value is None for field in fields):
                continue
            yield ""
            yield from fmt.heading(section, major=False)
            yield from fmt.fields(fields)
            if section == "Validation" and self.exclusion_reasons:
                yield ""
                yield " " * INDENT + "Exclusion reasons"
                yield from fmt.fields(
                    (Field(reason, count) for reason, count in sorted(self.exclusion_reasons.items())),
                    INDENT,
                )
