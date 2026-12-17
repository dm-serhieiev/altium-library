import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from setup_odbc import driver_install as installer
from setup_odbc.errors import SetupError


def test_source_resource_is_pinned(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert installer.installer_path() == Path(__file__).resolve().parents[1] / "vendor/sqliteodbc_w64.exe"
    installer.verify_installer(installer.installer_path())


def test_frozen_resource_uses_extraction_only(monkeypatch, tmp_path):
    monkeypatch.setattr(installer, "sys", SimpleNamespace(frozen=True, _MEIPASS=str(tmp_path / "extracted")))
    assert installer.installer_path() == tmp_path / "extracted/vendor/sqliteodbc_w64.exe"


@pytest.mark.parametrize("mode", ["valid", "mismatch", "missing", "failed launch"])
def test_runtime_hash_guard_and_cleanup(monkeypatch, tmp_path, mode):
    source = tmp_path / "from bundle.exe"
    if mode != "missing":
        source.write_bytes(b"pinned fixture")
    monkeypatch.setattr(installer, "installer_path", lambda: source)
    expected = hashlib.sha256(b"other" if mode == "mismatch" else b"pinned fixture").hexdigest()
    monkeypatch.setattr(installer, "INSTALLER_SHA256", expected)
    open_guard = Mock(side_effect=lambda path: path.open("rb"))
    monkeypatch.setattr(installer, "open_read_guard", open_guard)
    entered = False

    def use():
        nonlocal entered
        with installer.verified_installer() as target:
            entered = True
            assert target.name == installer.INSTALLER_NAME and target != source
            assert target.read_bytes() == b"pinned fixture"
            if mode == "failed launch":
                raise SetupError("launch error")

    if mode == "valid":
        use()
    else:
        message = {"mismatch": "SHA-256 mismatch", "missing": "installer is missing", "failed launch": "launch error"}
        with pytest.raises(SetupError, match=message[mode]):
            use()
    assert entered == (mode in {"valid", "failed launch"})
    if open_guard.called:
        assert not open_guard.call_args.args[0].parent.exists()
    if source.exists():
        assert source.read_bytes() == b"pinned fixture"


@pytest.mark.parametrize("case,error", [
    ("success", None), ("cancel", "cancelled.*1223"),
    ("denied", "denied.*error 5"), ("launch", "launch.*error 2"),
    ("no handle", "did not return"), ("wait", "Cannot wait"), ("no exit", "Cannot read.*exit code"),
    ("installer error", "exited with code 17"),
])
def test_native_elevation_contract(monkeypatch, tmp_path, case, error):
    path = tmp_path / "space Україна" / installer.INSTALLER_NAME
    winerror = {"cancel": 1223, "denied": 5, "launch": 2}.get(case, 6)
    process = 0xFACE1234ABCD

    def launch(pointer):
        info = pointer._obj
        assert info.lpVerb == "runas"
        assert info.lpParameters == "/S" and info.lpFile == str(path)
        assert info.lpDirectory == "C:\\Windows\\System32"
        assert info.fMask & 0x40
        if case in {"cancel", "denied", "launch"}:
            return False
        if case != "no handle":
            info.hProcess = process
        return True

    def system_dir(buffer, length):
        buffer.value = "C:\\Windows\\System32"
        return len(buffer.value)

    def exit_code(handle, pointer):
        assert handle == process
        pointer._obj.value = 17 if case == "installer error" else 0
        return case != "no exit"

    shell = SimpleNamespace(ShellExecuteExW=Mock(side_effect=launch))
    kernel = SimpleNamespace(
        GetSystemDirectoryW=Mock(side_effect=system_dir), SetDllDirectoryW=Mock(return_value=True),
        WaitForSingleObject=Mock(return_value=0xFFFFFFFF if case == "wait" else 0),
        GetExitCodeProcess=Mock(side_effect=exit_code), CloseHandle=Mock(),
    )
    monkeypatch.setattr(installer, "sys", SimpleNamespace(frozen=True))
    monkeypatch.setattr(installer.c, "WinDLL", lambda name, **kw: {"shell32": shell, "kernel32": kernel}[name])
    monkeypatch.setattr(installer.c, "get_last_error", lambda: winerror)
    if error:
        with pytest.raises(SetupError, match=error):
            installer.run_elevated_installer(path)
    else:
        installer.run_elevated_installer(path)
    kernel.SetDllDirectoryW.assert_called_once_with(None)
    if case in {"cancel", "denied", "launch", "no handle"}:
        kernel.WaitForSingleObject.assert_not_called()
        kernel.CloseHandle.assert_not_called()
    else:
        kernel.WaitForSingleObject.assert_called_once_with(process, 0xFFFFFFFF)
        kernel.CloseHandle.assert_called_once_with(process)
