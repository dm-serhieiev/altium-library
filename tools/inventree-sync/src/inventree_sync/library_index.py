"""Read Altium model names and cache indexes for a single export."""

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from pathlib import Path
from threading import Lock
from types import MappingProxyType

import pyaltiumlib
from pyaltiumlib.datatypes import ParameterCollection

from .models import ModelKind
from .validate import ExportValidationError


class LibraryParsingError(ExportValidationError):
    """A library could not be read or its enumeration could not be verified."""


@dataclass(frozen=True, slots=True)
class ModelIndex:
    path: Path
    names: frozenset[str]
    names_by_case: Mapping[str, tuple[str, ...]]

    def case_matches(self, name: str) -> tuple[str, ...]:
        return self.names_by_case.get(name.casefold(), ())


# The pinned reader emits loading diagnostics through this logger hierarchy.
# Serialize the scoped handler changes when callers prepare exports concurrently.
_PARSER_LOG_LOCK = Lock()


class _ParserDiagnostics(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: dict[str, None] = {}
        self.problem: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()[:240]
        if len(self.messages) < 8:
            self.messages[f"{record.levelname} {record.name}: {message}"] = None
        # Unknown drawing records can leave a partial drawing while the model
        # catalog is complete. Structural or unclassified warnings fail closed.
        drawing_warning = (
            record.levelno == logging.WARNING
            and record.name in {"pyaltiumlib.schlib.symbol", "pyaltiumlib.pcblib.footprint"}
            and message.startswith(("Found unsupported RecordID=", "Found unsupported RecordType="))
        )
        if not drawing_warning and self.problem is None:
            self.problem = message


def _verified_names(library, kind: ModelKind) -> frozenset[str]:
    expected_type, header_marker = (
        ("Schematic", "Schematic Library Editor Binary File")
        if kind == "symbol" else ("PCB", "Binary Library File")
    )
    if library.LibType != expected_type or header_marker not in library.LibHeader:
        raise ValueError(f"Unsupported {kind} library header")

    names = library.list_parts()
    count = library.ComponentCount
    if type(count) is not int or count < 0 or not isinstance(names, list) or len(names) != count:
        raise ValueError("Incomplete model enumeration (declared count does not match the name list)")
    if any(not isinstance(name, str) or not name.strip() or "\ufffd" in name for name in names):
        raise ValueError("Model enumeration contains an empty or undecodable name")
    unique = frozenset(names)
    if len(unique) != count:
        raise ValueError("Model enumeration contains duplicate names")

    # Cross-check the catalog against the OLE directory without parsing
    # geometry. PCB footprints have a top-level Parameters stream alongside
    # Data. This excludes auxiliary storages such as FileVersionInfo.
    model_stream = "data" if kind == "symbol" else "parameters"
    storage_count = sum(
        len(entry) == 2 and entry[1].casefold() == model_stream
        and (kind == "symbol" or entry[0].casefold() != "library")
        for entry in library.OleObj.listdir()
    )
    if storage_count != count:
        raise ValueError(f"Inconsistent model enumeration ({count} names, {storage_count} model storages)")
    if count == 0:
        # 0.8.1 defaults a missing SchLib count to zero and accepts a short
        # PCB count field. Require an explicit zero before trusting an empty list.
        if kind == "symbol":
            empty = library._FileHeader.get("compcount") in ("0", 0)
        else:
            with library.OleObj.openstream("Library/Data") as stream:
                ParameterCollection.from_block(stream)
                empty = stream.read(4) == bytes(4)
        if not empty:
            raise ValueError("Empty catalog has no explicit zero model count")
    if library.OleObj.parsing_issues:
        issue_type, issue = library.OleObj.parsing_issues[0]
        raise ValueError(f"OLE container reported {issue_type.__name__}: {str(issue)[:240]}")
    return unique


def _read_index(path: Path, filename: Path, kind: ModelKind, note: Callable[[str], None]) -> ModelIndex:
    diagnostics = _ParserDiagnostics()
    logger = logging.getLogger("pyaltiumlib")
    try:
        with _PARSER_LOG_LOCK:
            old_level, old_propagate = logger.level, logger.propagate
            logger.addHandler(diagnostics)
            logger.setLevel(logging.WARNING)
            logger.propagate = False
            try:
                # Owning the read-only stream also closes it if parsing fails.
                # The original filename selects the parser for linked files.
                with path.open("rb") as stream:
                    library = pyaltiumlib.read(str(filename), stream)
                    names = _verified_names(library, kind)
                    if diagnostics.problem is not None:
                        raise ValueError(f"Unreliable model index: {diagnostics.problem}")
            finally:
                logger.removeHandler(diagnostics)
                logger.setLevel(old_level)
                logger.propagate = old_propagate
    except Exception as exc:
        raise LibraryParsingError(f"{path}: {type(exc).__name__}: {str(exc)[:240]}") from None
    finally:
        for message in diagnostics.messages:
            note(f'Altium parser diagnostic for "{path}": {message}')
    by_case = defaultdict(list)
    for name in sorted(names):
        by_case[name.casefold()].append(name)
    note(f'Indexed {len(names)} {kind} models in "{path}"')
    return ModelIndex(path, names, MappingProxyType({key: tuple(values) for key, values in by_case.items()}))


class LibraryIndexes:
    """Load only referenced files, keyed by model kind and resolved path."""

    def __init__(self, note: Callable[[str], None] | None = None) -> None:
        self._indexes: dict[tuple[ModelKind, Path], ModelIndex | str] = {}
        self._note = note if note is not None else lambda message: None

    def get(self, filename: Path, kind: ModelKind) -> ModelIndex:
        try:
            path = filename.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise LibraryParsingError(f"{filename}: cannot resolve library for indexing: {exc}") from None
        key = kind, path
        if key not in self._indexes:
            try:
                self._indexes[key] = _read_index(path, filename, kind, self._note)
            except LibraryParsingError as exc:
                # Cache the detail without retaining the parser traceback.
                self._indexes[key] = str(exc)
        record = self._indexes[key]
        if isinstance(record, str):
            raise LibraryParsingError(record)
        return record

    def counts(self, kind: ModelKind) -> tuple[int, int]:
        indexes = [index for (file_kind, _), index in self._indexes.items()
                   if file_kind == kind and isinstance(index, ModelIndex)]
        return len(indexes), sum(len(index.names) for index in indexes)
