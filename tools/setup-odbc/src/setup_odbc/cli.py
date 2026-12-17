"""Configure and verify the fixed SQLite User DSN."""

import argparse

from .database import database_path, snapshot
from .driver_install import run_elevated_installer, verified_installer
from .drivers import (
    DEFAULT_DRIVER, Driver, DriverUnavailable, installed_drivers, require_windows_x64,
    select_driver, select_for_setup, verify_driver_file,
)
from .dsn import DSN_NAME, DsnStatus, configure, setup_lock
from .errors import SetupError
from .reporting import Reporter


def _ensure_driver(alias: str | None, check_only: bool, report: Reporter) -> Driver:
    report.status("INFO", "Checking SQLite3 ODBC Driver...")
    drivers = installed_drivers()
    if report.verbose:
        names = [f"{driver.name} ({driver.bits}-bit)" for driver in drivers]
        report.status("INFO", "Registered SQLite drivers", *(names or ["None found."]))
    try:
        selected = select_for_setup(alias, drivers)
    except DriverUnavailable as exc:
        if alias is not None:
            raise SetupError(f"{exc} Choose an installed alias or omit --driver-name to use standard setup.") from exc
        if check_only:
            raise SetupError(f"{exc} Run setup without --check-only to install it.") from exc
    else:
        verify_driver_file(selected)
        report.status("SKIP", "Compatible 64-bit driver is already installed.", selected.name)
        return selected

    # Recheck after taking a separate lock for driver installation. The DSN
    # transaction acquires its own lock later, under the original user token.
    with setup_lock("DriverInstall", system_wide=True):
        try:
            selected = select_for_setup(None, installed_drivers())
        except DriverUnavailable:
            pass
        else:
            verify_driver_file(selected)
            report.status("SKIP", "Compatible 64-bit driver is already installed.", selected.name)
            return selected

        report.status("WARNING", "Required 64-bit driver is not installed.")
        report.status("INFO", "Verifying bundled installer...")
        with verified_installer() as installer:
            report.status("OK", "Installer integrity verified.")
            report.status("INFO", "Installing SQLite3 ODBC Driver...", "Administrator approval is required.")
            run_elevated_installer(installer)
        report.status("INFO", "Verifying the installed 64-bit driver...")
        try:
            selected = select_driver(DEFAULT_DRIVER, installed_drivers())
            verify_driver_file(selected)
        except SetupError as exc:
            raise SetupError(f"Installer finished, but the required driver could not be verified. {exc} "
                             "Check ODBC Data Sources (64-bit).") from exc
        report.status("OK", "Driver installed and verified.", selected.name)
        return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="setup-odbc", description="Configure the AltiumComponents SQLite User DSN.")
    parser.add_argument("--check-only", action="store_true", help="Verify without installing a driver or changing DSN settings")
    parser.add_argument("--driver-name", help="Select an exact compatible installed SQLite3 x64 driver name")
    parser.add_argument("--verbose", action="store_true", help="Show registered SQLite drivers and technical error details")
    parser.add_argument("--no-color", action="store_true", help="Disable colored status prefixes")
    args = parser.parse_args(argv)
    report = Reporter(no_color=args.no_color, verbose=args.verbose)
    report.header()
    dsn_started = False
    try:
        report.status("INFO", "Checking system compatibility...")
        require_windows_x64()
        report.status("OK", "Windows x64 detected.")
        report.status("INFO", "Locating and validating component database...")
        path = database_path()
        with snapshot(path):
            report.status("OK", "SQLite snapshot validated.", str(path))
            selected = _ensure_driver(args.driver_name, args.check_only, report)
            report.status("INFO", "Checking User DSN..." if args.check_only else "Configuring User DSN...",
                          f"{DSN_NAME} (User, 64-bit)")
            dsn_started = not args.check_only
            status = configure(DSN_NAME, selected, path, check_only=args.check_only,
                               before_verify=lambda: report.status("INFO", "Testing read-only ODBC connection..."))
        if status == DsnStatus.UNCHANGED:
            report.status("SKIP", f"{DSN_NAME} is already configured correctly.")
        else:
            report.status("OK", f"{DSN_NAME} {'created' if status == DsnStatus.CREATED else 'updated'}.")
        report.status("OK", "Read-only database connection verified.")
        report.finish("Setup completed successfully.", success=True)
        return 0
    except (SetupError, KeyboardInterrupt, OSError) as exc:
        if isinstance(exc, SetupError):
            message = str(exc)
        elif isinstance(exc, KeyboardInterrupt):
            message = "ODBC setup interrupted."
        else:
            code = getattr(exc, "winerror", None)
            message = "A Windows or file operation failed."
            if code is not None:
                message = f"A Windows operation failed (error {code}). Check file and system permissions."
        report.status("ERROR", message)
        report.diagnostic(exc)
    except Exception as exc:
        # Never print raw unexpected exceptions, registry values or driver text.
        report.status("ERROR", "Unexpected ODBC setup failure. Retry with --verbose for diagnostics.")
        report.diagnostic(exc)
    suffix = " Inspect the User DSN before retrying." if dsn_started else " User DSN was not modified."
    report.finish("Setup failed." + suffix, success=False)
    return 1
