"""Console status messages with per-stream Windows color detection."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes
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


class Reporter:
    RULE = "-" * 50
    COLORS = {"INFO": 36, "OK": 32, "SKIP": 90, "WARNING": 33, "ERROR": 31}

    def __init__(self, *, no_color: bool = False, verbose: bool = False):
        self.color = not no_color and "NO_COLOR" not in os.environ
        self.verbose = verbose

    def header(self) -> None:
        print(f"Altium Library - ODBC Setup\n{self.RULE}\n", flush=True)

    def status(self, level: str, message: str, *details: str) -> None:
        stream = sys.stderr if level == "ERROR" else sys.stdout
        with _ansi(stream, self.color) as color:
            prefix = f"[{level}]"
            if color:
                prefix = f"\x1b[{self.COLORS[level]}m{prefix}\x1b[0m"
            lines = [f"{prefix} {message}", *(f"  {line}" for line in details)]
            print("\n".join(lines), file=stream, flush=True)

    def finish(self, message: str, *, success: bool) -> None:
        print(f"\n{self.RULE}", file=sys.stdout if success else sys.stderr, flush=True)
        self.status("OK" if success else "ERROR", message)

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
