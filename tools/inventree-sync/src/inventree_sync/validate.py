"""Logical export validation; no SQL types, storage limits or database access."""

import re
from typing import Mapping

from .models import (
    ColumnDefinition, Exclusions, ModelKind, ModelRef, Parameter, ParameterTemplate,
    Part, TECHNICAL_COLUMNS, ValidationIssue,
)


class ExportValidationError(ValueError):
    """The complete logical export cannot be prepared from the supplied data."""


class ComponentErrors(ExportValidationError):
    """Fatal issues and any independently collected Altium exclusions."""

    def __init__(self, issues: list[ValidationIssue], total: int, exclusions: Exclusions = Exclusions()):
        self.fatal_issues = tuple(issues)
        self.exclusions = exclusions
        self.issues = self.fatal_issues + exclusions.issues
        self.total = total
        self.affected = frozenset(issue.part.pk for issue in self.issues)
        reasons = [issue.describe() for issue in self.issues]
        if len(exclusions.part_pks) == total:
            reasons.insert(0, "No eligible components remain in the selected scope.")
        super().__init__("\n".join(reasons))


class SchemaError(ExportValidationError):
    """An export column or an internal parameter reference is invalid."""


class ModelReferenceError(ExportValidationError):
    """An Altium model reference violates the library naming contract."""

    def __init__(self, reason: str, *, context: str | None = None):
        self.reason = reason
        super().__init__(f"{context}: {reason}" if context else reason)


def validate_part_pk(pk: int, context: str) -> None:
    if type(pk) is not int or pk <= 0:
        raise ExportValidationError(f"{context}: Part.pk must be a positive integer")


def validate_column_name(name: str) -> None:
    """Preserve readable names; SQL punctuation and reserved words are quoted."""
    if (
        not isinstance(name, str) or not name or not name.strip()
        or name[0].isspace()
        or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in name)
    ):
        raise SchemaError(f"Invalid output column name {name!r}; expected nonempty text without leading whitespace or controls")


def validate_columns(columns: tuple[ColumnDefinition, ...], context: str) -> None:
    for _, message, _ in column_problems(columns, context):
        raise SchemaError(message)


def column_problems(columns: tuple[ColumnDefinition, ...], context: str):
    """Return source template IDs and full and report descriptions for each invalid column."""
    seen: dict[str, ColumnDefinition] = {}
    for column in columns:
        source = f"template pk={column.template_pk}" if column.template_pk is not None else "technical column"
        try:
            validate_column_name(column.name)
        except SchemaError as exc:
            yield (column.template_pk,), f"{context}, {source}: {exc}", str(exc)
            continue
        key = column.name.casefold()
        if key in seen:
            previous = seen[key]
            origin = f"template pk={previous.template_pk}" if previous.template_pk is not None else "technical column"
            yield (column.template_pk, previous.template_pk), (
                f"{context}: column {column.name!r} ({source}) conflicts with "
                f"{previous.name!r} ({origin})"
            ), f"Column {column.name!r} conflicts with {previous.name!r}" + (
                " (technical field)." if previous.template_pk is None else " (another template)."
            )
        seen[key] = column


def validate_parameter_references(
    part: Part, parameters: Mapping[int, Parameter],
    templates: Mapping[int, ParameterTemplate], context: str,
) -> None:
    """Check every source reference, including those on Parts later excluded."""
    for template_pk, parameter in parameters.items():
        source = f"{context}, parameter pk={parameter.pk} template pk={parameter.template_pk}"
        if parameter.part_pk != part.pk:
            raise SchemaError(f"{source}: belongs to Part pk={parameter.part_pk}, expected Part pk={part.pk}")
        if template_pk != parameter.template_pk:
            raise SchemaError(f"{source}: parameter index key {template_pk} does not match template reference")
        template = templates.get(template_pk)
        if template is None:
            raise SchemaError(f"{source}: referenced ParameterTemplate is missing")
        if template.pk != template_pk:
            raise SchemaError(f"{source}: template index resolves to different pk={template.pk}")
        if parameter.data is not None and not isinstance(parameter.data, str):
            raise SchemaError(f"{source} name={template.name!r}: data must be str or None")


def validate_model_uniqueness(
    ref: ModelRef, context: str,
    seen: dict[tuple[ModelKind, str], tuple[ModelRef, str]],
) -> None:
    """Register exported references, keeping symbol and footprint namespaces apart."""
    key = (ref.kind, ref.model_name.casefold())
    previous = seen.get(key)
    if previous is not None:
        other, other_context = previous
        if other.library_filename.casefold() != ref.library_filename.casefold():
            raise ExportValidationError(
                f"{context}: {ref.kind} model {ref.model_name!r} in {ref.library_filename!r} "
                f"conflicts with {other.library_filename!r} referenced by {other_context}"
            )
    else:
        seen[key] = (ref, context)


def validate_row(
    row: Mapping[str, str | None], columns: tuple[ColumnDefinition, ...], context: str,
) -> None:
    if tuple(row) != tuple(column.name for column in columns):
        raise ExportValidationError(f"{context}: row columns do not match the ordered table schema")
    for name, value in row.items():
        if value is not None and not isinstance(value, str):
            raise ExportValidationError(f"{context}: column {name!r} must contain str or None")
    for column in TECHNICAL_COLUMNS:
        value = row[column.name]
        if value is None or not value.strip():
            raise ExportValidationError(f"{context}: required technical column {column.name!r} is empty")
    if re.fullmatch(r"[1-9][0-9]*", row["InvenTree PK"]) is None:
        raise ExportValidationError(f"{context}: InvenTree PK must be a positive integer in canonical decimal text")
