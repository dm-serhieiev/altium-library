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
from .api import APIError, AuthenticationError, CredentialRejected, validate_basic, validate_basic_username
from .categories import CategoryError
from .config import (
    Config, ConfigError, InvenTreeSettings, check_token, configuration_directory, load_config, require_export_settings,
)
from .reporting import Reporter, Stage, interactive
from .retrieval import DatasetError, PreparedDataset, retrieve_dataset
from .sqlite import DatabaseError, Publication, validate_sqlite_tables, write_sqlite_database
from .library_index import LibraryIndexes
from .log_format import Field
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


_AUTH_ATTEMPTS = 3


def _credentials(
    settings: InvenTreeSettings, report: Reporter, username: str | None, *, replacement: bool,
) -> tuple[HTTPBasicAuth | None, str | None]:
    can_prompt = interactive()
    env_token = os.environ.get(settings.token_env) if settings.auth == "token" and not replacement else None
    while True:
        try:
            if settings.auth == "token":
                if env_token is None and not can_prompt:
                    raise ConfigError(f"Set the {settings.token_env} environment variable for non-interactive token authentication.")
                value = env_token if env_token is not None else _hidden("    API token: ")
                report.remember_secret(value)
                return None, check_token(value)
            default = f" [{report.clean(username)}]" if username is not None else ""
            entered = input(f"    Username{default}:  ")
            name = username if entered == "" and username is not None else entered
            validate_basic_username(name)
            password = _hidden("    Password:  ")
            report.remember_secret(password)
            auth = HTTPBasicAuth(name, password)
            validate_basic(auth)
            report.remember_secret(base64.b64encode(f"{name}:{password}".encode("latin-1")).decode("ascii"))
            return auth, None
        except ConfigError as exc:
            if not can_prompt:
                raise
            report.status("WARNING", str(exc))
            env_token = None
        except KeyboardInterrupt:
            raise ConfigError("Credential input cancelled.") from None
        except (EOFError, OSError, getpass.GetPassWarning):
            raise ConfigError("Secure interactive credential input is unavailable. Run from an interactive console.") from None


def _retrieve(config: Config, report: Reporter, *, for_export: bool) -> PreparedDataset:
    username = None
    for attempt in range(1, _AUTH_ATTEMPTS + 1):
        auth, token = _credentials(config.inventree, report, username, replacement=attempt > 1)
        if auth is not None:
            username = auth.username
        report.authentication_attempts = attempt
        try:
            # Each call creates and closes a separate HTTP session.
            return retrieve_dataset(config, auth=auth, token=token, events=report, for_export=for_export)
        except CredentialRejected as exc:
            if not exc.initial or not interactive():
                raise
            if attempt == 1:
                report.connected()
            report.status("WARNING", f"Authentication attempt {attempt}/{_AUTH_ATTEMPTS} failed.",
                          exc.reason, f"HTTP {exc.status}.")
            if attempt == _AUTH_ATTEMPTS:
                raise AuthenticationError("Maximum authentication attempts reached.") from None
    raise AssertionError("Credential loop exhausted unexpectedly")


def _validation_report(report: Reporter, exc: ComponentErrors) -> None:
    report.status("INFO", f"{exc.total} components processed.")
    report.exclusions(exc.exclusions)
    report.fatal_issues = exc.fatal_issues
    report.validation_issues = len(exc.issues)
    if not exc.fatal_issues:
        report.failure = ("No eligible components remain in the selected scope.",)
        report.status("ERROR", report.failure[0])
        return
    counts = Counter(issue.kind for issue in exc.fatal_issues)
    summary = {
        "Valid components": exc.total - len(exc.affected), "Invalid components": len(exc.affected),
        "Validation issues": len(exc.issues), **counts,
    }
    report.status("ERROR", "Component validation failed.", count=len(exc.fatal_issues),
                  fields=tuple(Field(key, value) for key, value in summary.items()))
    report.failure = ("Component validation failed.",)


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


def _failure(report: Reporter, exc: BaseException) -> int:
    if isinstance(exc, ComponentErrors):
        _validation_report(report, exc)
        return 2
    if isinstance(exc, KeyboardInterrupt):
        report.failure = ("Operation cancelled.",)
        report.status("ERROR", report.failure[0])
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
        report.failure = (f"Unexpected failure. {report.command} did not complete.",)
        report.status("ERROR", report.failure[0])
        return 1
    if report.current == Stage.CATEGORIES:
        label = f"Category retrieval failed. {label}"
    lines = str(exc).split("\n") if isinstance(exc, (ConfigError, APIError)) else [str(exc)]
    report.failure = (f"{label}: {lines[0]}", *lines[1:])
    report.status("ERROR", *report.failure)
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
    publication_uncertain = False
    try:
        report.stage(Stage.CONFIG)
        config = load_config(report.configuration)
        parsed = urlsplit(config.inventree.base_url)
        # Only display the origin, never a request or pagination URL.
        server = f"{parsed.scheme}://{parsed.netloc}/"
        report.session(server, config.inventree.auth, config.sync.output if config.sync else None)
        if args.command != "inspect":
            sync, libraries = require_export_settings(config)
            if args.command == "sync":
                destination = sync.output
        report.status("OK", "Configuration loaded and validated.")

        report.stage(Stage.CONNECT)
        report.server(server, config.inventree.auth)
        dataset = _retrieve(config, report, for_export=args.command != "inspect")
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
                prepared = prepare_tables(dataset, layout, progress=report.progress, library_indexes=libraries,
                                          interrupted=report.interrupted_diagnostics)
            finally:
                symbol_libraries, symbols = libraries.counts("symbol")
                footprint_libraries, footprints = libraries.counts("footprint")
                report.status("INFO", "Altium library indexing results.", fields=(
                    Field("Symbol libraries", symbol_libraries), Field("Footprint libraries", footprint_libraries),
                    Field("Symbols indexed", symbols), Field("Footprints indexed", footprints),
                ))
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
                report.status("OK", message, fields=(Field("Path", destination),))
    except (Exception, KeyboardInterrupt) as exc:
        publication_uncertain = isinstance(exc, KeyboardInterrupt) and report.current == Stage.PUBLISH and not publication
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
    offline = bool(code and destination and not publication and not publication_uncertain and _offline_snapshot(destination))
    snapshot = None
    if publication:
        snapshot = "Replaced previous snapshot" if publication.replaced else "Created snapshot"
    elif publication_uncertain:
        snapshot = "Interrupted during publication"
    elif destination:
        snapshot = "Previous snapshot preserved" if offline else "No replacement performed"
    report.session()
    report.finish(code, stats, offline=offline, published=publication is not None, snapshot=snapshot)
    return code
