from contextlib import nullcontext
import sys
from unittest.mock import Mock

import pytest

from setup_odbc import cli
from setup_odbc.drivers import Driver
from setup_odbc.dsn import DsnStatus
from setup_odbc.errors import SetupError


@pytest.fixture
def setup(monkeypatch, snapshot_path, driver):
    monkeypatch.setattr(cli, "require_windows_x64", lambda: None)
    monkeypatch.setattr(cli, "database_path", lambda: snapshot_path)
    monkeypatch.setattr(cli, "installed_drivers", lambda: [driver])
    monkeypatch.setattr(cli, "verify_driver_file", Mock())
    monkeypatch.setattr(cli, "setup_lock", Mock(return_value=nullcontext()))
    monkeypatch.setattr(cli, "run_elevated_installer", Mock(side_effect=AssertionError("must not elevate")))
    def report_dsn(*args, before_verify, check_only):
        status = DsnStatus.UNCHANGED if check_only else DsnStatus.CREATED
        before_verify(status)
        return status

    configure = Mock(side_effect=report_dsn)
    monkeypatch.setattr(cli, "configure", configure)
    return configure


@pytest.mark.parametrize("check,status,dsn_line", [
    (False, DsnStatus.CREATED, "    [OK]       DSN created. Settings confirmed by read-back."),
    (False, DsnStatus.UPDATED, "    [OK]       DSN updated. Settings confirmed by read-back."),
    (False, DsnStatus.UNCHANGED, "    [SKIP]     DSN is already configured correctly."),
    (True, DsnStatus.UNCHANGED, "    [SKIP]     DSN is already configured correctly."),
])
def test_cli_default_and_check_only(setup, capsys, snapshot_path, driver, check, status, dsn_line):
    setup.side_effect = lambda *args, before_verify, check_only: before_verify(status)
    before = snapshot_path.read_bytes()
    assert cli.main(["--check-only"] if check else []) == 0
    assert setup.call_args.args == ("AltiumComponents", driver, snapshot_path)
    assert setup.call_args.kwargs["check_only"] == check
    out, err = capsys.readouterr()
    assert out == f"""Altium Library - ODBC Setup
------------------------------------------------------------

[1/5] Checking system compatibility
    [OK]       Windows x64 detected.

[2/5] Locating and validating database
    [OK]       SQLite snapshot validated.
               Path: {snapshot_path}

[3/5] Checking SQLite ODBC driver
    [SKIP]     Compatible 64-bit driver already installed.
               Driver: SQLite3 ODBC Driver

[4/5] Configuring User DSN
{dsn_line}
               Name: AltiumComponents
               Type: User DSN (64-bit)

[5/5] Testing ODBC connection
    [OK]       Read-only database connection verified.

------------------------------------------------------------
[OK] Setup completed successfully.
"""
    assert not err and snapshot_path.read_bytes() == before


def test_missing_database_before_driver_or_dsn(setup, snapshot_path, monkeypatch, capsys):
    snapshot_path.unlink()
    drivers = Mock(side_effect=AssertionError("must not enumerate"))
    monkeypatch.setattr(cli, "installed_drivers", drivers)
    assert cli.main([]) == 1
    assert "snapshot not found" in capsys.readouterr().err
    setup.assert_not_called()
    drivers.assert_not_called()


@pytest.mark.parametrize("failure", [SetupError("connection failure"), RuntimeError("private DSN settings"), KeyboardInterrupt()])
def test_failed_setup_never_claims_success(setup, failure, capsys):
    setup.side_effect = failure
    assert cli.main([]) == 1
    out, err = capsys.readouterr()
    assert "Setup completed successfully" not in out
    assert "Setup failed" in err
    assert "private DSN settings" not in err and err


def test_alias_forwarded(setup, monkeypatch, driver):
    select = Mock(return_value=driver)
    monkeypatch.setattr(cli, "select_for_setup", select)
    assert cli.main(["--driver-name", "Compatible SQLite alias"]) == 0
    select.assert_called_once_with("Compatible SQLite alias", [driver])


@pytest.mark.parametrize("initial_bits", [None, 32])
def test_install_then_verify_registration_before_dsn(setup, driver, monkeypatch, capsys, initial_bits):
    missing = [Driver(driver.name, 32, driver.dll)] if initial_bits else []
    calls = Mock()
    installed = Mock(side_effect=[missing, missing, [driver]])
    launch = Mock()
    calls.attach_mock(installed, "inspect")
    calls.attach_mock(launch, "launch")
    calls.attach_mock(setup, "configure")
    monkeypatch.setattr(cli, "installed_drivers", installed)
    monkeypatch.setattr(cli, "verified_installer", lambda: nullcontext("verified"))
    monkeypatch.setattr(cli, "run_elevated_installer", launch)
    assert cli.main(["--verbose", "--no-color"]) == 0
    assert [call[0] for call in calls.mock_calls] == ["inspect", "inspect", "launch", "inspect", "configure"]
    launch.assert_called_once_with("verified")
    cli.setup_lock.assert_called_once_with("DriverInstall", system_wide=True)
    out = capsys.readouterr().out
    driver_stage = out.split("[3/5] Checking SQLite ODBC driver\n")[1].split("\n\n[4/5]")[0]
    assert driver_stage.splitlines() == [
        "    [INFO]     Registered SQLite drivers",
        "               SQLite3 ODBC Driver (32-bit)" if initial_bits else "               None found.",
        "    [WARNING]  Required 64-bit driver is not installed.",
        "    [INFO]     Verifying bundled installer...",
        "    [OK]       Installer integrity verified.",
        "    [INFO]     Installing SQLite ODBC driver...",
        "               Administrator approval is required.",
        "    [INFO]     Verifying the installed 64-bit driver...",
        "    [OK]       Driver installed and verified.",
        "               Driver: SQLite3 ODBC Driver",
    ]


def test_driver_appearing_before_installation_skips_uac(setup, driver, monkeypatch):
    monkeypatch.setattr(cli, "installed_drivers", Mock(side_effect=[[], [driver]]))
    assert cli.main([]) == 0
    cli.run_elevated_installer.assert_not_called()
    setup.assert_called_once()


@pytest.mark.parametrize("failure", ["missing installer", "checksum", "cancelled", "registration"])
def test_install_failure_never_configures_dsn(setup, monkeypatch, capsys, failure):
    monkeypatch.setattr(cli, "installed_drivers", lambda: [])
    display = "Installer finished, but the required driver could not be verified"
    stage = Mock(return_value=nullcontext("verified"))
    launch = Mock()
    if failure in {"missing installer", "checksum"}:
        stage.side_effect = SetupError(failure)
    elif failure == "cancelled":
        launch.side_effect = SetupError(failure)
    monkeypatch.setattr(cli, "verified_installer", stage)
    monkeypatch.setattr(cli, "run_elevated_installer", launch)
    assert cli.main([]) == 1
    setup.assert_not_called()
    if failure in {"missing installer", "checksum"}:
        launch.assert_not_called()
    err = capsys.readouterr().err
    assert (display if failure == "registration" else failure) in err
    assert "Setup did not modify the User DSN." in err


@pytest.mark.parametrize("failed_stage", [1, 2, 3, 4, 5])
def test_failure_stays_in_its_stage_and_skips_only_dependents(setup, monkeypatch, capsys, failed_stage):
    monkeypatch.setattr(sys, "stderr", sys.stdout)
    reason = SetupError("Operation failed.\nCorrect the reported issue and retry.")
    if failed_stage <= 3:
        operation = ["require_windows_x64", "database_path", "installed_drivers"][failed_stage - 1]
        monkeypatch.setattr(cli, operation, Mock(side_effect=reason))
    elif failed_stage == 4:
        setup.side_effect = reason
    else:
        def fail_after_configuration(*args, before_verify, check_only):
            before_verify(DsnStatus.CREATED)
            raise SetupError("Read-only connection failed. Newly created DSN removed.") from reason

        setup.side_effect = fail_after_configuration

    assert cli.main(["--no-color", "--verbose"]) == 1
    out = capsys.readouterr().out
    blocks = out.rstrip().split("\n\n")
    assert len(blocks) == 7
    for stage in range(1, 6):
        assert blocks[stage].startswith(f"[{stage}/5] ")
        assert ("    [ERROR]    " in blocks[stage]) == (stage == failed_stage)
        assert ("    [SKIP]     Previous stage failed." in blocks[stage]) == (stage > failed_stage)
    assert "    [INFO]     Diagnostic exception chain\n               SetupError" in blocks[failed_stage]
    if failed_stage < 5:
        assert "               Correct the reported issue and retry." in blocks[failed_stage]
    else:
        assert "[OK]       DSN created." in blocks[4]
        assert "Newly created DSN removed." in blocks[5]
    assert setup.call_count == int(failed_stage >= 4)
    final_detail = ("Setup did not modify the User DSN." if failed_stage < 4
                    else "Inspect the User DSN before retrying.")
    assert blocks[6] == f"{'-' * 60}\n[ERROR] Setup failed.\n        {final_detail}"


@pytest.mark.parametrize("args", [["--check-only"], ["--driver-name", "Missing SQLite alias"]])
def test_missing_driver_never_installs_in_explicit_modes(setup, monkeypatch, args):
    monkeypatch.setattr(cli, "installed_drivers", lambda: [])
    assert cli.main(args) == 1
    cli.run_elevated_installer.assert_not_called()
    setup.assert_not_called()


def test_incompatible_registration_never_reinstalls(setup, monkeypatch, driver):
    monkeypatch.setattr(cli, "installed_drivers", lambda: [Driver(driver.name, 64, "unrelated.dll")])
    assert cli.main([]) == 1
    cli.run_elevated_installer.assert_not_called()
    setup.assert_not_called()


@pytest.mark.parametrize("args,code", [(["--help"], 0), (["--force"], 2), (["--dsn", "Other"], 2), (["--config", "x"], 2)])
def test_public_arguments_do_not_setup(setup, args, code):
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == code
    setup.assert_not_called()
