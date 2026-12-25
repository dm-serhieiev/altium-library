"""Group component and category issues before rendering them with the shared layout."""

from collections import defaultdict
from collections.abc import Iterator
from itertools import groupby

from .log_format import Field, INDENT, MINOR_RULE, LogFormat
from .models import Exclusions, ValidationIssue


_REFERENCE_HEADINGS = {
    "Invalid model references": "Malformed {parameter} reference",
    "Ambiguous Altium parameters": "Ambiguous {parameter} assignments",
    "Missing library files": "{parameter} library not found",
    "Missing symbols": "{parameter} not found in library",
    "Missing footprints": "{parameter} not found in library",
    "Model name case mismatches": "{parameter} model name case mismatch",
    "Library parsing failures": "{parameter} library could not be indexed",
    "Library path errors": "{parameter} library path error",
    "Conflicting model references": "Conflicting {parameter} references",
}
_ASSIGNMENT_HEADINGS = {
    "empty": "Empty {parameter} reference",
    "missing-template": "Missing {parameter} parameter template",
    "missing-assignment": "Missing {parameter} assignment",
}


def _issue_lines(issue: ValidationIssue, number: int, fmt: LogFormat) -> Iterator[str]:
    parameter = issue.parameter
    template = _ASSIGNMENT_HEADINGS.get(issue.assignment_problem or "") or _REFERENCE_HEADINGS.get(issue.kind)
    if template and parameter:
        heading = template.format(parameter=parameter)
    else:
        heading = f"{issue.kind} ({parameter})" if parameter else issue.kind
    indent = INDENT * 3
    yield from fmt.text(f"Issue {number}: {heading}", indent, right=indent)
    indent += INDENT
    if issue.sensitive:
        yield from fmt.text("Sensitive parameter details withheld.", indent, right=indent)
        return

    value = issue.value if issue.value and issue.value.strip() else None
    expected_model = issue.requested_model
    if value and expected_model and value.count(":") == 1 and value.split(":")[1] == expected_model:
        expected_model = None

    needs_format = issue.kind in {"Missing Altium parameters", "Invalid model references"}
    reason = issue.report_reason or issue.reason
    suggestion = issue.suggestion
    if issue.kind in {"Missing Altium parameters", "Missing library files", "Missing footprints",
                      "Missing symbols", "Model name case mismatches", "Ambiguous Altium parameters"}:
        reason = None
    if needs_format or issue.kind in {"Missing footprints", "Missing symbols", "Model name case mismatches"}:
        suggestion = None
    if issue.kind == "Ambiguous Altium parameters":
        suggestion = "Keep one assignment for this parameter in InvenTree."

    yield from fmt.fields((
        Field("Assigned value", value, "literal"),
        Field("Library file", issue.expected_path),
        Field("Expected model", expected_model, "literal"),
        Field("Required format", "Library:Model" if needs_format else None, "literal"),
        *(Field("Canonical name", name, "literal") for name in issue.canonical_names),
        Field("Template units", issue.template_units or None, "literal"),
        Field("Reason", reason),
        Field("Recommended action", suggestion),
    ), indent, right=indent, alignment="local")


def component_lines(
    excluded: Exclusions, fatal: tuple[ValidationIssue, ...], failure: tuple[str, ...], fmt: LogFormat,
) -> Iterator[str]:
    grouped: dict[tuple[str, int], list[tuple[ValidationIssue, bool]]] = defaultdict(list)
    for issues, blocking in ((excluded.issues, False), (fatal, True)):
        for issue in issues:
            grouped[issue.category_path, issue.part.pk].append((issue, blocking))

    if failure:
        yield from fmt.heading("General failure", major=False)
        for text in failure:
            if text:
                yield from fmt.field(Field("Reason", text), INDENT)
        yield ""
    if not grouped:
        yield "No component validation issues recorded."
        return

    def order(key: tuple[str, int]) -> tuple[str, str, str, str, int]:
        path, pk = key
        ipn = grouped[key][0][0].part.ipn or ""
        return path.casefold(), path, ipn.casefold(), ipn, pk

    for category_index, (path, keys) in enumerate(
        groupby(sorted(grouped, key=order), key=lambda key: key[0])
    ):
        if category_index:
            yield ""
        category_rule = fmt.separator("-", INDENT)
        yield category_rule
        yield from fmt.text(f"CATEGORY: {path.rsplit(' / ', 1)[-1]}", INDENT, right=INDENT)
        yield from fmt.category_path(path, INDENT)
        yield category_rule
        yield ""
        indent = INDENT * 2
        for index, key in enumerate(keys):
            if index:
                yield fmt.separator(".", indent)
                yield ""
            issues = grouped[key]
            yield from fmt.fields((
                Field("Component", issues[0][0].part.ipn or "<missing>", "literal"),
                Field("Part PK", key[1]),
                Field("Status", "FATAL" if any(blocking for _, blocking in issues) else "EXCLUDED"),
                Field("Issues", len(issues)),
            ), indent, right=indent, alignment="local")
            for number, (issue, _) in enumerate(issues, 1):
                yield ""
                yield from _issue_lines(issue, number, fmt)
            yield ""


def category_lines(excluded: Exclusions, fmt: LogFormat) -> Iterator[str]:
    if not excluded.categories:
        yield "No categories excluded."
    for index, entry in enumerate(sorted(
        excluded.categories, key=lambda item: (item.path.casefold(), item.path, item.category.pk),
    )):
        if index:
            yield MINOR_RULE
        yield from fmt.fields((
            Field("Category", entry.category.name, "literal"),
            Field("Category path", entry.path, "category"),
            Field("Category PK", entry.category.pk),
            Field("Source components", entry.source_count),
            Field("Eligible components", 0),
            Field("Excluded components", entry.source_count),
            Field("Reason", "All components in this category were excluded. No table was created."),
        ))
        yield ""
