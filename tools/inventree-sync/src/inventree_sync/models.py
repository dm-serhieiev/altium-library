"""Minimal immutable models, independent of transport field names."""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal, Mapping


@dataclass(frozen=True, slots=True)
class Category:
    pk: int
    name: str
    parent_pk: int | None


@dataclass(frozen=True, slots=True)
class Part:
    pk: int
    ipn: str | None
    category_pk: int | None


@dataclass(frozen=True, slots=True)
class ParameterTemplate:
    pk: int
    name: str
    # None means metadata was not supplied by a diagnostic endpoint.
    # The primary nested adapter requires a textual units field (possibly "").
    units: str | None = None


@dataclass(frozen=True, slots=True)
class Parameter:
    pk: int
    part_pk: int
    template_pk: int
    data: str | None


@dataclass(frozen=True, slots=True)
class PartWithParameters:
    """One normalized response item; templates are shared when building a dataset."""

    part: Part
    parameters: tuple[Parameter, ...]
    templates: tuple[ParameterTemplate, ...]

    @property
    def pk(self) -> int:
        """Let the existing paginator detect repeated Part primary keys."""
        return self.part.pk


ModelKind = Literal["symbol", "footprint"]


@dataclass(frozen=True, slots=True)
class ModelRef:
    kind: ModelKind
    library_filename: str
    model_name: str


@dataclass(frozen=True, slots=True)
class ColumnDefinition:
    name: str
    template_pk: int | None  # None identifies a generated technical column.


TECHNICAL_COLUMNS = tuple(ColumnDefinition(name, None) for name in (
    "IPN", "Library Ref", "Library Path", "Footprint Ref", "Footprint Path", "InvenTree PK",
))


@dataclass(frozen=True, slots=True)
class TableSchema:
    category_pk: int
    name: str
    category_path: str
    columns: tuple[ColumnDefinition, ...]


@dataclass(frozen=True, slots=True)
class PreparedTable:
    category_pk: int
    name: str
    category_path: str
    columns: tuple[ColumnDefinition, ...]
    rows: tuple[Mapping[str, str | None], ...]


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    part: Part
    category_path: str
    kind: str
    reason: str
    parameter: str | None = None
    value: str | None = None
    suggestion: str | None = None
    expected_path: Path | None = None
    requested_model: str | None = None
    canonical_names: tuple[str, ...] = ()
    technical_details: str | None = None
    template_pks: tuple[int, ...] = ()
    parameter_pks: tuple[int, ...] = ()
    template_units: str | None = None
    assignment_problem: Literal["missing-template", "missing-assignment", "empty"] | None = None
    report_reason: str | None = None

    @property
    def sensitive(self) -> bool:
        return bool(self.parameter and re.search(
            r"passw(or)?d|token|secret|cookie|authorization|api[ _-]?key", self.parameter, re.IGNORECASE,
        ))

    def describe(self) -> str:
        source = (f"Part pk={self.part.pk} IPN={self.part.ipn!r}, category pk={self.part.category_pk} "
                  f"path={self.category_path!r}")
        if self.parameter:
            source += f", parameter={self.parameter!r}"
        if self.sensitive:
            return f"{source}: sensitive parameter details withheld"
        if self.value is not None:
            source += f", value={self.value!r}"
        if self.expected_path is not None:
            source += f", expected library file={self.expected_path}"
        reason = f"{self.reason} ({self.technical_details})" if self.technical_details else self.reason
        return f"{source}: {reason}"


@dataclass(frozen=True, slots=True)
class ExcludedCategory:
    category: Category
    path: str
    source_count: int


@dataclass(frozen=True, slots=True)
class Exclusions:
    """Each issue points to a Part. A Part may have more than one issue."""

    issues: tuple[ValidationIssue, ...] = ()
    categories: tuple[ExcludedCategory, ...] = ()

    @property
    def part_pks(self) -> frozenset[int]:
        return frozenset(issue.part.pk for issue in self.issues)


@dataclass(frozen=True, slots=True)
class PreparedTables:
    tables: tuple[PreparedTable, ...]
    exclusions: Exclusions = Exclusions()
