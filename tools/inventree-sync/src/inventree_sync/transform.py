"""Prepare immutable Altium tables and validate assigned models read-only."""

from dataclasses import dataclass
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from types import MappingProxyType
from typing import Callable, Container, Mapping

from .library_index import LibraryIndexes, LibraryParsingError, ModelIndex
from .models import (
    ExcludedCategory, Exclusions, ModelKind, ModelRef, Parameter, ParameterTemplate,
    Part, PreparedTable, PreparedTables, ValidationIssue,
)
from .retrieval import PreparedDataset
from .categories import ipn_issues, table_name_issues
from .schema import EXCLUDED_EXPORT_PARAMETERS, schemas_for_groups, validate_source_groups
from .validate import (
    ComponentErrors, ExportValidationError, ModelReferenceError,
    validate_model_uniqueness, validate_row,
)


# Suffix recognition only: these are not category schemas or conversion factors.
_SI_PREFIXES = frozenset("q r y z a f p n u µ μ m c d h k M G T P E Z Y R Q".split()) | {"da"}
_UNIT_BASES = {unit: unit for unit in ("V", "A", "F", "H", "W", "Hz", "s", "m", "g", "K", "°C", "%")}
_UNIT_BASES.update({"ohm": "ohm", "Ω": "ohm", "Ω": "ohm"})
_MAGNITUDE = re.compile(r"\s*[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)(?:[eE][+-]?[0-9]+)?")


def _prefixed_unit(suffix: str, bases: Container[str]) -> tuple[str, str] | None:
    for prefix in _SI_PREFIXES:
        if suffix.startswith(prefix):
            unit = suffix[len(prefix):].lstrip()
            if unit in bases:
                return prefix, unit
    return None


def _split_recognized_unit(suffix: str) -> tuple[str, str]:
    if suffix in _UNIT_BASES:
        return "", suffix
    return _prefixed_unit(suffix, _UNIT_BASES) or ("", suffix)


def format_parameter_value(data: str | None, units: str | None) -> str | None:
    """Join scalar text and compatible units without numeric conversion.

    Retain the magnitude, prefix, unit spelling and spaces inside custom
    units. Unitless text and whitespace-only optional values stay verbatim.
    """
    if data is None or data == "":
        return None
    if not units or not data.strip():
        return data
    if not isinstance(units, str) or not units.strip() or units != units.strip():
        raise ExportValidationError("configured units must be nonempty text without surrounding whitespace")
    magnitude = _MAGNITUDE.match(data)
    if magnitude is None:
        raise ExportValidationError("ambiguous value: expected a scalar magnitude with an optional unit suffix")
    suffix = data[magnitude.end():].strip()
    prefix, unit = _split_recognized_unit(suffix)
    metadata_prefix, metadata_unit = _split_recognized_unit(units)
    expected = _UNIT_BASES.get(metadata_unit)
    actual = _UNIT_BASES.get(unit)

    if suffix == units or (expected is not None and actual == expected):
        compact = prefix + unit
    elif suffix == "m":
        raise ExportValidationError("ambiguous suffix 'm': milli prefix or metre unit")
    elif not suffix or suffix in _SI_PREFIXES:
        compact = suffix + metadata_prefix + metadata_unit
    elif custom := _prefixed_unit(suffix, (units,)):
        compact = "".join(custom)
    elif actual is not None:
        raise ExportValidationError(f"conflicting physical unit suffix {suffix!r}")
    else:
        raise ExportValidationError(f"ambiguous or unsupported unit suffix {suffix!r}")
    trailing = data[len(data.rstrip()):]
    return magnitude.group() + compact + trailing


@dataclass(frozen=True, slots=True)
class LibraryLayout:
    """Absolute native paths, anchored by the caller (e.g. to a config directory).

    The target DbLib need not exist. Library files must exist when preparing
    tables. Library files are opened only for reading.
    """

    dblib_path: Path
    symbols_dir: Path
    footprints_dir: Path

    def __post_init__(self) -> None:
        for name in ("dblib_path", "symbols_dir", "footprints_dir"):
            value = getattr(self, name)
            if not isinstance(value, Path) or not value.is_absolute():
                raise ExportValidationError(f"LibraryLayout.{name}={value!r}: expected an absolute native Path; resolve it against an explicit base directory")


_REFERENCE_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_WINDOWS_FILENAME_INVALID = frozenset('<>:"/\\|?*')
_WINDOWS_DEVICE_NAME = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.IGNORECASE)


def parse_model_ref(value: str, kind: ModelKind) -> ModelRef:
    """Parse a Windows library basename and retain the model identifier exactly."""
    if kind not in ("symbol", "footprint"):
        raise ModelReferenceError(f"Unsupported model kind {kind!r}; expected symbol or footprint")
    context = f"invalid {kind} reference {value!r}"
    if not isinstance(value, str) or value.count(":") != 1:
        raise ModelReferenceError("expected '<library>:<model>' with exactly one colon", context=context)
    library, model = value.split(":")
    if _REFERENCE_CONTROLS.search(value):
        raise ModelReferenceError("control characters or invalid Unicode", context=context)
    if not model.strip():
        raise ModelReferenceError("model name is empty", context=context)
    if _WINDOWS_FILENAME_INVALID.intersection(library):
        raise ModelReferenceError("library must be a Windows file basename without a path", context=context)

    extension = ".SchLib" if kind == "symbol" else ".PcbLib"
    if "." in library:
        if not library.endswith(extension):
            raise ModelReferenceError(f"expected library extension {extension}", context=context)
        library = library[:-len(extension)]
    if not library.strip() or library in {".", ".."}:
        raise ModelReferenceError("library must have a nonempty file basename", context=context)
    # Windows reserves device names even when followed by spaces and an extension.
    if _WINDOWS_DEVICE_NAME.fullmatch(library.partition(".")[0].rstrip(" ")):
        raise ModelReferenceError("library uses a reserved Windows device name", context=context)
    return ModelRef(kind, library + extension, model)


class MissingLibraryError(ExportValidationError):
    """A referenced library is missing or is not a regular file."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"Missing library file: {path}")


def resolve_model_path(ref: ModelRef, layout: LibraryLayout) -> str:
    """Check the file and return its Windows path relative to DbLib."""
    return _library_paths(ref, layout)[1]


def _library_paths(ref: ModelRef, layout: LibraryLayout) -> tuple[Path, str]:
    directory = layout.symbols_dir if ref.kind == "symbol" else layout.footprints_dir
    library = directory / ref.library_filename
    try:
        # Preserve inspection errors even on Python versions where is_file()
        # maps access failures to False. Only confirmed absence is recoverable.
        exists = stat.S_ISREG(library.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        exists = False
    except OSError as exc:
        raise ExportValidationError(f"Cannot check library file {library}: {exc.strerror}") from None
    if not exists:
        raise MissingLibraryError(library)
    try:
        relative = os.path.relpath(library, start=layout.dblib_path.parent)
    except ValueError:
        raise ExportValidationError(f"Library {library} cannot be expressed relative to DbLib {layout.dblib_path} (different drives/shares)") from None
    return library, str(PureWindowsPath(*Path(relative).parts))


class _MissingAssignment(ExportValidationError):
    """A required assignment is absent or blank on an otherwise readable Part."""


def _required_ref(
    name: str, kind: ModelKind, templates: Mapping[int, ParameterTemplate], matches: list[Parameter],
) -> ModelRef:
    if not matches:
        available = sorted(pk for pk, template in templates.items() if template.name == name)
        if not available:
            raise _MissingAssignment(f"missing required ParameterTemplate {name!r}")
        raise _MissingAssignment(f"missing parameter assignment for {name!r}")
    if len(matches) != 1:
        raise ExportValidationError(f"ambiguous required ParameterTemplate name={name!r}")
    parameter = matches[0]
    if parameter.data is None or not parameter.data.strip():
        raise _MissingAssignment("Required model reference is empty.")
    return parse_model_ref(parameter.data, kind)


def _ordinary_values(
    part: Part, parameters: Mapping[int, Parameter], path: str,
    templates: Mapping[int, ParameterTemplate], issues: list[ValidationIssue],
) -> dict[str, str | None]:
    """Keep ordinary value checks independent of Altium eligibility."""
    values = {}
    for pk, parameter in parameters.items():
        template = templates[pk]
        if template.name in EXCLUDED_EXPORT_PARAMETERS:
            continue
        try:
            values[template.name] = format_parameter_value(parameter.data, template.units)
        except ExportValidationError as exc:
            issues.append(ValidationIssue(
                part, path, "Invalid parameter values",
                str(exc), template.name, parameter.data, "Check the scalar value and template units in InvenTree.",
                technical_details=(f"template pk={template.pk} name={template.name!r}, units={template.units!r}, "
                                   f"parameter pk={parameter.pk}"),
                template_pks=(template.pk,), parameter_pks=(parameter.pk,), template_units=template.units,
            ))
    return values


@dataclass(frozen=True, slots=True)
class _ResolvedModel:
    ref: ModelRef
    path: str
    value: str


@dataclass(frozen=True, slots=True)
class _IndexedLibrary:
    relative: str
    index: ModelIndex


class _ModelChecks:
    """Resolve both assignments independently. Register only complete pairs."""

    def __init__(self, layout: LibraryLayout, issues: list[ValidationIssue], libraries: LibraryIndexes):
        self.layout = layout
        self.issues = issues
        self.exclusions: list[ValidationIssue] = []
        self.libraries = libraries
        self.paths: dict[tuple[ModelKind, str], _IndexedLibrary | ExportValidationError] = {}
        self.seen: dict[tuple[ModelKind, str], tuple[ModelRef, str]] = {}
        self.users: dict[tuple[ModelKind, str], list[tuple[Part, str, str]]] = {}
        self.conflicts: dict[tuple[ModelKind, str], str] = {}

    def resolve(
        self, kind: ModelKind, part: Part, path: str, parameters: Mapping[int, Parameter],
        templates: Mapping[int, ParameterTemplate],
    ) -> _ResolvedModel | None:
        name = "Altium " + kind.title()
        matches = [p for pk, p in parameters.items() if templates[pk].name == name]
        value = matches[0].data if len(matches) == 1 else None
        template_pks = tuple(sorted(p.template_pk for p in matches))
        parameter_pks = tuple(sorted(p.pk for p in matches))
        details = None
        if len(matches) == 1:
            details = f"template pk={matches[0].template_pk}, parameter pk={matches[0].pk}"
        elif matches:
            details = (f"Template PKs: {sorted(p.template_pk for p in matches)}. "
                       f"Parameter PKs: {sorted(p.pk for p in matches)}.")
        else:
            available = sorted(pk for pk, template in templates.items() if template.name == name)
            template_pks = tuple(available)
            details = f"Available template PKs: {available}" if available else None
        try:
            ref = _required_ref(name, kind, templates, matches)
        except (_MissingAssignment, ModelReferenceError) as exc:
            problem = "Invalid model references" if isinstance(exc, ModelReferenceError) else "Missing Altium parameters"
            assignment_problem = None
            if isinstance(exc, _MissingAssignment):
                assignment_problem = "empty" if matches else (
                    "missing-assignment" if template_pks else "missing-template"
                )
            self.exclusions.append(ValidationIssue(
                part, path, problem, str(exc), name, value, f"Set one {name} assignment as Library:Model.",
                technical_details=details, template_pks=template_pks, parameter_pks=parameter_pks,
                assignment_problem=assignment_problem,
                report_reason=exc.reason if isinstance(exc, ModelReferenceError) else None,
            ))
            return None
        except ExportValidationError as exc:
            self.issues.append(ValidationIssue(part, path, "Ambiguous Altium parameters", str(exc), name,
                                               technical_details=details,
                                               template_pks=template_pks, parameter_pks=parameter_pks))
            return None

        assert value is not None
        key = (kind, ref.library_filename)
        filename = (self.layout.symbols_dir if kind == "symbol" else self.layout.footprints_dir) / ref.library_filename
        if key not in self.paths:
            try:
                filename, relative = _library_paths(ref, self.layout)
                self.paths[key] = _IndexedLibrary(relative, self.libraries.get(filename, kind))
            except ExportValidationError as exc:
                self.paths[key] = exc
        result = self.paths[key]
        if isinstance(result, MissingLibraryError):
            self.exclusions.append(ValidationIssue(
                part, path, "Missing library files", "Missing library file", name, value,
                "Check the library directory and the assigned library basename.", expected_path=result.path,
                requested_model=ref.model_name, technical_details=details, template_pks=template_pks, parameter_pks=parameter_pks,
            ))
            return None
        if isinstance(result, ExportValidationError):
            problem = "Library parsing failures" if isinstance(result, LibraryParsingError) else "Library path errors"
            self.issues.append(ValidationIssue(part, path, problem, str(result), name, value,
                                               expected_path=filename, requested_model=ref.model_name,
                                               technical_details=details,
                                               template_pks=template_pks, parameter_pks=parameter_pks))
            return None
        if ref.model_name not in result.index.names:
            candidates = result.index.case_matches(ref.model_name)
            if candidates:
                problem = "Model name case mismatches"
                reason = "Model name case mismatch. Use the exact canonical spelling."
            else:
                problem = f"Missing {kind}s"
                reason = f"The specified {kind} was not found in the assigned library."
            self.exclusions.append(ValidationIssue(
                part, path, problem, reason, name, value, "Check the exact model name in the assigned library.",
                expected_path=result.index.path, requested_model=ref.model_name, canonical_names=candidates,
                technical_details=details, template_pks=template_pks, parameter_pks=parameter_pks,
            ))
            return None
        return _ResolvedModel(ref, result.relative, value)

    def register(self, part: Part, path: str, model: _ResolvedModel) -> None:
        context = f"Part pk={part.pk} IPN={part.ipn!r}, category pk={part.category_pk} path={path!r}"
        key = (model.ref.kind, model.ref.model_name.casefold())
        self.users.setdefault(key, []).append((part, path, model.value))
        try:
            validate_model_uniqueness(model.ref, context, self.seen)
        except ExportValidationError as exc:
            self.conflicts[key] = str(exc)

    def report_conflicts(self) -> None:
        for key, reason in self.conflicts.items():
            for part, path, value in self.users[key]:
                self.issues.append(ValidationIssue(part, path, "Conflicting model references", reason,
                                                   "Altium " + key[0].title(), value))


def prepare_tables(
    dataset: PreparedDataset, layout: LibraryLayout, *,
    progress: Callable[[int, int], None] | None = None,
    library_indexes: LibraryIndexes | None = None,
    interrupted: Callable[[tuple[ValidationIssue, ...], Exclusions], None] | None = None,
) -> PreparedTables:
    """Return a verified selection or fail without exposing an incomplete result."""
    category_pks = validate_source_groups(dataset)
    issues = ipn_issues(dataset.tree, dataset.parts.values())
    checks = _ModelChecks(layout, issues, library_indexes or LibraryIndexes())
    eligible: dict[int, tuple[Part, ...]] = {}
    fields: dict[int, dict[str, str | None]] = {}
    processed = 0
    try:
        for pk in category_pks:
            path = dataset.tree.full_path(pk)
            parts = dataset.groups[pk]
            selected = []
            for part in sorted(parts, key=lambda item: item.pk):
                parameters = dataset.parameters[part.pk]
                symbol = checks.resolve("symbol", part, path, parameters, dataset.templates)
                footprint = checks.resolve("footprint", part, path, parameters, dataset.templates)
                values = _ordinary_values(part, parameters, path, dataset.templates, issues)
                if symbol and footprint:
                    checks.register(part, path, symbol)
                    checks.register(part, path, footprint)
                    selected.append(part)
                    fields[part.pk] = {
                        "IPN": part.ipn, "Library Ref": symbol.ref.model_name, "Library Path": symbol.path,
                        "Footprint Ref": footprint.ref.model_name, "Footprint Path": footprint.path,
                        "InvenTree PK": str(part.pk), **values,
                    }
                processed += 1
                if progress:
                    progress(processed, len(dataset.parts))
            if selected:
                eligible[pk] = tuple(selected)

        checks.report_conflicts()
        issues.extend(table_name_issues(dataset.tree, eligible))
        schemas = schemas_for_groups(dataset, eligible, issues)
    except (Exception, KeyboardInterrupt):
        if interrupted:
            interrupted(tuple(issues), Exclusions(tuple(checks.exclusions)))
        raise
    skipped = {issue.part.pk for issue in checks.exclusions}
    excluded_categories = tuple(
        ExcludedCategory(dataset.tree.categories[pk], dataset.tree.full_path(pk), len(dataset.groups[pk]))
        for pk in category_pks if pk not in eligible and all(part.pk in skipped for part in dataset.groups[pk])
    )
    exclusions = Exclusions(tuple(checks.exclusions), excluded_categories)
    if issues or not schemas:
        raise ComponentErrors(issues, processed, exclusions)
    if skipped.intersection(fields) or set(fields).union(skipped) != set(dataset.parts):
        raise ExportValidationError("Export selection does not account for every retrieved Part exactly once")

    tables: list[PreparedTable] = []
    for schema in schemas:
        rows = []
        for part in eligible[schema.category_pk]:
            values = fields.pop(part.pk)
            row = {column.name: values.get(column.name) for column in schema.columns}
            validate_row(row, schema.columns, f"Part pk={part.pk} IPN={part.ipn!r}, {schema.category_path}")
            rows.append(MappingProxyType(row))
        tables.append(PreparedTable(schema.category_pk, schema.name, schema.category_path, schema.columns, tuple(rows)))
    return PreparedTables(tuple(tables), exclusions)
