from contextlib import nullcontext
from io import StringIO
import re
from types import SimpleNamespace

import pytest

from setup_odbc import reporting


@pytest.mark.parametrize("level,color", reporting.Reporter.COLORS.items())
def test_status_prefix_color_output_and_indentation(monkeypatch, capsys, level, color):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(reporting, "_ansi", lambda stream, enabled: nullcontext(enabled))
    reporting.Reporter().status(level, "Stage", "Detail")
    out, err = capsys.readouterr()
    output, other = (err, out) if level == "ERROR" else (out, err)
    assert not other and f"\x1b[{color}m[{level}]\x1b[0m" in output
    first, detail = re.sub(r"\x1b\[\d+m", "", output).splitlines()
    assert first.startswith(f"    [{level}]")
    assert first.index("Stage") == detail.index("Detail") == 15


def test_redirected_no_color_and_environment_override(monkeypatch, capsys):
    monkeypatch.delenv("NO_COLOR", raising=False)
    with reporting._ansi(StringIO(), True) as enabled:
        assert not enabled
    reporting.Reporter(no_color=True).status("INFO", "Plain")
    monkeypatch.setenv("NO_COLOR", "1")
    reporter = reporting.Reporter()
    assert not reporter.color
    reporter.status("ERROR", "Plain failure")
    assert capsys.readouterr() == ("    [INFO]     Plain\n", "    [ERROR]    Plain failure\n")


@pytest.mark.parametrize("no_color", [False, True])
def test_cyan_stage_heading_and_aligned_continuation(monkeypatch, capsys, no_color):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(reporting, "_ansi", lambda stream, enabled: nullcontext(enabled))
    report = reporting.Reporter(no_color=no_color)
    report.stage(reporting.Stage.SYSTEM)
    report.status("WARNING", "First line\nSecond line", "Third line\nFourth line")
    heading = "[1/5] Checking system compatibility"
    prefix = "[WARNING]"
    if not no_color:
        heading = f"\x1b[36m{heading}\x1b[0m"
        prefix = f"\x1b[33m{prefix}\x1b[0m"
    assert capsys.readouterr().out == (
        f"\n{heading}\n    {prefix}  First line\n"
        "               Second line\n               Third line\n               Fourth line\n"
    )


def test_windows_console_restores_virtual_terminal_mode(monkeypatch):
    from unittest.mock import Mock
    import sys

    stream = Mock(isatty=Mock(return_value=True), fileno=Mock(return_value=10))
    kernel = SimpleNamespace(GetConsoleMode=Mock(return_value=True), SetConsoleMode=Mock(return_value=True))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: 100))
    monkeypatch.setattr(reporting.c, "WinDLL", lambda *args, **kwargs: kernel)
    monkeypatch.delenv("TERM", raising=False)
    with reporting._ansi(stream, True) as enabled:
        assert enabled
    assert [call.args for call in kernel.SetConsoleMode.call_args_list] == [(100, 5), (100, 0)]
