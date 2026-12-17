"""Read-only inspection of Windows ODBC registrations in both registry views."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import ntpath
import os
from pathlib import Path, PureWindowsPath
import platform
import sys

from .errors import SetupError

DEFAULT_DRIVER = "SQLite3 ODBC Driver"
AMD64 = 0x8664


class DriverUnavailable(SetupError):
    """The requested x64 registration is absent."""


def require_windows_x64() -> None:
    if (sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8
            or platform.machine().casefold() not in {"amd64", "x86_64"}):
        raise SetupError("64-bit Windows is required. Run the Windows x64 setup-odbc.exe "
                         "(or use 64-bit Python 3.11+ for source execution).")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    native_machine = getattr(kernel, "IsWow64Process2", None)
    if native_machine is not None:
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        native_machine.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT), ctypes.POINTER(wintypes.USHORT)]
        native_machine.restype = wintypes.BOOL
        process, host = wintypes.USHORT(), wintypes.USHORT()
        if not native_machine(kernel.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(host)):
            raise SetupError(f"Cannot determine Windows architecture (Windows error {ctypes.get_last_error()}).")
        if host.value != AMD64:
            raise SetupError("Native Windows x64 is required. The bundled driver does not support this host architecture.")


def registry_values(hive: str, path: str, bits: int, *, text_only: bool = True) -> dict[str, str] | None:
    """None means the key is absent, never a failed inspection. Keys casefolded."""
    import winreg

    root = winreg.HKEY_CURRENT_USER if hive == "User" else winreg.HKEY_LOCAL_MACHINE
    view = winreg.KEY_WOW64_64KEY if bits == 64 else winreg.KEY_WOW64_32KEY
    try:
        key = winreg.OpenKey(root, path, 0, winreg.KEY_READ | view)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SetupError("Cannot inspect Windows ODBC registration. Check registry read permissions.") from exc
    try:
        with key:
            result = {}
            for i in range(winreg.QueryInfoKey(key)[1]):
                name, value, kind = winreg.EnumValue(key, i)
                if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
                    if not text_only:
                        continue  # Driver metadata includes a DWORD UsageCount.
                    raise SetupError("Conflicting ODBC registration: non-text setting. Inspect ODBC Data Sources.")
                if "\0" in value:
                    raise SetupError("Conflicting ODBC registration: embedded null in a setting.")
                if kind == winreg.REG_EXPAND_SZ and text_only:
                    # Installer profile writes use REG_SZ. Do not silently lose
                    # an original DSN value's type/expansion semantics on rollback.
                    raise SetupError("Conflicting ODBC registration: expandable setting. Inspect ODBC Data Sources.")
                result[name.casefold()] = os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value
            return result
    except OSError as exc:
        raise SetupError("Cannot inspect Windows ODBC settings. Check registry read permissions.") from exc


@dataclass(frozen=True)
class Driver:
    name: str
    bits: int
    dll: str


def installed_drivers() -> list[Driver]:
    result = []
    base = r"SOFTWARE\ODBC\ODBCINST.INI"
    for bits in (64, 32):
        names = registry_values("System", base + r"\ODBC Drivers", bits) or {}
        default_key = DEFAULT_DRIVER.casefold()
        if bits == 64 and names.get(default_key, "").casefold() != "installed":
            if default_key in names or registry_values("System", base + "\\" + DEFAULT_DRIVER, bits, text_only=False) is not None:
                raise SetupError("Incomplete 64-bit SQLite3 ODBC Driver registration. Inspect ODBC Data Sources.")
        for name, installed in names.items():
            if "sqlite" not in name or installed.casefold() != "installed":
                continue
            attrs = registry_values("System", base + "\\" + name, bits, text_only=False)
            if attrs is None:
                raise SetupError(f"Incomplete SQLite driver registration ({bits}-bit). Inspect ODBC Data Sources.")
            # Registry lookup is case-insensitive; preserve the public default spelling.
            display = DEFAULT_DRIVER if name == DEFAULT_DRIVER.casefold() else name
            result.append(Driver(display, bits, attrs.get("driver", "")))
    return result


def _compatible_dll(driver: Driver) -> bool:
    return ntpath.basename(driver.dll).casefold() == "sqlite3odbc.dll" and PureWindowsPath(driver.dll).is_absolute()


def select_driver(name: str, drivers: list[Driver]) -> Driver:
    if not name.strip() or "sqlite" not in name.casefold() or any(c in name for c in "*?[];\0\r\n"):
        raise SetupError("Driver name must be the exact installed name of a compatible SQLite3 ODBC driver, without wildcards.")
    selected = [d for d in drivers if d.bits == 64 and d.name.casefold() == name.casefold()]
    if not selected:
        raise DriverUnavailable(f"Required 64-bit driver '{name}' is unavailable.")
    if len(selected) != 1:
        raise SetupError(f"Conflicting 64-bit registrations for '{name}'. Inspect ODBC Data Sources.")
    driver = selected[0]
    if not _compatible_dll(driver):
        raise SetupError(f"Selected driver '{name}' is not the supported SQLite3 ODBC implementation (sqlite3odbc.dll).")
    return driver


def select_for_setup(alias: str | None, drivers: list[Driver]) -> Driver:
    try:
        return select_driver(DEFAULT_DRIVER if alias is None else alias, drivers)
    except DriverUnavailable:
        if alias is not None:
            raise
        aliases = [driver for driver in drivers if driver.bits == 64 and _compatible_dll(driver)]
        if len(aliases) > 1:
            raise SetupError("Multiple compatible SQLite3 x64 aliases are registered. Select one with --driver-name.") from None
        if not aliases:
            raise
        return select_driver(aliases[0].name, drivers)


def verify_driver_file(driver: Driver) -> None:
    """Confirm the registered path contains an AMD64 DLL without loading it."""
    try:
        with Path(driver.dll).open("rb") as stream:
            header = stream.read(64)
            if len(header) == 64 and header[:2] == b"MZ":
                stream.seek(int.from_bytes(header[60:64], "little"))
                pe = stream.read(24)
                if (len(pe) == 24 and pe[:4] == b"PE\0\0"
                        and int.from_bytes(pe[4:6], "little") == AMD64
                        and int.from_bytes(pe[22:24], "little") & 0x2000):
                    return
    except OSError as exc:
        raise SetupError(f"Cannot read the DLL registered for '{driver.name}'. Inspect the 64-bit ODBC driver registration.") from exc
    raise SetupError(f"The DLL registered for '{driver.name}' is not an x64 Windows DLL. Inspect ODBC Data Sources.")
