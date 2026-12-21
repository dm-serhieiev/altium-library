from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from inventree_sync.models import ModelRef, Parameter, ParameterTemplate, Part
from inventree_sync.transform import LibraryLayout, format_parameter_value, parse_model_ref, prepare_tables, resolve_model_path
from inventree_sync.validate import ComponentErrors, ExportValidationError, ModelReferenceError


@pytest.mark.parametrize("value,kind,filename,model", [
    ("Passives:Resistor", "symbol", "Passives.SchLib", "Resistor"),
    ("Passives.SchLib:Resistor", "symbol", "Passives.SchLib", "Resistor"),
    ("Resistors:RES_0603_H0.55", "footprint", "Resistors.PcbLib", "RES_0603_H0.55"),
    ("Resistors.PcbLib:RES_0603_H0.55", "footprint", "Resistors.PcbLib", "RES_0603_H0.55"),
    ("Analog:OpAmp_Dual", "symbol", "Analog.SchLib", "OpAmp_Dual"),
    ("Connectors:Connector_USB_C", "symbol", "Connectors.SchLib", "Connector_USB_C"),
    ("Transistors:Transistor_NMOS", "symbol", "Transistors.SchLib", "Transistor_NMOS"),
    ("Diodes:LED", "symbol", "Diodes.SchLib", "LED"),
    ("MCU:STM32H723VGT6", "symbol", "MCU.SchLib", "STM32H723VGT6"),
    ("QFN:QFN_32_5X5_P0.5_EP3.4", "footprint", "QFN.PcbLib", "QFN_32_5X5_P0.5_EP3.4"),
    ("SOIC:SOIC_8_3.9X4.9_P1.27", "footprint", "SOIC.PcbLib", "SOIC_8_3.9X4.9_P1.27"),
    ("Resistors:RES_AXIAL_DIN0207_P10.16", "footprint", "Resistors.PcbLib", "RES_AXIAL_DIN0207_P10.16"),
    ("Connectors_Molex:MOLEX_43045_0812", "footprint", "Connectors_Molex.PcbLib", "MOLEX_43045_0812"),
    ("Connectors_JST:JST_B4B_PH_K", "footprint", "Connectors_JST.PcbLib", "JST_B4B_PH_K"),
    ("Diodes:MiniMELF", "footprint", "Diodes.PcbLib", "MiniMELF"),
    ("Diodes:MicroMELF", "footprint", "Diodes.PcbLib", "MicroMELF"),
    ("Diodes:MELF", "footprint", "Diodes.PcbLib", "MELF"),
    ("Diodes:SOD-123", "footprint", "Diodes.PcbLib", "SOD-123"),
    ("Resistors:RES-0603", "footprint", "Resistors.PcbLib", "RES-0603"),
    ("Capacitors:CAP-0603_H0.50", "footprint", "Capacitors.PcbLib", "CAP-0603_H0.50"),
    ("Transistors:SOT-23-3", "footprint", "Transistors.PcbLib", "SOT-23-3"),
    ("IC:SOIC-8_3.9x4.9_P1.27", "footprint", "IC.PcbLib", "SOIC-8_3.9x4.9_P1.27"),
    ("Diodes.PcbLib:MiniMELF", "footprint", "Diodes.PcbLib", "MiniMELF"),
    ("diode-models:MiniMELF", "footprint", "diode-models.PcbLib", "MiniMELF"),
    ("passives:R", "symbol", "passives.SchLib", "R"),
    ("Passive-Parts:C", "symbol", "Passive-Parts.SchLib", "C"),
    ("Passive Parts:L", "symbol", "Passive Parts.SchLib", "L"),
    ("Passives:resistor", "symbol", "Passives.SchLib", "resistor"),
    ("passives.v2.SchLib:Resistor (dual)", "symbol", "passives.v2.SchLib", "Resistor (dual)"),
    ("2D моделі:Резистор", "symbol", "2D моделі.SchLib", "Резистор"),
    ("  Library : part  ", "symbol", "  Library .SchLib", " part  "),
    ("Resistors:res/0603", "footprint", "Resistors.PcbLib", "res/0603"),
])
def test_model_references(value, kind, filename, model):
    assert parse_model_ref(value, kind) == ModelRef(kind, filename, model)


@pytest.mark.parametrize("value,kind", [
    ("Resistor", "symbol"), (":Resistor", "symbol"), ("Passives:", "symbol"),
    ("Passives:Resistor:Extra", "symbol"), (r"C:\Libraries\Passives.SchLib:Resistor", "symbol"),
    ("../Passives:Resistor", "symbol"), (r"..\Passives:Resistor", "symbol"),
    ("/Passives:Resistor", "symbol"), ("Dir/Passives:Resistor", "symbol"),
    ("Passives.PcbLib:Resistor", "symbol"), ("Resistors.SchLib:RES_0603_H0.55", "footprint"),
    ("Passives.schlib:Resistor", "symbol"), ("Diodes.txt:MiniMELF", "footprint"),
    ("Diodes.PcbLib :MiniMELF", "footprint"), (".PcbLib:MiniMELF", "footprint"),
    ("...PcbLib:MiniMELF", "footprint"), ("  :MiniMELF", "footprint"),
    ("Diodes:   ", "footprint"), (".:MiniMELF", "footprint"), ("..:MiniMELF", "footprint"),
    (r"\\server\share\Diodes:MiniMELF", "footprint"),
    (r"\Diodes:MiniMELF", "footprint"), (r"C:Diodes:MiniMELF", "footprint"),
    ("bad|file:MiniMELF", "footprint"), ("bad<file>:MiniMELF", "footprint"),
    ('bad"file:MiniMELF', "footprint"), ("bad*file:MiniMELF", "footprint"),
    ("bad?file:MiniMELF", "footprint"), ("Diodes\t:MiniMELF", "footprint"),
    ("NUL:MiniMELF", "footprint"), ("com1.PcbLib:MiniMELF", "footprint"),
    ("LPT² .PcbLib:MiniMELF", "footprint"), ("AUX.extra.PcbLib:MiniMELF", "footprint"),
    ("Passives:Resistor\n", "symbol"), ("Passives:Resistor\x00", "symbol"),
    ("Passives:Resistor\x85", "symbol"),
    (None, "symbol"), ("", "footprint"), (" ", "symbol"), ("Passives:Resistor", "other"),
])
def test_invalid_model_references_are_not_repaired(value, kind):
    with pytest.raises(ModelReferenceError):
        parse_model_ref(value, kind)


def test_complete_rows_and_source_values(export_dataset, library_layout):
    result = prepare_tables(export_dataset, library_layout)
    assert len(result.tables) == 1
    table = result.tables[0]
    assert (table.category_pk, table.name, table.category_path) == (2, "Resistors", "Components / Resistors")
    first, second = table.rows
    assert dict(first) == {
        "IPN": "RES-10K-1%-0603",
        "Library Ref": "Resistor", "Library Path": r"..\symbols\Passives.SchLib",
        "Footprint Ref": "RES_0603_H0.55", "Footprint Path": r"..\footprints\Resistors.PcbLib",
        "InvenTree PK": "20", "Value": "10 kΩ", "Package": "0603", "Power Rating": None,
    }
    assert second["Package"] is None and second["Power Rating"] == "0.125W"
    assert second["Library Ref"] == "Resistor"
    assert second["Footprint Ref"] == "RES_0603_H0.55"
    assert not {"KiCad Symbol", "KiCad Footprint", "Altium Symbol", "Altium Footprint"} & set(first)
    assert tuple(first) == tuple(c.name for c in table.columns)


@pytest.mark.parametrize("value", ["0603", "1%", "1E3", "10 kΩ", "0.125", "=example", "  meaningful  ", " ", "1,25", "O'Brien", "x" * 10000, "", None])
def test_source_text_preserved(export_dataset, library_layout, value):
    parameters = {**export_dataset.parameters[20], 30: replace(export_dataset.parameters[20][30], data=value)}
    dataset = replace(export_dataset, parameters={**export_dataset.parameters, 20: parameters})
    assert prepare_tables(dataset, library_layout).tables[0].rows[0]["Value"] == (None if value == "" else value)


@pytest.mark.parametrize("data,units,expected", [
    ("10k", "ohm", "10kohm"), ("10k ohm", "ohm", "10kohm"),
    ("10 kΩ", "ohm", "10kΩ"), ("10 kΩ", "ohm", "10kΩ"),
    ("10 kohm", "Ω", "10kohm"), ("10kΩ", "ohm", "10kΩ"),
    ("4.7k", "ohm", "4.7kohm"), ("10M", "ohm", "10Mohm"),
    ("100n", "F", "100nF"), ("2.2u", "F", "2.2uF"), ("10u F", "F", "10uF"),
    ("100nF", "F", "100nF"), ("4.7µ", "F", "4.7µF"), ("4.7μF", "F", "4.7μF"),
    ("50", "V", "50V"), ("3.3 V", "V", "3.3V"), ("10mV", "V", "10mV"),
    ("10 V", "mV", "10V"), ("10 mm", "m", "10mm"), ("10 m", "m", "10m"),
    ("0.125", "W", "0.125W"), ("0.125 W", "W", "0.125W"), ("+.25", "W", "+.25W"),
    ("1", "%", "1%"), ("1 %", "%", "1%"), ("1%", "%", "1%"),
    ("2.2", "A", "2.2A"), ("125", "°C", "125°C"), ("25 °C", "°C", "25°C"),
    ("1 kHz", "Hz", "1kHz"), ("1 da Hz", "Hz", "1daHz"),
    ("01.2500", "V", "01.2500V"), ("1,25", "V", "1,25V"),
    ("1E3", "ohm", "1E3ohm"), ("-1.20e-3", "A", "-1.20e-3A"),
    (" 10 kΩ  ", "ohm", " 10kΩ  "), ("10 k  ", "ohm", "10kohm  "),
    ("10\tk\u00a0Ω", "ohm", "10kΩ"),
    ("5", "rpm", "5rpm"), ("10 rpm", "rpm", "10rpm"), ("10krpm", "rpm", "10krpm"),
    ("10 k rpm", "rpm", "10krpm"), ("10", "m/s", "10m/s"), ("10 m/s", "m/s", "10m/s"),
    ("2", "N m", "2N m"), ("2 N m", "N m", "2N m"), ("2 k N m", "N m", "2kN m"),
    ("0603", "", "0603"), ("2u2", None, "2u2"), ("SMD", None, "SMD"),
    (None, "ohm", None), ("", "ohm", None), (" \t ", "ohm", " \t "), (" \t ", "", " \t "),
])
def test_unit_formatting(data, units, expected):
    assert format_parameter_value(data, units) == expected


@pytest.mark.parametrize("data,units,reason", [
    ("10 V", "ohm", "conflicting"), ("100nF", "ohm", "conflicting"),
    ("1%", "W", "conflicting"), ("0.125 W", "F", "conflicting"),
    ("10m", "V", "ambiguous"), ("10 unknown", "V", "ambiguous"),
    ("100nf", "F", "ambiguous"), ("text W", "W", "ambiguous"),
    ("1-2 V", "V", "ambiguous"), ("10k ohm ohm", "ohm", "ambiguous"),
    ("10", " ", "configured units"), ("10", " V", "configured units"),
])
def test_conflicting_or_ambiguous_units_are_not_repaired(data, units, reason):
    with pytest.raises(ExportValidationError, match=reason):
        format_parameter_value(data, units)


@pytest.mark.parametrize("data,units,expected", [
    ("10k", "ohm", "10kohm"), ("10kΩ", "ohm", "10kΩ"),
    ("1,2500", "W", "1,2500W"), ("100n", "F", "100nF"),
    (None, "V", None), ("", "V", None), (" \t ", "V", " \t "),
])
def test_row_units_preserve_source_and_repeatability(export_dataset, library_layout, data, units, expected):
    parameters = {**export_dataset.parameters[20], 30: replace(export_dataset.parameters[20][30], data=data)}
    templates = {**export_dataset.templates, 30: replace(export_dataset.templates[30], units=units)}
    # Both rows use this template; the second remains a valid unitless scalar.
    other = {**export_dataset.parameters[21], 30: replace(export_dataset.parameters[21][30], data="1")}
    dataset = replace(export_dataset, templates=templates, parameters={20: parameters, 21: other})
    before = repr(dataset)
    result = prepare_tables(dataset, library_layout)
    assert result.tables[0].rows[0]["Value"] == expected
    assert repr(dataset) == before
    assert dataset.parameters[20][30].data == data
    assert prepare_tables(dataset, library_layout) == result


def test_formatting_failure_is_contextual_and_returns_no_partial_tables(export_dataset, library_layout):
    parameters = {**export_dataset.parameters[21], 35: replace(export_dataset.parameters[21][35], data="10 V")}
    dataset = replace(export_dataset, parameters={**export_dataset.parameters, 21: parameters})
    before = repr(dataset)
    result = None
    with pytest.raises(ExportValidationError) as error:
        result = prepare_tables(dataset, library_layout)
    assert all(text in str(error.value) for text in (
        "Part pk=21", "IPN='RES-1K-1%-0603'", "template pk=35",
        "name='Power Rating'", "value='10 V'", "units='W'", "conflicting",
    ))
    assert result is None and repr(dataset) == before
    assert not library_layout.dblib_path.exists()


@pytest.mark.parametrize("data", [None, "", "not:a:valid:altium:reference", "100nF"])
def test_kicad_values_and_cad_units_do_not_affect_export(export_dataset, library_layout, data):
    expected = prepare_tables(export_dataset, library_layout)
    parameters = {**export_dataset.parameters[20], **{
        pk: replace(export_dataset.parameters[20][pk], data=data) for pk in (12, 13)
    }}
    templates = {**export_dataset.templates, **{
        pk: replace(export_dataset.templates[pk], units="ohm") for pk in (10, 11, 12, 13)
    }}
    dataset = replace(export_dataset, templates=templates, parameters={**export_dataset.parameters, 20: parameters})
    assert prepare_tables(dataset, library_layout) == expected


def test_ambiguous_altium_assignments_fail_instead_of_overwriting(export_dataset, library_layout):
    templates = {**export_dataset.templates, 80: ParameterTemplate(80, "Altium Symbol", "")}
    parameters = {**export_dataset.parameters[20], 80: Parameter(180, 20, 80, "Passives:Resistor")}
    with pytest.raises(ExportValidationError, match="Part pk=20.*ambiguous.*Altium Symbol.*10, 80"):
        prepare_tables(replace(export_dataset, templates=templates, parameters={**export_dataset.parameters, 20: parameters}), library_layout)


def test_model_lookup_uses_each_parts_template_reference(export_dataset, library_layout):
    templates = {**export_dataset.templates, 80: ParameterTemplate(80, "Altium Symbol", "")}
    parameters = {pk: p for pk, p in export_dataset.parameters[21].items() if pk != 10}
    parameters[80] = replace(export_dataset.parameters[21][10], template_pk=80)
    dataset = replace(export_dataset, templates=templates, parameters={**export_dataset.parameters, 21: parameters})
    assert prepare_tables(dataset, library_layout) == prepare_tables(export_dataset, library_layout)


@pytest.mark.parametrize("template_pk", [10, 11])
@pytest.mark.parametrize("defect", ["no_template", "no_assignment", None, "", " \t ", "malformed"])
def test_required_parameters(export_dataset, library_layout, template_pk, defect):
    parameters = {pk: dict(values) for pk, values in export_dataset.parameters.items()}
    templates = dict(export_dataset.templates)
    if defect == "no_template":
        del templates[template_pk]
        for values in parameters.values():
            del values[template_pk]
    elif defect == "no_assignment":
        del parameters[20][template_pk]
    else:
        parameters[20][template_pk] = replace(parameters[20][template_pk], data=defect)
    dataset = replace(export_dataset, parameters=parameters, templates=templates)
    if defect == "no_template":
        with pytest.raises(ComponentErrors, match="No eligible components") as error:
            prepare_tables(dataset, library_layout)
        exclusions = error.value.exclusions
        assert exclusions.part_pks == {20, 21}
        assert len(exclusions.categories) == 1
    else:
        result = prepare_tables(dataset, library_layout)
        assert [row["InvenTree PK"] for row in result.tables[0].rows] == ["21"]
        exclusions = result.exclusions
        assert exclusions.part_pks == {20} and not exclusions.categories
    issue = exclusions.issues[0]
    assert issue.part == dataset.parts[20]
    assert issue.parameter == ("Altium Symbol" if template_pk == 10 else "Altium Footprint")
    assert issue.value == (None if defect in ("no_template", "no_assignment") else defect)


def test_mandatory_template_name_is_exact(export_dataset, library_layout):
    templates = {**export_dataset.templates, 10: replace(export_dataset.templates[10], name="altium symbol")}
    with pytest.raises(ExportValidationError, match="missing required ParameterTemplate 'Altium Symbol'"):
        prepare_tables(replace(export_dataset, templates=templates), library_layout)


@pytest.mark.parametrize("template_pk,filename", [(10, "Legacy.SchLib"), (11, "Legacy.PcbLib")])
def test_model_conflicts_across_parts_and_libraries(export_dataset, library_layout, template_pk, filename):
    directory = library_layout.symbols_dir if template_pk == 10 else library_layout.footprints_dir
    (directory / filename).write_bytes(b"dummy")
    original = export_dataset.parameters[21][template_pk]
    parameters = {**export_dataset.parameters[21], template_pk: replace(original, data="Legacy:" + original.data.split(":")[1])}
    with pytest.raises(ExportValidationError) as error:
        prepare_tables(replace(export_dataset, parameters={**export_dataset.parameters, 21: parameters}), library_layout)
    assert all(text in str(error.value) for text in ("conflicts", "Legacy", "Part pk=20", "Part pk=21"))


def test_deterministic_order_across_categories(export_dataset, library_layout):
    third = Part(15, "CON-EXAMPLE", 4)
    parts = {15: third, **dict(reversed(tuple(export_dataset.parts.items())))}
    parameters = {**export_dataset.parameters, 15: {pk: replace(p, pk=p.pk + 1000, part_pk=15) for pk, p in export_dataset.parameters[20].items()}}
    dataset = replace(export_dataset, parts=parts, parameters=parameters, groups={4: (third,), 2: tuple(reversed(export_dataset.groups[2]))})
    result = prepare_tables(dataset, library_layout)
    assert [t.category_pk for t in result.tables] == [2, 4]
    assert [r["IPN"] for r in result.tables[0].rows] == [export_dataset.parts[20].ipn, export_dataset.parts[21].ipn]
    assert result == prepare_tables(dataset, library_layout)


def test_input_unchanged_and_output_read_only(export_dataset, library_layout):
    before = repr(export_dataset)
    root = library_layout.symbols_dir.parent
    files_before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = prepare_tables(export_dataset, library_layout)
    assert repr(export_dataset) == before
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == files_before
    assert not library_layout.dblib_path.exists()
    with pytest.raises(FrozenInstanceError):
        result.tables = ()
    with pytest.raises(FrozenInstanceError):
        result.tables[0].name = "Other"
    with pytest.raises(FrozenInstanceError):
        result.tables[0].columns[0].name = "Other"
    with pytest.raises(TypeError):
        result.tables[0].rows[0]["IPN"] = "Other"


def test_later_missing_library_excludes_part_and_its_unique_column_without_writes(export_dataset, library_layout):
    original = export_dataset.parameters[21][11]
    bad = {**export_dataset.parameters[21], 11: replace(original, data="Missing:RES_0805_H0.60")}
    dataset = replace(export_dataset, parameters={**export_dataset.parameters, 21: bad})
    root = library_layout.symbols_dir.parent
    before_files = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = prepare_tables(dataset, library_layout)
    assert result.exclusions.part_pks == {21}
    issue, = result.exclusions.issues
    assert issue.expected_path == library_layout.footprints_dir / "Missing.PcbLib"
    assert issue.value == "Missing:RES_0805_H0.60"
    assert "Missing library file" in issue.reason
    table, = result.tables
    assert [r["InvenTree PK"] for r in table.rows] == ["20"]
    assert "Power Rating" not in {column.name for column in table.columns}
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before_files
    assert not library_layout.dblib_path.exists()


def test_path_is_relative_to_arbitrary_dblib_not_cwd(export_dataset, library_layout, tmp_path, monkeypatch):
    unrelated = tmp_path / "working"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    layout = replace(library_layout, dblib_path=tmp_path / "output" / "nested" / "Other.DbLib")
    row = prepare_tables(export_dataset, layout).tables[0].rows[0]
    assert row["Library Path"] == r"..\..\symbols\Passives.SchLib"
    assert row["Footprint Path"] == r"..\..\footprints\Resistors.PcbLib"


def test_library_next_to_dblib(library_layout):
    layout = replace(library_layout, dblib_path=library_layout.symbols_dir / "Other.DbLib")
    assert resolve_model_path(parse_model_ref("Passives:Resistor", "symbol"), layout) == "Passives.SchLib"


@pytest.mark.parametrize("field", ["dblib_path", "symbols_dir", "footprints_dir"])
def test_relative_layout_is_rejected(library_layout, field):
    with pytest.raises(ExportValidationError, match="absolute native Path"):
        replace(library_layout, **{field: Path("relative")})


@pytest.mark.parametrize("kind,name", [("symbol", "Passives.SchLib"), ("footprint", "Resistors.PcbLib")])
@pytest.mark.parametrize("is_directory", [False, True])
def test_missing_library_file(export_dataset, library_layout, kind, name, is_directory):
    directory = library_layout.symbols_dir if kind == "symbol" else library_layout.footprints_dir
    path = directory / name
    path.unlink()
    if is_directory:
        path.mkdir()  # A directory with the right suffix is not a library file.
    with pytest.raises(ExportValidationError) as error:
        prepare_tables(export_dataset, library_layout)
    assert str(path) in str(error.value) and "Part pk=20" in str(error.value)


def test_file_check_failure_is_a_contextual_error(export_dataset, library_layout, monkeypatch):
    def denied(path, **kwargs):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(ExportValidationError, match="Part pk=20.*Cannot check library file"):
        prepare_tables(export_dataset, library_layout)


def test_unrepresentable_relative_path_is_not_replaced_with_absolute(library_layout, monkeypatch):
    def different_drives(*args, **kwargs):
        raise ValueError("different drives")
    monkeypatch.setattr("inventree_sync.transform.os.path.relpath", different_drives)
    with pytest.raises(ExportValidationError, match="different drives/shares"):
        resolve_model_path(parse_model_ref("Passives:Resistor", "symbol"), library_layout)


def test_part_pk_is_generated_directly_before_dynamic_parameters(export_dataset, library_layout):
    result = prepare_tables(export_dataset, library_layout)
    table = result.tables[0]
    assert [c.name for c in table.columns[:6]] == ["IPN", "Library Ref", "Library Path", "Footprint Ref", "Footprint Path", "InvenTree PK"]
    assert [row["InvenTree PK"] for row in table.rows] == ["20", "21"]
    assert table.columns[5].template_pk is None
    assert "Comment" not in table.rows[0]


@pytest.mark.parametrize("pk", [0, -1, True, "20", 1.5, None])
def test_invalid_source_part_pk_fails_export(export_dataset, library_layout, pk):
    part = replace(export_dataset.parts[20], pk=pk)
    dataset = replace(export_dataset, groups={2: (part, export_dataset.parts[21])})
    with pytest.raises(ExportValidationError, match="Part.pk must be a positive integer"):
        prepare_tables(dataset, library_layout)


def test_identity_model_and_column_issues_are_combined(export_dataset, library_layout):
    parts = {**export_dataset.parts, 21: replace(export_dataset.parts[21], ipn=export_dataset.parts[20].ipn.lower())}
    templates = {**export_dataset.templates, 31: ParameterTemplate(31, "value", "")}
    parameters = {pk: dict(values) for pk, values in export_dataset.parameters.items()}
    parameters[21][10] = replace(parameters[21][10], data="Legacy:Resistor")
    (library_layout.symbols_dir / "Legacy.SchLib").touch()
    parts[22] = Part(22, "BAD-MODELS", 2)
    parameters[22] = {
        10: Parameter(210, 22, 10, "Missing:Resistor"),
        11: Parameter(211, 22, 11, "Wrong:lowercase:extra"),
    }
    dataset = replace(export_dataset, parts=parts, groups={2: tuple(parts.values())},
                      templates=templates, parameters=parameters)
    progress = []
    with pytest.raises(ComponentErrors) as caught:
        prepare_tables(dataset, library_layout, progress=lambda n, total: progress.append((n, total)))
    error = caught.value
    assert error.affected == {20, 21, 22} and error.total == 3
    assert error.exclusions.part_pks == {22}
    assert len(error.fatal_issues) == 6
    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert {issue.kind for issue in error.issues} == {
        "Duplicate IPNs", "Invalid or conflicting columns", "Invalid model references",
        "Missing library files", "Conflicting model references",
    }
    assert len(error.issues) == 8


def test_excluded_part_cannot_define_schema_or_conflict_with_eligible_model(export_dataset, library_layout):
    templates = {**export_dataset.templates, 31: ParameterTemplate(31, "VALUE", "")}
    original = export_dataset.parameters[20]
    excluded = {**original, 10: replace(original[10], data="Typo:Resistor")}
    dataset = replace(export_dataset, templates=templates, parameters={**export_dataset.parameters, 20: excluded})
    prepared = prepare_tables(dataset, library_layout)
    table, = prepared.tables
    assert [c.name for c in table.columns[6:]] == ["Value", "Power Rating"]
    assert [r["InvenTree PK"] for r in table.rows] == ["21"]
    issue, = prepared.exclusions.issues
    assert issue.expected_path == library_layout.symbols_dir / "Typo.SchLib"
    assert issue.kind == "Missing library files"


@pytest.mark.parametrize("defect", ["bad_index", "duplicate_ipn", "bad_units", "ambiguous"])
def test_model_exclusion_never_hides_fatal_source_errors(export_dataset, library_layout, defect):
    templates = dict(export_dataset.templates)
    parts = dict(export_dataset.parts)
    original = export_dataset.parameters[21]
    bad = {**original, 11: replace(original[11], data=None)}
    if defect == "bad_index":
        bad[11] = replace(bad[11], part_pk=20)
        reason = "belongs to Part"
    elif defect == "duplicate_ipn":
        parts[21] = replace(parts[21], ipn=parts[20].ipn.lower())
        reason = "duplicate IPN"
    elif defect == "bad_units":
        bad[35] = replace(bad[35], data="5 V")
        reason = "conflicting physical unit"
    else:
        templates[80] = ParameterTemplate(80, "Altium Symbol", "")
        bad[80] = Parameter(200, 21, 80, "Passives:Resistor")
        reason = "ambiguous required ParameterTemplate"
    dataset = replace(export_dataset, parts=parts, groups={2: tuple(parts.values())}, templates=templates,
                      parameters={**export_dataset.parameters, 21: bad})
    with pytest.raises(ExportValidationError, match=reason):
        prepare_tables(dataset, library_layout)


def test_inaccessible_library_is_fatal_even_with_other_eligible_parts(export_dataset, library_layout, monkeypatch):
    original_stat = Path.stat

    def denied(path, *args, **kwargs):
        if path.name == "Restricted.SchLib":
            raise PermissionError(13, "Permission denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    part = export_dataset.parameters[21]
    bad = {**part, 10: replace(part[10], data="Restricted:Different")}
    dataset = replace(export_dataset, parameters={**export_dataset.parameters, 21: bad})
    with pytest.raises(ComponentErrors, match="Cannot check library file") as error:
        prepare_tables(dataset, library_layout)
    assert not error.value.exclusions.issues
    assert error.value.affected == {21}
