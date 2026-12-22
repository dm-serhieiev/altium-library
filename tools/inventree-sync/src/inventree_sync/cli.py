"""Command orchestration, credential acquisition and exit status."""

import argparse
import base64
from collections import Counter
import getpass
import os
from pathlib import Path
from urllib.parse import urlsplit
import warnings

from requests.auth import HTTPBasicAuth

from .adapters import AdapterError
from .api import APIError
from .categories import CategoryError
from .config import (
    ConfigError, InvenTreeSettings, check_token, configuration_directory, load_config, require_export_settings,
)
from .reporting import Reporter, Stage, interactive
from .retrieval import DatasetError, retrieve_dataset
from .sqlite import DatabaseError, Publication, validate_sqlite_tables, write_sqlite_database
from .library_index import LibraryIndexes
from .transform import LibraryLayout, prepare_tables
from .validate import ComponentErrors, ExportValidationError


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse otherwise repeats unknown arguments (possibly credentials).
        super().error("Invalid arguments. See inventree-sync --help.")


def _hidden(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _credentials(settings: InvenTreeSettings, report: Reporter) -> tuple[HTTPBasicAuth | None, str | None]:
    try:
        if settings.auth == "token":
            value = os.environ.get(settings.token_env)
            if value is None:
                if not interactive():
                    raise ConfigError(f"Set the {settings.token_env} environment variable for non-interactive token authentication.")
                value = _hidden("    API token: ")
            token = check_token(value)
            report.secrets = (token, repr(token)[1:-1])
            return None, token
        username = input("    Username:  ")
        if not username.strip() or ":" in username:
            raise ConfigError("Username must be nonempty and must not contain a colon")
        password = _hidden("    Password:  ")
        if not password.strip():
            raise ConfigError("Password must not be blank")
        encoded = base64.b64encode(f"{username}:{password}".encode("latin-1")).decode("ascii")
        report.secrets = (encoded, password, repr(password)[1:-1])
        return HTTPBasicAuth(username, password), None
    except UnicodeError:
        raise ConfigError("Credentials cannot be encoded by Requests HTTPBasicAuth") from None
    except (EOFError, OSError, KeyboardInterrupt, getpass.GetPassWarning):
        raise ConfigError("Secure interactive credential input is unavailable or cancelled. Run from an interactive console.") from None


def _validation_report(report: Reporter, exc: ComponentErrors) -> None:
    report.status("INFO", f"{exc.total} components processed.")
    report.exclusions(exc.exclusions)
    report.validation_issues = len(exc.issues)
    if not exc.fatal_issues:
        report.status("ERROR", "No eligible components remain in the selected scope.")
        return
    counts = Counter(issue.kind for issue in exc.fatal_issues)
    summary = {
        "Valid components": exc.total - len(exc.affected), "Invalid components": len(exc.affected),
        "Validation issues": len(exc.issues), **counts,
    }
    width = max(map(len, summary)) + 3
    report.status("ERROR", "Component validation failed.",
                  *(f"{key + ':':<{width}}{value}" for key, value in summary.items()), count=len(exc.fatal_issues))
    for issue in exc.fatal_issues:
        report.validation_details(f"{issue.kind} | {issue.describe()} | {issue.suggestion or 'Correct the source record.'}")
    if report.log.stream:
        report.status("INFO", "See log file for component details.")
    else:
        report.status("WARNING", "Complete component details could not be logged.", exc.fatal_issues[0].describe())


def _offline_snapshot(path: Path) -> bool:
    # Never connect to, checkpoint or repair the destination after a failure.
    try:
        if not path.is_file() or path.stat().st_size < 100:
            return False
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                Path(str(path) + suffix).lstat()
                return False
            except FileNotFoundError:
                continue
        with path.open("rb") as stream:
            header = stream.read(100)
            if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
                return False
            page = int.from_bytes(header[16:18], "big")
            if page == 1:
                page = 65536
            length = os.fstat(stream.fileno()).st_size
            return (512 <= page <= 65536 and page & (page - 1) == 0 and
                    length >= page and length % page == 0 and header[18:20] == b"\x01\x01")
    except OSError:
        return False


def _failure(report: Reporter, exc: Exception) -> int:
    if isinstance(exc, ComponentErrors):
        _validation_report(report, exc)
        return 2
    if isinstance(exc, ConfigError):
        code, label = 2, "Configuration error"
    elif isinstance(exc, (APIError, AdapterError)):
        code, label = 3, "API error"
    elif isinstance(exc, (CategoryError, DatasetError, ExportValidationError)):
        code, label = 2, "Data validation error"
    elif isinstance(exc, DatabaseError):
        code, label = 4, "Database error"
    else:
        report.status("ERROR", f"Unexpected failure. {report.command} did not complete.")
        return 1
    lines = str(exc).split("\n") if isinstance(exc, (ConfigError, APIError)) else [str(exc)]
    report.status("ERROR", f"{label}: {lines[0]}", *lines[1:])
    return code


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="inventree-sync", allow_abbrev=False)
    parser.add_argument("command", nargs="?", choices=("sync", "validate", "inspect"), default="sync",
                        help="sync (default), validate in memory, or inspect source data")
    parser.add_argument("--verbose", action="store_true", help="show version, page and diagnostic information")
    parser.add_argument("--no-color", action="store_true", help="disable colored console output")
    args = parser.parse_args(argv)
    directory = configuration_directory()
    report = Reporter(args.command, directory, verbose=args.verbose, no_color=args.no_color)
    stats: dict[str, str | int] = {}
    destination: Path | None = None
    publication: Publication | None = None
    code = 0
    try:
        report.stage(Stage.CONFIG)
        source = directory / "config.toml"
        report.note(f"Configuration: {source}")
        config = load_config(source)
        if args.command != "inspect":
            sync, libraries = require_export_settings(config)
            if args.command == "sync":
                destination = sync.output
        if config.sync:
            report.note(f"Database: {config.sync.output}")
        report.status("OK", "Configuration loaded and validated.")

        report.stage(Stage.CATEGORIES)
        parsed = urlsplit(config.inventree.base_url)
        # A deployment path may be private. Never print a request or pagination URL.
        server = f"{parsed.scheme}://{parsed.netloc}" + ("/" if parsed.path else "")
        report.server(server, config.inventree.auth)
        auth, token = _credentials(config.inventree, report)
        dataset = retrieve_dataset(config, auth=auth, token=token, events=report, for_export=args.command != "inspect")
        report.retrieved = len(dataset.parts)
        report.status("OK", "Component data retrieved.", f"Components: {len(dataset.parts)}",
                      f"Populated leaf categories: {len(dataset.groups)}")
        if args.command == "inspect":
            report.status("INFO", "Nested parameter retrieval: used (parameters=true, template_detail)",
                          f"Part parameters: {sum(len(values) for values in dataset.parameters.values())}",
                          f"Distinct ParameterTemplates: {len(dataset.templates)}")
        else:
            report.stage(Stage.PREPARE)
            layout = LibraryLayout(sync.dblib, libraries.symbols, libraries.footprints)
            report.status("INFO", "Indexing referenced Altium libraries and validating model names.")
            libraries = LibraryIndexes(note=report.note)
            try:
                prepared = prepare_tables(dataset, layout, progress=report.progress, library_indexes=libraries)
            finally:
                symbol_libraries, symbols = libraries.counts("symbol")
                footprint_libraries, footprints = libraries.counts("footprint")
                report.status("INFO", "Altium library indexing results.",
                              f"{'Symbol libraries:':<23}{symbol_libraries}",
                              f"{'Footprint libraries:':<23}{footprint_libraries}",
                              f"{'Symbols indexed:':<23}{symbols}",
                              f"{'Footprints indexed:':<23}{footprints}")
            stats["Exportable components"] = sum(len(table.rows) for table in prepared.tables)
            report.exclusions(prepared.exclusions)
            report.status("OK", "Component identifiers validated.")
            report.status("OK", "Exact Altium model names verified for eligible components.")
            report.status("OK", "Component parameters processed.")
            unit = "table" if len(prepared.tables) == 1 else "tables"
            report.status("OK", f"{len(prepared.tables)} database {unit} prepared.")
            report.stage(Stage.GENERATE)
            if args.command == "validate":
                validate_sqlite_tables(prepared, events=report)
                stats["Database tables"] = len(prepared.tables)
                report.status("OK", "No database files modified.")
            else:
                publication = write_sqlite_database(prepared, sync.output, events=report)
                message = "Existing database replaced successfully." if publication.replaced else "New database created successfully."
                report.status("OK", message, f"Path: {destination}")
    except Exception as exc:
        if isinstance(exc, DatabaseError):
            publication = exc.publication
        if isinstance(exc, ComponentErrors):
            stats["Affected components"] = len(exc.affected)
            if len(exc.exclusions.part_pks) == exc.total:
                stats["Exportable components"] = 0
                stats["Database tables"] = 0
        if report.verbose:
            report.note(f"Diagnostic exception type: {type(exc).__name__}")
        code = _failure(report, exc)
    if destination and "Exportable components" in stats:
        stats["Exported components"] = stats.pop("Exportable components") if publication else 0
    if publication:
        stats["Database tables"] = len(prepared.tables)
        stats["Database size"] = f"{publication.size / 1_000_000:.2f} MB"
    offline = bool(code and destination and not publication and _offline_snapshot(destination))
    report.finish(code, stats, offline=offline, published=publication is not None)
    return code
