"""Discover logical columns from actual Part parameters, never category defaults."""

from typing import Mapping

from .categories import CategoryError, validate_export_names
from .models import ColumnDefinition, Part, TableSchema, TECHNICAL_COLUMNS, ValidationIssue
from .retrieval import PreparedDataset
from .validate import SchemaError, column_problems, validate_parameter_references, validate_part_pk


EXCLUDED_EXPORT_PARAMETERS = frozenset({
    "KiCad Symbol", "KiCad Footprint", "Altium Symbol", "Altium Footprint",
})


def build_table_schemas(dataset: PreparedDataset) -> tuple[TableSchema, ...]:
    """Build schemas in category PK order using the already validated 1B groups.

    Validate index consistency at this public boundary so manually assembled
    datasets cannot silently lose Parts or parameter assignments.
    """
    category_pks = validate_source_groups(dataset)
    try:
        validate_export_names(dataset.tree, category_pks)
    except CategoryError as exc:
        raise SchemaError(str(exc)) from None
    return schemas_for_groups(dataset, dataset.groups)


def validate_source_groups(dataset: PreparedDataset) -> list[int]:
    """Check the original indexes and every reference before filtering any Part."""
    category_pks = sorted(pk for pk, parts in dataset.groups.items() if parts)
    if not category_pks:
        raise SchemaError("Selected scope contains no exported Parts in leaf categories")
    seen_parts: set[int] = set()
    for category_pk in category_pks:
        try:
            if not dataset.tree.is_leaf(category_pk):
                raise CategoryError(f"{dataset.tree.describe(category_pk)}: export candidate is not a leaf")
        except CategoryError as exc:
            raise SchemaError(str(exc)) from None
        context = dataset.tree.describe(category_pk)
        if category_pk not in dataset.scope_category_pks:
            raise SchemaError(f"{context}: outside selected scope")
        for part in dataset.groups[category_pk]:
            source = f"{context}, Part pk={part.pk} IPN={part.ipn!r}"
            validate_part_pk(part.pk, source)
            if part.pk in seen_parts:
                raise SchemaError(f"{source}: duplicate Part in export groups")
            if part.category_pk != category_pk or dataset.parts.get(part.pk) != part:
                raise SchemaError(f"{source}: group does not match the Part index/category")
            if part.pk not in dataset.parameters:
                raise SchemaError(f"{source}: missing Part parameter index (use an empty mapping for no parameters)")
            seen_parts.add(part.pk)
            validate_parameter_references(part, dataset.parameters[part.pk], dataset.templates, source)
    if seen_parts != set(dataset.parts):
        raise SchemaError(f"Parts absent from export groups: {sorted(set(dataset.parts) - seen_parts)}")
    if set(dataset.parameters) != seen_parts:
        raise SchemaError(f"Parameter indexes for unknown/unexported Parts: {sorted(set(dataset.parameters) - seen_parts)}")
    return category_pks


def schemas_for_groups(
    dataset: PreparedDataset, groups: Mapping[int, tuple[Part, ...]],
    issues: list[ValidationIssue] | None = None,
) -> tuple[TableSchema, ...]:
    """Use only the selected Parts for the parameter union and column conflicts."""
    schemas = []
    for category_pk, parts in sorted(groups.items()):
        if not parts:
            continue
        category = dataset.tree.categories[category_pk]
        context = dataset.tree.describe(category_pk)
        template_pks = {pk for part in parts for pk in dataset.parameters[part.pk]}
        columns = TECHNICAL_COLUMNS + tuple(
            ColumnDefinition(dataset.templates[pk].name, pk) for pk in sorted(template_pks)
            if dataset.templates[pk].name not in EXCLUDED_EXPORT_PARAMETERS
        )
        for affected, message, reason in column_problems(columns, context):
            if issues is None:
                raise SchemaError(message)
            for part in parts:
                for pk in affected:
                    if pk in dataset.parameters[part.pk]:
                        issues.append(ValidationIssue(
                            part, dataset.tree.full_path(category_pk), "Invalid or conflicting columns",
                            message, dataset.templates[pk].name, template_pks=tuple(
                                item for item in affected if item is not None
                            ), report_reason=reason,
                        ))
                        break
        schemas.append(TableSchema(category_pk, category.name, dataset.tree.full_path(category_pk), columns))
    return tuple(schemas)
