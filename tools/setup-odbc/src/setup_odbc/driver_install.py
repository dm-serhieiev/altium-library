"""Verify the fixed upstream installer and elevate only its process."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes
from hashlib import file_digest
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory
from typing import BinaryIO, Iterator

from .errors import SetupError
from .windows_files import open_read_guard

INSTALLER_NAME = "sqliteodbc_w64.exe"
INSTALLER_SHA256 = "a4804e4f54f42c721df1323c5fcac101a8c7a577e7f20979227324ceab572d51"


def installer_path() -> Path:
    root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
    return root / "vendor" / INSTALLER_NAME


def _verify(stream: BinaryIO) -> None:
    if file_digest(stream, "sha256").hexdigest() != INSTALLER_SHA256:
        raise SetupError("Bundled installer SHA-256 mismatch. Get a fresh copy of setup-odbc from the repository.")


def verify_installer(path: Path) -> None:
    """Build-time check using the same digest pinned in the application."""
    with path.open("rb") as stream:
        _verify(stream)


@contextmanager
def verified_installer() -> Iterator[Path]:
    """Isolate the elevated EXE and hold its verified bytes through execution."""
    source = installer_path()
    with TemporaryDirectory(prefix="altium-odbc-") as directory:
        target = Path(directory).resolve() / INSTALLER_NAME
        try:
            copyfile(source, target)
            guard = open_read_guard(target)
        except FileNotFoundError as exc:
            raise SetupError("Bundled SQLite ODBC installer is missing. Restore the official setup-odbc executable "
                             "or rebuild with the vendor installer.") from exc
        except OSError as exc:
            raise SetupError("Cannot prepare the bundled SQLite ODBC installer. Check temporary directory permissions.") from exc
        with guard:
            try:
                _verify(guard)
            except OSError as exc:
                raise SetupError("Cannot read the bundled installer for SHA-256 verification.") from exc
            yield target


class ShellExecuteInfo(c.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", c.c_int),
        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", c.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _launch_error(code: int) -> SetupError:
    if code == 1223:
        return SetupError("Driver installation was cancelled (Windows error 1223).\n"
                          "Administrator approval was not granted.\n"
                          "Retry and approve the UAC prompt or ask an administrator for help.")
    if code in {5, 740, 1314, 1326}:
        return SetupError(f"Windows denied driver installer elevation (error {code}). "
                          "Ask an administrator with valid credentials or check local elevation policy.")
    return SetupError(f"Cannot launch the bundled driver installer (Windows error {code}). "
                      "Check Windows application policy and temporary file permissions.")


def run_elevated_installer(path: Path) -> None:
    shell = c.WinDLL("shell32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [c.POINTER(ShellExecuteInfo)]
    shell.ShellExecuteExW.restype = wintypes.BOOL
    kernel.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    kernel.GetSystemDirectoryW.restype = wintypes.UINT
    kernel.SetDllDirectoryW.argtypes = [wintypes.LPCWSTR]
    kernel.SetDllDirectoryW.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, c.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    system = c.create_unicode_buffer(32768)
    length = kernel.GetSystemDirectoryW(system, len(system))
    if not 0 < length < len(system):
        raise SetupError(f"Cannot locate the Windows system directory (Windows error {c.get_last_error()}).")
    info = ShellExecuteInfo(cbSize=c.sizeof(ShellExecuteInfo),
                            fMask=0x40 | 0x100 | 0x400,  # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI
                            lpVerb="runas", lpFile=str(path), lpParameters="/S",
                            lpDirectory=system.value, nShow=0)  # SW_HIDE
    if getattr(sys, "frozen", False) and not kernel.SetDllDirectoryW(None):
        raise SetupError(f"Cannot restore the system DLL search path (Windows error {c.get_last_error()}).")
    # The packaged Python modules are loaded already. Keep the system DLL search
    # path for the elevated installer and the subsequent system ODBC calls.
    try:
        if not shell.ShellExecuteExW(c.byref(info)):
            raise _launch_error(c.get_last_error())
        if not info.hProcess:
            raise SetupError("Windows did not return a driver installer process handle. Check ODBC Data Sources before retrying.")
        if kernel.WaitForSingleObject(info.hProcess, 0xFFFFFFFF) != 0:
            raise SetupError(f"Cannot wait for the driver installer (Windows error {c.get_last_error()}). "
                             "Check whether installation is still running before retrying.")
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(info.hProcess, c.byref(exit_code)):
            raise SetupError(f"Cannot read the driver installer exit code (Windows error {c.get_last_error()}).")
        if exit_code.value:
            raise SetupError(f"Driver installer exited with code {exit_code.value}. "
                             "Check Windows installation policy or ask an administrator to review the failure.")
    finally:
        if info.hProcess:
            kernel.CloseHandle(info.hProcess)
