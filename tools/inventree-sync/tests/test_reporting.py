from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import re
from unittest.mock import Mock

import pytest

from inventree_sync import reporting
from inventree_sync.reporting import Reporter, Stage
from inventree_sync.runlog import RunLog


def reporter(path):
    return Reporter("sync", path, verbose=False, no_color=False)


@pytest.mark.parametrize("color", [True, False])
def test_layout_and_status_colors(tmp_path, monkeypatch, capsys, color):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(reporting, "_ansi", lambda stream, enabled: nullcontext(enabled))
    report = Reporter("sync", tmp_path, verbose=False, no_color=not color)
    report.stage(Stage.CONFIG)
    for level in report.COLORS:
        report.status(level, "Message.", "Detail.")
    report.stage(Stage.CONNECT)
    report.finish(1, {}, offline=False, published=False)
    result = capsys.readouterr()
    text = result.out + result.err
    assert ("\x1b[" in text) is color
    if color:
        assert "\x1b[36m[1/8]" in text and "\x1b[37mDetail." in text
        assert re.search(r"\x1b\[36m=+\nAltium Library - InvenTree Synchronization\n=+\x1b\[0m", text)
        assert re.search(r"\x1b\[36m=+\nSynchronization summary\n=+\x1b\[0m", text)
        for level, number in report.COLORS.items():
            assert f"\x1b[{number}m[{level}]\x1b[0m" in text
    plain = re.sub(r"\x1b\[\d+m", "", text)
    assert "\n\n[1/8] Loading configuration\n" in plain
    assert "\n\n[2/8] Connecting" in plain
    assert plain.count(" " * 15 + "Detail.") == 5
    for line in plain.splitlines():
        if "Message." in line:
            assert line.startswith("    [") and line.index("Message.") == 15
    assert "\x1b" not in report.log.path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("columns", "width"), [(121, 120), (19, 18), (1, 1), (None, 79)])
def test_application_and_summary_use_same_terminal_width(tmp_path, monkeypatch, capsys, columns, width):
    import os

    for key in ("COLUMNS", "LINES"):
        monkeypatch.delenv(key, raising=False)
    if columns is not None:
        monkeypatch.setenv("COLUMNS", str(columns))
    monkeypatch.setattr(os, "get_terminal_size", Mock(side_effect=OSError))
    report = Reporter("sync", tmp_path, verbose=False, no_color=True)
    # Keep the run's separators consistent even if the terminal is resized.
    monkeypatch.setenv("COLUMNS", "90")
    report.finish(0, {}, offline=False, published=False)
    lines = capsys.readouterr().out.splitlines()
    rule = "=" * width
    assert [line for line in lines if re.fullmatch(r"=+", line)] == [rule] * 4
    for opening, title in zip(
        (index for index, line in enumerate(lines) if line == rule and (not index or not lines[index - 1])),
        ("Altium Library - InvenTree Synchronization", "Synchronization summary"),
        strict=True,
    ):
        closing = lines.index(rule, opening + 1)
        wrapped = lines[opening + 1:closing]
        assert all(line and not line.startswith(" ") and len(line) <= width for line in wrapped)
        assert "".join("".join(wrapped).split()) == "".join(title.split())
        assert lines[closing + 1] == ""


@pytest.mark.parametrize(("code", "skipped", "status", "result"), [
    (0, 0, "[OK]", "Synchronization completed successfully."),
    (0, 1, "[WARNING]", "Synchronization completed with warnings."),
    (2, 0, "[ERROR]", "Synchronization failed."),
])
def test_summary_uses_stage_status_columns(tmp_path, capsys, code, skipped, status, result):
    report = Reporter("sync", tmp_path, verbose=False, no_color=True)
    report.stage(Stage.PUBLISH)
    report.status("INFO", "Stage message.")
    if code:
        report.status("ERROR", "Stage failed.")
    report.skipped = skipped
    report.finish(code, {}, offline=bool(code), published=False)
    console = capsys.readouterr()
    summary = (console.err if code else console.out).split("Synchronization summary\n")[1]
    stage_message = next(line for line in console.out.splitlines() if "Stage message." in line)
    summary_message = next(line for line in summary.splitlines() if result in line)
    assert stage_message.index("[INFO]") == summary_message.index(status) == 4
    assert stage_message.index("Stage message.") == summary_message.index(result) == 15
    if code:
        assert "    [WARNING]  Existing local database was not modified." in summary
        assert "    [OK]       Local database remains available for offline use." in summary


@pytest.mark.parametrize("total", [100, None])
def test_progress_throttling_and_interruption(tmp_path, monkeypatch, capsys, total):
    clock = Mock(return_value=0)
    monkeypatch.setattr(reporting.time, "monotonic", clock)
    monkeypatch.setattr(reporting, "interactive", lambda: True)
    monkeypatch.setattr(reporting.shutil, "get_terminal_size", lambda: Mock(columns=100))
    report = reporter(tmp_path)
    report.stage(Stage.PARTS)
    report.progress(1, total)
    assert "\r" not in capsys.readouterr().out
    clock.return_value = 2
    report.progress(50, total)
    text = capsys.readouterr().out
    assert text.startswith("\r") and "\n" not in text
    if total:
        assert "50%" in text and "#" in text and "50 / 100" in text and "25/s | ETA: 2s" in text
    else:
        assert "50 components | 2.0s elapsed" in text and "%" not in text and "ETA" not in text
    clock.return_value = 3
    report.progress(100, 100)
    assert capsys.readouterr().out == ""
    report.retry("part/", 503, 1, 1)
    assert re.match(r"\r +\r    \[WARNING\]", capsys.readouterr().out)
    clock.return_value = 4
    report.progress(60, total)
    report.status("ERROR", "Operation failed.")
    assert capsys.readouterr().out.endswith("\r")
    report.finish(3, {}, offline=False, published=False)
    log = report.log.path.read_text(encoding="utf-8")
    assert "HTTP 503" in log and "ETA:" not in log and "###" not in log


def test_redirected_progress_is_occasional(tmp_path, monkeypatch, capsys):
    report = reporter(tmp_path)
    assert not report.dynamic
    report.stage(Stage.GENERATE)
    for n in range(1, 101):
        monkeypatch.setattr(reporting.time, "monotonic", lambda: report.stage_start + n / 5)
        report.progress(n, 200)
    report.finish(1, {}, offline=False, published=False)
    out = capsys.readouterr().out
    assert "\r" not in out and "\x1b" not in out
    assert out.count(" / 200 records") == 2


def test_log_retention_skips_unrelated_and_live_files(tmp_path):
    live = RunLog(tmp_path, "inspect")
    live.write("INFO", "Тест Ω")
    foreign = tmp_path / "inventree-sync_2020-01-01_11-11-11.log"
    foreign.write_bytes(b"unrelated")
    unrelated = tmp_path / "another.log"
    unrelated.write_bytes(b"untouched")
    logs = []
    for i in range(24):
        log = RunLog(tmp_path, "validate")
        log.write("INFO", f"run {i}")
        log.finish(i % 5)
        logs.append(log.path)
    assert live.path.read_text(encoding="utf-8").endswith("Тест Ω\n")
    assert sum(p.is_file() for p in set(logs)) == 20
    retained = {next(line.split("run ")[1] for line in p.read_text(encoding="utf-8").splitlines() if "run " in line)
                for p in set(logs) if p.exists()}
    assert retained == {str(i) for i in range(4, 24)}
    live.finish(0)
    assert sum(p.is_file() for p in set(logs + [live.path])) == 20
    assert unrelated.read_bytes() == b"untouched" and foreign.read_bytes() == b"unrelated"


def test_concurrent_exclusive_log_creation(tmp_path):
    with ThreadPoolExecutor(max_workers=4) as workers:
        logs = list(workers.map(lambda _: RunLog(tmp_path, "sync"), range(12)))
    assert len({log.path for log in logs}) == 12
    for log in logs:
        assert re.fullmatch(r"inventree-sync_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(_\d+)?\.log", log.path.name)
        log.finish(0)
        assert re.search(r"^Exit code: +0\n\n={100}\n\Z", log.path.read_text(encoding="utf-8"), re.MULTILINE)


@pytest.mark.parametrize("failure", ["create", "write"])
def test_log_failure_warns_once(tmp_path, capsys, failure):
    if failure == "create":
        (tmp_path / "logs").write_bytes(b"unrelated")
    report = reporter(tmp_path)
    if failure == "write":
        report.log.stream.close()
    report.stage(Stage.CONFIG)
    report.finish(0, {}, offline=False, published=False)
    result = capsys.readouterr()
    assert result.out.count("[WARNING]") == 1 and "completed successfully" in result.out
    assert result.err == "" and ("Log:" in result.out) == (failure == "write")


@pytest.mark.parametrize("interrupt", [None, KeyboardInterrupt, OSError])
def test_waiting_frames_draw_during_http_call(tmp_path, monkeypatch, capsys, runtime_auth, interrupt):
    from threading import Event, enumerate as threads

    import requests

    from inventree_sync.api import APIError, InvenTreeClient
    from inventree_sync.config import InvenTreeSettings

    monkeypatch.setattr(reporting, "interactive", lambda: True)
    monkeypatch.setattr(reporting.shutil, "get_terminal_size", lambda: Mock(columns=120))
    report = Reporter("inspect", tmp_path, verbose=False, no_color=True)
    report.stage(Stage.CATEGORIES)
    first = Event()
    second = Event()
    frames = []
    draw = report._waiting_frame

    def observe(elapsed, frame):
        draw(elapsed, frame)
        frames.append(elapsed)
        (first if frame == 0 else second).set()

    monkeypatch.setattr(report, "_waiting_frame", observe)
    fake = Mock()

    def blocked(*args, **kwargs):
        assert first.wait(3) and second.wait(3)
        if interrupt:
            raise interrupt()
        return Mock(status_code=200, headers={}, json=Mock(return_value=[]))

    fake.get.side_effect = blocked
    monkeypatch.setattr(requests, "Session", lambda: fake)
    with InvenTreeClient(InvenTreeSettings("http://localhost"), runtime_auth, events=report) as api:
        if interrupt:
            with pytest.raises(KeyboardInterrupt if interrupt is KeyboardInterrupt else APIError):
                list(api.iter_categories())
        else:
            assert list(api.iter_categories()) == []
    assert frames[1] > frames[0] >= 0.15
    assert "Waiting for server response..." in capsys.readouterr().out
    assert report.frame_width == 0 and not any(thread.name == "inventree-http-wait" for thread in threads())
    report.finish(0, {}, offline=False, published=False)
    log = report.log.path.read_bytes()
    assert b"Waiting for server response" not in log and b"\r" not in log and b"\x1b" not in log


@pytest.mark.parametrize("columns", [46, 105])
def test_pending_page_reuses_accepted_count_without_completion(tmp_path, monkeypatch, capsys, columns):
    monkeypatch.setattr(reporting, "interactive", lambda: True)
    monkeypatch.setattr(reporting.shutil, "get_terminal_size", lambda: Mock(columns=columns))
    report = Reporter("sync", tmp_path, verbose=False, no_color=True)
    report.stage(Stage.PARTS)
    report.page("part/", 1, 1500, 2500)
    report._waiting_frame(3.1, 1)
    assert report.retrieved == 1500
    result = capsys.readouterr().out.split("\r")[-1]
    assert "60%" in result and "3.1s" in result and "1500" in result and "2500" in result
    assert len(result) < columns
    report.finish(3, {}, offline=False, published=False)
    assert b"Next page" not in report.log.path.read_bytes()


def test_redirected_waiting_includes_accepted_count_and_no_animation(tmp_path, capsys):
    report = reporter(tmp_path)
    report.stage(Stage.PARTS)
    report.page("part/", 1, 42, None)
    report._waiting_frame(10.0, 0)
    out = capsys.readouterr().out
    assert "[INFO]" in out and "42 components" in out and "10.0s" in out
    assert "\r" not in out and "\x1b" not in out
    report.finish(3, {}, offline=False, published=False)
    assert "Waiting for next page" not in report.log.path.read_text(encoding="utf-8")


def test_report_groups_by_category_and_part_pk_and_sanitizes_fields(tmp_path):
    from inventree_sync.models import Category, ExcludedCategory, Exclusions, Part, ValidationIssue

    report = reporter(tmp_path)
    report.stage(Stage.PREPARE)
    a, b, c = Part(9, "SAME", 1), Part(3, "SAME", 1), Part(2, None, 2)
    path = "Компоненти / Alpha"
    report.remember_secret("rejected-synthetic-password")
    report.remember_secret("replacement-synthetic-password")
    fatal = (
        ValidationIssue(a, path, "Invalid parameter values", "Invalid scalar.",
                        "Voltage", "1V\n[ERROR] forged\x1b[31m", technical_details="parameter pk=12"),
        ValidationIssue(c, "Компоненти / Zeta", "Missing IPNs", "IPN required."),
    )
    skipped = Exclusions((
        ValidationIssue(a, path, "Missing symbols", "Unknown symbol.", "Altium Symbol", "Library:Missing"),
        ValidationIssue(b, path, "Model name case mismatches", "Incorrect case.", "Altium Footprint",
                        "rejected-synthetic-password", requested_model="replacement-synthetic-password",
                        canonical_names=("MiniMELF",)),
    ), (ExcludedCategory(Category(3, "Diodes", 1), "Компоненти / Diodes", 1),))
    report.fatal_issues = fatal
    report.failure = ("Validation interrupted.",)
    report.exclusions(skipped)
    report.finish(2, {}, offline=True, published=False)
    log = report.log.path.read_text(encoding="utf-8")
    execution, body = log.split("COMPONENT VALIDATION REPORT", 1)
    validation, categories = body.split("EXCLUDED CATEGORIES", 1)
    assert "ALTIUM LIBRARY - INVENTREE SYNCHRONIZATION" in execution and "EXECUTION LOG" in execution
    assert re.findall(r"Part PK: +(\d+)", validation) == ["3", "9", "2"]
    assert validation.count("Issue ") == 4 and validation.count("CATEGORY:") == 2
    assert f"    ({path})" in validation
    assert validation.count("    " + "-" * 92 + "\n") == 4
    assert validation.count("        " + "." * 84 + "\n") == 1
    assert "        Component:  SAME\n        Part PK:    3\n        Status:     EXCLUDED\n        Issues:     1" in validation
    assert "            Issue 1: Altium Footprint model name case mismatch" in validation
    assert "            Issue 1: Altium Symbol not found in library" in validation
    assert "(exclusion)" not in validation and "Expected library" not in validation
    assert "General failure" in validation and "<missing>" in validation
    assert re.search(r"Status: +EXCLUDED", validation) and len(re.findall(r"Status: +FATAL", validation)) == 2
    assert "Technical details" not in validation and "parameter pk=12" not in validation
    assert "Template PK" not in validation and "Parameter PK" not in validation
    assert "MiniMELF" in validation and "MiniMELF" not in execution
    assert "Компоненти / Diodes" in categories and "SYNCHRONIZATION SUMMARY" in categories
    for secret in ("rejected-synthetic-password", "replacement-synthetic-password", "\x1b", "\n[ERROR] forged"):
        assert secret not in log


def test_log_retention_includes_completed_legacy_logs(tmp_path):
    legacy = tmp_path / "inventree-sync_2000-01-01_01-01-00.log"
    legacy.write_bytes(b"2000-01-01 01:01:00 [INFO] inventree-sync 1.0 started (sync).\n"
                       b"2000-01-01 01:02:00 [INFO] inventree-sync completed. Exit code: 0.\n")
    for _ in range(20):
        log = RunLog(tmp_path, "sync")
        assert log.finish(0)
    assert not legacy.exists()


def test_log_layout_aligns_fields_statuses_and_wrapping(tmp_path):
    from datetime import datetime, timezone

    from inventree_sync.log_format import Field, VALUE_COLUMN, LogFormat, MAJOR_RULE, MINOR_RULE, WIDTH

    fmt = LogFormat(tmp_path)
    now = datetime(2026, 12, 24, 18, 34, 15, tzinfo=timezone.utc)
    assert len(MAJOR_RULE) == len(MINOR_RULE) == WIDTH == 100
    paragraph = "Text with кількома словами for a clear hanging continuation. " * 3
    starts = set()
    for level in ("INFO", "OK", "WARNING", "ERROR", "SKIP"):
        rows = list(fmt.event(now, level, paragraph, fields=(Field("Root category", "Electronic Components"), Field("Root category PK", 1))))
        start = rows[0].index("Text")
        starts.add(start)
        assert rows[0].startswith("[18:34:15]")
        assert all(len(line) <= WIDTH for line in rows)
        assert rows[1][:start] == " " * start
        assert rows[-2:] == [" " * start + "Root category: Electronic Components",
                            " " * start + "Root category PK: 1"]
    assert starts == {21}
    rows = list(fmt.field(Field("Reason", paragraph), 8))
    assert rows[0].startswith(" " * 8 + "Reason:")
    assert rows[0].index("Text") == VALUE_COLUMN + 8
    assert all(line.startswith(" " * (VALUE_COLUMN + 8)) for line in rows[1:])
    assert all(len(line) <= WIDTH for line in rows)


def test_format_wraps_category_hierarchy_and_preserves_long_identifiers(tmp_path):
    from inventree_sync.log_format import Field, VALUE_COLUMN, LogFormat

    fmt = LogFormat(tmp_path)
    segments = ["Electronic Components", "Active Components", "Інтегральні мікросхеми", "Clock and Timing ICs"]
    lines = list(fmt.field(Field("Category path", " / ".join(segments), "category")))
    assert len(lines) == 2 and lines[0].endswith(" /")
    assert all(any(segment in line for line in lines) for segment in segments)
    start = VALUE_COLUMN
    assert lines[1].startswith(" " * start)
    for identifier in (
        "Very-Long-IPN-" + "аб29-" * 35,
        "Library name with spaces:Model with spaces " + "長" * 60,
    ):
        lines = list(fmt.field(Field("Assigned value", identifier, "literal"), 8))
        assert lines == [" " * 8 + "Assigned value:", " " * (start + 8) + identifier]


def test_format_paths_are_relative_only_inside_repository(tmp_path):
    from inventree_sync.log_format import Field, LogFormat

    repository = tmp_path / "sample repository"
    inside = repository / "footprints" / ("Long family name " + "Ж" * 70 + ".PcbLib")
    outside = tmp_path / "external folder" / ("some model " + "Ж" * 70 + ".PcbLib")
    fmt = LogFormat(repository)
    assert fmt.path(inside) == str(inside.relative_to(repository))
    assert fmt.path(outside) == str(outside)
    assert fmt.path(repository / ".." / "outside") == str(repository / ".." / "outside")
    for path, expected in ((inside, str(inside.relative_to(repository))), (outside, str(outside))):
        lines = list(fmt.field(Field("Library file", path), 8))
        assert len(lines) == 2 and lines[1].strip() == expected
        assert lines[0].strip() == "Library file:"
    assert fmt.prose(f'Indexed file "{inside}"') == f'Indexed file "{inside.relative_to(repository)}"'
    assert fmt.prose(f'Indexed file "{outside}"') == f'Indexed file "{outside}"'


def test_log_includes_date_rollover_without_repeating_meta_fields(tmp_path):
    from datetime import datetime, timedelta, timezone

    from inventree_sync.log_format import Field, VALUE_COLUMN, MAJOR_RULE

    zone = timezone(timedelta(hours=2))
    dates = iter((
        datetime(2026, 12, 24, 23, 59, 55, tzinfo=zone),
        datetime(2026, 12, 24, 23, 59, 59, tzinfo=zone),
        datetime(2026, 12, 25, 0, 0, 1, tzinfo=zone),
        datetime(2026, 12, 25, 0, 0, 3, tzinfo=zone),
    ))
    log = RunLog(tmp_path, "sync", clock=lambda: next(dates))
    log.write("OK", "Authentication successful.", fields=(Field("API version", 570),))
    log.write("INFO", "Retrieved another category page.")
    log.write("OK", "Categories retrieved.")
    assert log.finish(0)
    text = log.path.read_text(encoding="utf-8")
    assert f"{'Started:':<{VALUE_COLUMN}}2026-12-24 23:59:55 +02:00" in text
    assert text.count("Local date and time") == 1
    assert "[00:00:01] [INFO]    Local date and time: 2026-12-25 00:00:01 +02:00" in text
    assert "[23:59:59] [OK]" in text and "[00:00:03] [OK]" in text
    assert re.search(r"^ {21}API version: 570$", text, re.MULTILINE)
    assert text.endswith("\n\n" + MAJOR_RULE + "\n")
    assert "inventree-sync completed" not in text



def test_component_report_wraps_at_each_nesting_level(tmp_path):
    from inventree_sync.log_format import LogFormat
    from inventree_sync.models import Exclusions, Part, ValidationIssue
    from inventree_sync.validation_report import component_lines

    segments = ("Electronic Components", "Analog and Mixed Signal Components", "Interface and Driver ICs",
                "High Speed Timing and Synchronization")
    path = " / ".join(segments)
    reason = "Check the scalar value for compatibility with the configured unit of this template."
    issue = ValidationIssue(
        Part(42, "DEV-42", 5), path, "Invalid parameter values", reason, "Working Voltage",
        "12 кВ", template_pks=(5,), parameter_pks=(101,), template_units="V",
    )
    missing = ValidationIssue(
        issue.part, path, "Missing Altium parameters", "No required template.", "Altium Symbol",
        assignment_problem="missing-template", template_pks=(8,),
    )
    lines = list(component_lines(Exclusions((missing,)), (issue,), (), LogFormat(tmp_path)))
    assert lines[:5] == [
        "    " + "-" * 92,
        "    CATEGORY: High Speed Timing and Synchronization",
        f"    ({' / '.join(segments[:3])} /",
        f"     {segments[3]})",
        "    " + "-" * 92,
    ]
    assert "            Issue 1: Missing Altium Symbol parameter template" in lines
    assert "                Required format:  Library:Model" in lines
    assert "                Assigned value:  12 кВ" in lines
    assert "                Template units:  V" in lines
    assert "                Reason:          Check the scalar value for compatibility with the" in lines
    assert " " * 33 + "configured unit of this template." in lines
    assert all(len(line) <= 84 for line in lines if line.startswith(" " * 16))


def test_old_aligned_log_still_counts_towards_retention(tmp_path):
    from inventree_sync.log_format import MAJOR_RULE

    old = tmp_path / "inventree-sync_2000-01-01_00-00-00.log"
    old.write_text("\n".join((
        MAJOR_RULE, "ALTIUM LIBRARY - INVENTREE SYNCHRONIZATION", MAJOR_RULE, "",
        f"{'Application':<28}: inventree-sync 0.1.0",
        f"{'Started':<28}: 2000-01-01 00:00:00 +02:00",
        f"{'Command':<28}: sync",
        f"{'Exit code':<28}: 0", "", MAJOR_RULE, "",
    )), encoding="utf-8")
    for _ in range(20):
        log = RunLog(tmp_path, "sync")
        assert log.finish(0)
    assert not old.exists()
