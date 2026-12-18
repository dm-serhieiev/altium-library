"""One private, timestamped log per invocation, independent of root logging."""

from datetime import datetime
import logging
from pathlib import Path
import re
import stat
from typing import TextIO

from . import __version__


_NAME = re.compile(r"inventree-sync_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(?:_\d+)?\.log")
_STAMP = rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\] inventree-sync "
_START = re.compile(_STAMP + rb"[0-9.]+ started \((?:sync|inspect|validate)\)\.")
_END = re.compile(_STAMP + rb"completed\. Exit code: [0-4]\.")


def _completed(path: Path) -> bool:
    # Both sentinels are application records. A crash, a live writer or an
    # unrelated file with a matching name alone never qualifies for deletion.
    with path.open("rb") as stream:
        if not _START.fullmatch(stream.readline(256).rstrip()):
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
    """Use logging's record format without global handlers or raw tracebacks."""

    def __init__(self, directory: Path, command: str):
        self.path: Path | None = None
        self.stream: TextIO | None = None
        self.warning: str | None = None
        self.formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        try:
            directory.mkdir(exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            suffix = 0
            while True:
                name = f"inventree-sync_{stamp}" + (f"_{suffix}" if suffix else "") + ".log"
                path = directory / name
                try:
                    self.stream = path.open("x", encoding="utf-8", errors="backslashreplace")
                    self.path = path
                    break
                except FileExistsError:
                    suffix += 1
            self.write("INFO", f"inventree-sync {__version__} started ({command}).")
        except OSError:
            self.warning = f"Cannot create a synchronization log in {directory}."

    def write(self, level: str, message: str) -> None:
        if not self.stream:
            return
        record = logging.LogRecord("inventree-sync", getattr(logging, level), "", 0, message, (), None)
        try:
            self.stream.write(self.formatter.format(record) + "\n")
            self.stream.flush()
        except (OSError, ValueError):
            self.warning = "Cannot write synchronization log. Log details may be incomplete."
            self._close()

    def _close(self) -> None:
        if self.stream:
            try:
                self.stream.close()
            except OSError:
                self.warning = "Cannot close synchronization log. Log details may be incomplete."
            self.stream = None

    def finish(self, code: int) -> None:
        if self.stream and self.path:
            self.write("INFO", f"inventree-sync completed. Exit code: {code}.")
            self._close()
            try:
                _retain(self.path.parent)
            except OSError:
                self.warning = "Cannot finish synchronization log retention."
