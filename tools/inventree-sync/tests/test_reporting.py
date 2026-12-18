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
    report.stage(Stage.CATEGORIES)
    result = capsys.readouterr()
    text = result.out + result.err
    assert ("\x1b[" in text) is color
    if color:
        assert "\x1b[36m[1/7]" in text and "\x1b[37mDetail." in text
        for level, number in report.COLORS.items():
            assert f"\x1b[{number}m[{level}]\x1b[0m" in text
    plain = re.sub(r"\x1b\[\d+m", "", text)
    assert "\n\n[1/7] Loading configuration\n" in plain
    assert "\n\n[2/7] Connecting" in plain
    assert plain.count(" " * 15 + "Detail.") == 5
    for line in plain.splitlines():
        if "Message." in line:
            assert line.startswith("    [") and line.index("Message.") == 15
    report.finish(1, {}, offline=False, published=False)
    assert "\x1b" not in report.log.path.read_text(encoding="utf-8")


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
    retained = {p.read_text(encoding="utf-8").splitlines()[1].split("run ")[1]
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
        assert log.path.read_text(encoding="utf-8").endswith("completed. Exit code: 0.\n")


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
