"""Stage layout and status messages with per-stream Windows color detection."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes
from enum import Enum
import os
import sys
from typing import Iterator, TextIO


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
    SYSTEM = "Checking system compatibility"
    DATABASE = "Locating and validating database"
    DRIVER = "Checking SQLite ODBC driver"
    DSN = "Configuring User DSN"
    CONNECTION = "Testing ODBC connection"


class Reporter:
    RULE = "-" * 60
    STAGES = tuple(Stage)
    INDENT = " " * 4
    STATUS_WIDTH = 9
    GAP = " " * 2
    COLORS = {"INFO": 36, "OK": 32, "SKIP": 90, "WARNING": 33, "ERROR": 31}

    def __init__(self, *, no_color: bool = False, verbose: bool = False):
        self.color = not no_color and "NO_COLOR" not in os.environ
        self.verbose = verbose
        self._stage_number = 0

    def header(self) -> None:
        print(f"Altium Library - ODBC Setup\n{self.RULE}", flush=True)

    @staticmethod
    def _colored(text: str, code: int, enabled: bool) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if enabled else text

    def stage(self, stage: Stage) -> None:
        self._stage_number = self.STAGES.index(stage) + 1
        heading = f"[{self._stage_number}/{len(self.STAGES)}] {stage.value}"
        with _ansi(sys.stdout, self.color) as color:
            print("\n" + self._colored(heading, self.COLORS["INFO"], color), flush=True)

    def skip_remaining(self) -> None:
        for stage in self.STAGES[self._stage_number:]:
            self.stage(stage)
            self.status("SKIP", "Previous stage failed.")

    def status(self, level: str, message: str, *details: str) -> None:
        self._status(level, message, details, indent=self.INDENT, width=self.STATUS_WIDTH, gap=self.GAP)

    def _status(self, level: str, message: str, details: tuple[str, ...], *,
                indent: str, width: int, gap: str) -> None:
        stream = sys.stderr if level == "ERROR" else sys.stdout
        prefix = f"[{level}]"
        space = indent + " " * max(width, len(prefix)) + gap
        first, *continuation = message.split("\n")
        for detail in details:
            continuation.extend(detail.split("\n"))
        with _ansi(stream, self.color) as color:
            colored = self._colored(prefix, self.COLORS[level], color)
            padding = " " * max(0, width - len(prefix))
            lines = [f"{indent}{colored}{padding}{gap}{first}", *(f"{space}{line}" for line in continuation)]
            print("\n".join(lines), file=stream, flush=True)

    def finish(self, message: str, *details: str, success: bool) -> None:
        print(f"\n{self.RULE}", file=sys.stdout if success else sys.stderr, flush=True)
        self._status("OK" if success else "ERROR", message, details, indent="", width=0, gap=" ")

    def diagnostic(self, error: BaseException) -> None:
        # Exception types and numeric codes are safe. Raw driver/registry text is not.
        if not self.verbose:
            return
        cause = error
        details = []
        while cause is not None:
            code = getattr(cause, "winerror", None)
            details.append(type(cause).__name__ + (f" (Windows error {code})" if isinstance(code, int) else ""))
            cause = cause.__cause__
        self.status("INFO", "Diagnostic exception chain", " -> ".join(details))
