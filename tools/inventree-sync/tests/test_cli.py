from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest
import requests

from inventree_sync.api import APIError
from inventree_sync.categories import build_category_tree, group_parts
from inventree_sync.cli import main
from inventree_sync.config import load_config
from inventree_sync.models import Category, Parameter, Part



@pytest.fixture(autouse=True)
def interactive_auth(monkeypatch, runtime_auth, export_config):
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: export_config.parent)
    monkeypatch.setattr("builtins.input", lambda prompt: runtime_auth.username)
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", lambda prompt: runtime_auth.password)
    return runtime_auth


@pytest.fixture
def source_dataset(monkeypatch, export_dataset):
    def retrieved(config, *, events, **kwargs):
        dataset = retrieval.return_value
        events.authenticated()
        events.categories(dataset.tree.full_path(dataset.root_category_pk), dataset.root_category_pk,
                          len(dataset.tree.categories), len(dataset.scope_category_pks))
        return dataset
    retrieval = Mock(return_value=export_dataset, side_effect=retrieved)
    monkeypatch.setattr("inventree_sync.cli.retrieve_dataset", retrieval)
    return retrieval


def test_cli_configuration_error(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("INVENTREE_API_TOKEN", raising=False)
    path = tmp_path / "config.toml"
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: tmp_path)
    path.write_text("invalid toml", encoding="utf-8")
    assert main(["validate"]) == 2
    assert "Configuration error" in capsys.readouterr().err


def test_installed_module_entry_point():
    result = subprocess.run([sys.executable, "-m", "inventree_sync", "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert all(command in result.stdout for command in ("inspect", "validate", "sync"))


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("command", ["validate", "inspect"])
def test_read_only_commands_without_modifying_files(export_config, source_dataset, tmp_path, capsys, existing, command):
    output = load_config(export_config).sync.output
    if existing:
        output.parent.mkdir()
        output.write_bytes(b"previous database must remain unchanged")
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and "logs" not in p.parts}
    assert main([command]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    if command == "validate":
        assert all(text in result.out for text in (
            "Validation completed successfully", "1 database table prepared", "Components: 2",
            "Symbol libraries: 1", "Footprint libraries: 1", "Schema and records verified",
            "Exact Altium model names verified", "No database files modified",
        ))
    else:
        assert "Components: 2" in result.out
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and "logs" not in p.parts} == before
    assert source_dataset.call_args.args[0] == load_config(export_config)
    assert source_dataset.call_args.kwargs["auth"].username == "test-user"


def test_sync_publishes_real_sqlite_database(export_config, source_dataset, capsys):
    assert main(["sync"]) == 0
    destination = load_config(export_config).sync.output
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute('SELECT count(*) FROM "Resistors"').fetchone() == (2,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    result = capsys.readouterr()
    assert result.err == ""
    assert all(text in result.out for text in (
        "Synchronization completed successfully", str(destination), "1 database table prepared", "2 component records written", "Database integrity check passed", "New database created successfully",
    ))


def test_sync_exports_mixed_case_footprint_and_compact_units(
    export_config, source_dataset, export_dataset, library_layout, capsys,
):
    tree = build_category_tree([*export_dataset.tree.categories.values(), Category(5, "Diodes", 1)])
    part = Part(22, "DIO-TEST", 5)
    parts = {**export_dataset.parts, part.pk: part}
    parameters = {
        **export_dataset.parameters,
        part.pk: {
            10: Parameter(200, part.pk, 10, "Passives:D"),
            11: Parameter(201, part.pk, 11, "Diodes:MiniMELF"),
            35: Parameter(202, part.pk, 35, "0.50 W"),
        },
    }
    source_dataset.return_value = replace(
        export_dataset, tree=tree, scope_category_pks=tree.subtree(1), parts=parts,
        parameters=parameters, groups=group_parts(parts.values(), tree, 1),
    )
    (library_layout.footprints_dir / "Diodes.PcbLib").touch()
    assert main(["sync"]) == 0
    result = capsys.readouterr()
    assert "Synchronization completed successfully." in result.out
    assert "Components excluded from export" not in result.out
    assert result.err == ""
    destination = load_config(export_config).sync.output
    with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute(
            'SELECT IPN, "Library Ref", "Footprint Ref", "Footprint Path", "Power Rating" FROM Diodes'
        ).fetchall() == [("DIO-TEST", "D", "MiniMELF", r"..\footprints\Diodes.PcbLib", "0.50W")]
        assert db.execute(
            'SELECT "Value", "Power Rating" FROM Resistors WHERE "InvenTree PK" = ?',
            ("21",),
        ).fetchone() == ("1 kΩ", "0.125W")
    assert source_dataset.return_value.parameters[part.pk][35].data == "0.50 W"


@pytest.mark.parametrize("command", ["validate", "sync"])
def test_missing_export_sections_fail_before_http(export_config, source_dataset, capsys, command):
    export_config.write_text(export_config.read_text(encoding="utf-8").split("[sync]")[0], encoding="utf-8")
    assert main([command]) == 2
    assert "require [sync]" in capsys.readouterr().err
    source_dataset.assert_not_called()


def test_inspect_accepts_minimal_configuration(export_config, source_dataset, capsys):
    export_config.write_text(export_config.read_text(encoding="utf-8").split("[sync]")[0], encoding="utf-8")
    assert main(["inspect"]) == 0
    assert "Nested parameter retrieval: used" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["validate", "sync"])
def test_invalid_source_does_not_modify_destination(export_config, source_dataset, export_dataset, capsys, command):
    destination = load_config(export_config).sync.output
    destination.parent.mkdir()
    destination.write_bytes(b"previous")
    parameters = {**export_dataset.parameters[20], 10: replace(export_dataset.parameters[20][10], data="malformed")}
    invalid = {**export_dataset.parameters[21], 35: replace(export_dataset.parameters[21][35], data="5 V")}
    source_dataset.return_value = replace(export_dataset, parameters={20: parameters, 21: invalid})
    assert main([command]) == 2
    assert "Component validation failed" in capsys.readouterr().err
    assert re.search(r"Part PK: +20", next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8"))
    assert destination.read_bytes() == b"previous"
    assert [p.name for p in destination.parent.iterdir()] == [destination.name]


@pytest.mark.parametrize("command", ["validate", "sync"])
def test_missing_library_has_useful_error(export_config, source_dataset, library_layout, capsys, command):
    (library_layout.symbols_dir / "Passives.SchLib").unlink()
    assert main([command]) == 2
    output = capsys.readouterr()
    assert "Missing library files" in output.out
    assert "No eligible components" in output.err


@pytest.mark.parametrize("failure,code,label", [(APIError("HTTP 401"), 3, "API error"), (RuntimeError("internal-secret"), 1, "Unexpected failure")])
def test_full_workflow_source_errors(export_config, source_dataset, capsys, failure, code, label):
    source_dataset.side_effect = failure
    assert main(["sync"]) == code
    result = capsys.readouterr()
    assert label in result.err and "internal-secret" not in result.err
    assert "Synchronization completed successfully" not in result.out


def test_filesystem_failure_has_exit_code_four(export_config, source_dataset, monkeypatch, capsys):
    monkeypatch.setattr("inventree_sync.sqlite.os.replace", Mock(side_effect=PermissionError("file locked")))
    assert main(["sync"]) == 4
    result = capsys.readouterr()
    assert "Database error" in result.err and "file locked" in result.err
    assert "Synchronization completed successfully" not in result.out


@pytest.mark.parametrize("command", ["validate", "sync"])
def test_missing_credentials_and_no_secret_output(export_config, monkeypatch, runtime_token, capsys, command):
    export_config.write_text(export_config.read_text(encoding="utf-8").replace("[inventree]", '[inventree]\nauth = "token"'), encoding="utf-8")
    monkeypatch.delenv("INVENTREE_API_TOKEN")
    assert main([command]) == 2
    result = capsys.readouterr()
    assert "environment variable" in result.err
    assert runtime_token not in result.err + result.out


@pytest.mark.parametrize("command", ["validate", "sync"])
def test_complete_cli_with_only_mocked_http(export_config, export_dataset, monkeypatch, runtime_token, capsys, command):
    session = Mock()
    monkeypatch.setattr(requests, "Session", Mock(return_value=session))
    categories = [{"pk": c.pk, "name": c.name, "parent": c.parent_pk} for c in export_dataset.tree.categories.values()]
    parts = []
    for part in export_dataset.parts.values():
        parameters = []
        for parameter in export_dataset.parameters[part.pk].values():
            template = export_dataset.templates[parameter.template_pk]
            parameters.append({
                "pk": parameter.pk, "model_id": part.pk, "template": template.pk, "data": parameter.data,
                "template_detail": {"pk": template.pk, "name": template.name, "units": template.units},
            })
        parts.append({"pk": part.pk, "IPN": part.ipn, "category": part.category_pk, "parameters": parameters})
    responses = [Mock(status_code=200, headers={}), Mock(status_code=200, headers={})]
    responses[0].json.return_value = categories
    responses[1].json.return_value = parts
    session.get.side_effect = responses
    assert main([command]) == 0
    assert session.get.call_count == 2
    session.close.assert_called_once()
    result = capsys.readouterr()
    assert runtime_token not in result.out + result.err
    assert "Authorization" not in result.out + result.err
    assert load_config(export_config).sync.output.exists() == (command == "sync")


@pytest.mark.parametrize("command", ["validate", "sync"])
@pytest.mark.parametrize("extension", [".accdb", ".db", ".SchLib", ".txt", ""])
def test_invalid_output_extension_fails_before_retrieval(export_config, source_dataset, tmp_path, capsys, command, extension):
    export_config.write_text(export_config.read_text(encoding="utf-8").replace("components.sqlite", "components" + extension), encoding="utf-8")
    destination = load_config(export_config).sync.output
    destination.parent.mkdir()
    destination.write_bytes(b"unrelated existing file")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and "logs" not in path.parts}
    assert main([command]) == 2
    result = capsys.readouterr()
    assert "Configuration error" in result.err and ".sqlite or .sqlite3" in result.err
    assert "Synchronization completed successfully" not in result.out
    source_dataset.assert_not_called()
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and "logs" not in path.parts} == before


@pytest.mark.parametrize("extension", [".sqlite3", ".SQLITE", ".SQLITE3"])
def test_sync_supported_output_extensions(export_config, source_dataset, capsys, extension):
    export_config.write_text(export_config.read_text(encoding="utf-8").replace("components.sqlite", "components" + extension), encoding="utf-8")
    assert main(["sync"]) == 0
    destination = load_config(export_config).sync.output
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert "Synchronization completed successfully" in capsys.readouterr().out
    assert [path.name for path in destination.parent.iterdir()] == [destination.name]


def test_inspect_does_not_require_valid_export_extension(export_config, source_dataset, capsys):
    export_config.write_text(export_config.read_text(encoding="utf-8").replace("components.sqlite", "components.accdb"), encoding="utf-8")
    assert main(["inspect"]) == 0
    assert "Nested parameter retrieval: used" in capsys.readouterr().out


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_journal_conflict_reports_exit_code_four_and_preserves_files(export_config, source_dataset, tmp_path, capsys, suffix):
    assert main(["sync"]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    sidecar = Path(str(destination) + suffix)
    sidecar.write_bytes(b"another SQLite consumer's sidecar")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and "logs" not in path.parts}
    assert main(["sync"]) == 4
    result = capsys.readouterr()
    assert "Database error" in result.err and str(sidecar) in result.err
    assert "publication blocked" in result.err and "Synchronization completed successfully" not in result.out
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and "logs" not in path.parts} == before


@pytest.mark.parametrize("command", [[], ["sync"], ["validate"], ["inspect"]])
def test_default_discovery_and_single_credential_prompt(export_config, source_dataset, monkeypatch, runtime_auth, capsys, command):
    username = Mock(return_value=runtime_auth.username)
    password = Mock(return_value=runtime_auth.password)
    monkeypatch.setattr("builtins.input", username)
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", password)
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: export_config.parent)
    # Discovery expects config.toml; this fixture already uses that filename.
    assert main(command) == 0
    username.assert_called_once_with("    Username:  ")
    password.assert_called_once_with("    Password:  ")
    assert source_dataset.call_args.kwargs["auth"].password == runtime_auth.password
    result = capsys.readouterr()
    assert runtime_auth.password not in result.out + result.err
    assert "Username: test-user" not in result.out


@pytest.mark.parametrize("failure", [EOFError, OSError, KeyboardInterrupt])
def test_unavailable_interactive_input_fails_safely(export_config, source_dataset, monkeypatch, capsys, failure):
    monkeypatch.setattr("builtins.input", Mock(side_effect=failure))
    assert main(["inspect"]) == 2
    reason = "cancelled" if failure is KeyboardInterrupt else "interactive credential input"
    assert reason in capsys.readouterr().err
    source_dataset.assert_not_called()


def test_password_fallback_is_rejected_before_echo(export_config, source_dataset, monkeypatch, capsys):
    import getpass
    import warnings

    def insecure_fallback(prompt):
        warnings.warn("Password input may be echoed", getpass.GetPassWarning)
        pytest.fail("Unprotected fallback must not execute")
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", insecure_fallback)
    assert main(["inspect"]) == 2
    assert "interactive credential input" in capsys.readouterr().err
    source_dataset.assert_not_called()


@pytest.mark.parametrize("username,password,reason", [("", "unused", "Username"), ("user", "", "Password")])
def test_empty_interactive_credentials(export_config, source_dataset, monkeypatch, capsys, username, password, reason):
    monkeypatch.setattr("builtins.input", lambda prompt: username)
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", lambda prompt: password)
    assert main(["inspect"]) == 2
    assert reason in capsys.readouterr().err
    source_dataset.assert_not_called()


def test_help_never_prompts_or_initializes_config(monkeypatch, capsys):
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: pytest.fail("Help must not discover config"))
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0
    assert "--config" not in capsys.readouterr().out


@pytest.mark.parametrize("arguments", [["--config", "arbitrary.toml"], ["inspect", "--config", "arbitrary.toml"]])
def test_cli_rejects_config_override(monkeypatch, arguments):
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: pytest.fail("No config lookup"))
    with pytest.raises(SystemExit) as done:
        main(arguments)
    assert done.value.code == 2


@pytest.mark.parametrize("command", [[], ["sync"], ["inspect"], ["validate"]])
def test_missing_config_never_reads_other_files_or_prompts(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: tmp_path)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("No first-run prompts"))
    (tmp_path / "unrelated.toml").write_text("not valid TOML", encoding="utf-8")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and "logs" not in p.parts}
    assert main(command) == 2
    error = capsys.readouterr().err
    assert "Configuration file not found:" in error and str(tmp_path / "config.toml") in error
    assert "same directory as inventree-sync.exe" in error and "tools/README.md" in error
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and "logs" not in p.parts} == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", [APIError("HTTP 401"), APIError("Connection failed")])
def test_api_failure_preserves_offline_snapshot(export_config, source_dataset, capsys, existing, failure):
    destination = load_config(export_config).sync.output
    if existing:
        destination.parent.mkdir()
        with closing(sqlite3.connect(destination)) as connection:
            connection.execute("CREATE TABLE Previous(IPN TEXT)")
        previous = destination.read_bytes()
    source_dataset.side_effect = failure
    assert main([]) == 3
    output = capsys.readouterr()
    assert "Synchronization completed successfully" not in output.out
    assert ("remains available for offline use" in output.err) == existing
    if existing:
        assert destination.read_bytes() == previous
    else:
        assert not destination.exists()


def test_api_failure_code_survives_unavailable_snapshot_stat(export_config, source_dataset, monkeypatch, capsys):
    source_dataset.side_effect = APIError("Connection failed")
    monkeypatch.setattr(Path, "is_file", Mock(side_effect=PermissionError))
    assert main([]) == 3
    error = capsys.readouterr().err
    assert "API error" in error and "remains available" not in error


@pytest.mark.parametrize("command,stages", [("inspect", 4), ("validate", 7), ("sync", 8)])
def test_command_layout_and_log(export_config, source_dataset, runtime_auth, capsys, command, stages):
    from inventree_sync.reporting import Stage

    assert main([command, "--verbose", "--no-color"]) == 0
    result = capsys.readouterr()
    headings = re.findall(r"^\[(\d+)/(\d+)\] (.*)$", result.out, flags=re.MULTILINE)
    assert len(headings) == stages and "\x1b" not in result.out
    for i, (number, total, heading) in enumerate(headings):
        assert (int(number), int(total)) == (i + 1, stages)
        assert heading.startswith(tuple(Stage)[i].value)
    path, = (export_config.parent / "logs").glob("*.log")
    log = path.read_text(encoding="utf-8")
    assert f"\n\n    Log: {path}\n" in result.out
    assert re.search(r"^Configuration: +config\.toml$", log, re.MULTILINE)
    assert str(export_config) not in log and log.count(str(export_config.parent)) == 1
    assert ("Database size:" in result.out) == (command == "sync")
    assert log.count("duration:") == stages and re.search(rf"Command: +{command}", log)
    assert runtime_auth.password not in log and runtime_auth.username not in log
    assert "Elapsed time" in log and re.search(r"^Exit code: +0$", log, re.MULTILINE)


@pytest.mark.parametrize("mode", ["environment", "interactive", "missing", "invalid", "blank", "cancel"])
def test_token_acquisition(export_config, monkeypatch, runtime_token, capsys, mode, source_dataset):
    text = export_config.read_text(encoding="utf-8").replace(
        "[inventree]", '[inventree]\nauth = "token"\ntoken_env = "SYNC_TEST_TOKEN"')
    export_config.write_text(text, encoding="utf-8")
    monkeypatch.delenv("SYNC_TEST_TOKEN", raising=False)
    if mode == "environment":
        monkeypatch.setenv("SYNC_TEST_TOKEN", runtime_token)
    if mode == "invalid":
        monkeypatch.setenv("SYNC_TEST_TOKEN", runtime_token + "\r\n")
    monkeypatch.setattr("inventree_sync.cli.interactive", lambda: mode != "missing")
    prompt = Mock(return_value=runtime_token)
    if mode == "blank":
        prompt.side_effect = ["  ", EOFError()]
    if mode == "cancel":
        prompt.side_effect = EOFError
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", prompt)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError))
    success = mode in ("environment", "interactive", "invalid")
    assert main(["inspect", "--verbose"]) == (0 if success else 2)
    assert prompt.call_count == (2 if mode == "blank" else int(mode in ("interactive", "invalid", "cancel")))
    if success:
        assert source_dataset.call_args.kwargs["auth"] is None
        assert source_dataset.call_args.kwargs["token"] == runtime_token
    else:
        source_dataset.assert_not_called()
    result = capsys.readouterr()
    log = next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert runtime_token not in log + result.out + result.err
    assert export_config.read_text(encoding="utf-8") == text
    if mode == "interactive":
        import os
        assert "SYNC_TEST_TOKEN" not in os.environ


def test_api570_headers_retry_and_authenticated_order(export_config, fixture_record, monkeypatch, capsys):
    sample = fixture_record("api570")
    session = Mock()
    monkeypatch.setattr(requests, "Session", Mock(return_value=session))
    monkeypatch.setattr("inventree_sync.api.time.sleep", Mock())
    session.get.side_effect = [
        Mock(status_code=200, headers=sample["headers"], json=Mock(return_value=sample["categories"])),
        Mock(status_code=503, headers={}),
        *(Mock(status_code=200, headers=sample["headers"], json=Mock(return_value=p)) for p in sample["pages"]),
    ]
    assert main(["inspect", "--verbose"]) == 0
    result = capsys.readouterr()
    log = next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert session.get.call_count == 4
    assert (log.index("Authentication successful") < log.index("[3/4] Retrieving categories")
            < log.index("category/ page 1") < log.index("[4/4] Retrieving components"))
    for text in (log, result.out):
        assert len(re.findall(r"InvenTree version *: 1.7.3", text)) == len(re.findall(r"API version *: 570", text)) == 1
        assert "page 1: 1 / 2 components" in text and "page 2: 2 / 2 components" in text
        assert "HTTP 503. Retry 1" in text


def test_aggregated_issues_no_publication(export_config, monkeypatch, capsys, runtime_auth, fixture_record):
    sample = fixture_record("api570")
    first, second = sample["pages"]
    first["results"][0]["IPN"] = ""
    first["results"][0]["parameters"][0]["data"] = "5 V"
    second["results"][0]["IPN"] = "Ω\n[INFO] forged\x1b[31m" + runtime_auth.password
    session = Mock()
    monkeypatch.setattr(requests, "Session", Mock(return_value=session))
    session.get.side_effect = [Mock(status_code=200, headers={}, json=Mock(return_value=payload))
                               for payload in (sample["categories"], first, second)]
    destination = load_config(export_config).sync.output
    destination.parent.mkdir()
    destination.write_bytes(b"original")
    writer = Mock()
    monkeypatch.setattr("inventree_sync.cli.write_sqlite_database", writer)
    assert main(["sync", "--verbose"]) == 2
    writer.assert_not_called()
    assert session.get.call_count == 3 and destination.read_bytes() == b"original"
    result = capsys.readouterr()
    log = next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert re.search(r"Invalid components:\s+2", result.err)
    assert re.search(r"Validation issues:\s+6", result.err)
    assert re.search(r"Missing Altium parameters:\s+4", result.out)
    assert re.search(r"Errors:\s+2", result.err)
    assert re.search(r"Warnings:\s+5", result.err)
    assert result.out.count("Previous stage failed.") == 3
    assert "Part pk=" not in result.err and "Database size" not in result.err
    for marker in ("Part PK", "Altium Symbol", "Altium Footprint",
                   "Resistance", "5 V", "Missing IPNs", "Ω"):
        assert marker in log
    assert re.search(r"Status: +FATAL", log) and re.search(r"^Exit code: +2$", log, re.MULTILINE)
    assert "\n[INFO] forged" not in log and "\x1b" not in log
    assert runtime_auth.password not in log + result.out + result.err


def test_stage_failure_after_publication(export_config, source_dataset, monkeypatch, capsys):
    assert main([]) == 0
    capsys.readouterr()
    assert main([]) == 0
    assert "Existing database replaced successfully" in capsys.readouterr().out
    unlink = Path.unlink

    def fail_lock_cleanup(path, **kwargs):
        if path.name.endswith(".sync.lock"):
            raise PermissionError("cleanup denied")
        return unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_lock_cleanup)
    assert main([]) == 4
    output = capsys.readouterr()
    assert "failed after database publication" in output.err and "Database size:" in output.err
    assert "not modified" not in output.err and "offline" not in output.err
    assert "cleanup denied" in output.err and "Previous stage failed" not in output.out


def test_stage_failure_during_verification(export_config, source_dataset, monkeypatch, capsys):
    from inventree_sync.sqlite import DatabaseError
    monkeypatch.setattr("inventree_sync.sqlite._verify_database", Mock(side_effect=DatabaseError("invalid snapshot")))
    assert main([]) == 4
    result = capsys.readouterr()
    assert "[7/8] Verifying" in result.out and result.out.count("Previous stage failed.") == 1
    assert "integrity check passed" not in result.out and "Database size" not in result.err
    assert not load_config(export_config).sync.output.exists()


def test_truncated_database_is_not_reported_as_available(export_config, source_dataset, capsys):
    destination = load_config(export_config).sync.output
    destination.parent.mkdir()
    with closing(sqlite3.connect(destination)) as connection:
        connection.execute("CREATE TABLE Previous(IPN TEXT)")
    header = destination.read_bytes()[:100]
    destination.write_bytes(header)
    source_dataset.side_effect = APIError("Connection failed")
    assert main([]) == 3
    assert "available for offline" not in capsys.readouterr().err
    assert destination.read_bytes() == header


@pytest.fixture
def exclusion_datasets(export_dataset, library_layout):
    """Three populated leaves plus one genuinely empty leaf, before and after edits."""
    tree = build_category_tree([*export_dataset.tree.categories.values(), Category(5, "Switches", 1)])
    parts = dict(export_dataset.parts)
    original = dict(export_dataset.parameters)
    for pk, category in ((22, 4), (23, 4), (24, 5)):
        parts[pk] = Part(pk, f"TEST-{pk}", category)
        original[pk] = {key: replace(p, pk=pk * 100 + key, part_pk=pk)
                        for key, p in original[20].items()}
    complete = replace(export_dataset, tree=tree, scope_category_pks=tree.subtree(1), parts=parts,
                       groups=group_parts(parts.values(), tree, 1), parameters=original)
    changed = {pk: dict(params) for pk, params in original.items()}

    def set_value(pk, key, value):
        changed[pk][key] = replace(changed[pk][key], data=value)

    set_value(20, 10, "bad reference")
    set_value(20, 11, "Unknown:RES_0603_H0.55")
    set_value(22, 10, "Missing:Resistor")
    set_value(22, 11, "Unknown:RES_0603_H0.55")
    del changed[23][10]
    set_value(23, 11, "wrong:case:extra")
    set_value(24, 10, "   ")
    # This valid footprint would conflict with Part 21 if skipped Parts entered the registry.
    (library_layout.footprints_dir / "Other.PcbLib").touch()
    set_value(24, 11, "Other:RES_0603_H0.55")
    return complete, replace(complete, parameters=changed)


@pytest.mark.parametrize("command", ["sync", "validate"])
def test_exclusions_report_and_replace_only_eligible_data(
    export_config, source_dataset, exclusion_datasets, library_layout, command, capsys,
):
    complete, changed = exclusion_datasets
    source_dataset.return_value = complete
    assert main([]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    original = destination.read_bytes()
    with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM Resistors").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM Connectors").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM Switches").fetchone() == (1,)
    logs = export_config.parent / "logs"
    previous = set(logs.glob("*.log"))
    source_dataset.return_value = changed
    assert main([command, "--no-color"]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    out = result.out
    action = "Synchronization" if command == "sync" else "Validation"
    assert f"[WARNING]  {action} completed with warnings." in out
    assert "completed successfully." not in out and "[ERROR]" not in out
    assert out.index("[5/") < out.index("Components excluded from export: 4") < out.index("[6/")
    assert "    [WARNING]  Categories excluded from export: 2." in out
    assert "Connectors, Switches" in out
    assert all(text in out for text in ("Invalid model references: 2", "Missing library files: 3",
                                       "Missing Altium parameters: 2"))
    assert "Part pk=" not in out and "TEST-22" not in out and "Unknown.PcbLib" not in out
    summary = out.split(f"[WARNING]  {action} completed with warnings.")[-1]
    for label, count in {
        "Retrieved components": 5, "Exported components" if command == "sync" else "Exportable components": 1,
        "Skipped components": 4, "Database tables": 1, "Skipped categories": 2,
        "Validation issues": 7, "Warnings": 9, "Errors": 0,
    }.items():
        assert re.search(rf"^    {label}: +{count}$", summary, re.MULTILINE), summary
    path, = set(logs.glob("*.log")) - previous
    assert str(path) in summary
    log = path.read_text(encoding="utf-8")
    execution, report = log.split("COMPONENT VALIDATION REPORT", 1)
    components, categories = report.split("EXCLUDED CATEGORIES", 1)
    assert "TEST-22" not in execution and "Unknown.PcbLib" not in execution
    assert components.count("Part PK") == 4 and components.count("Issue ") == 7
    assert categories.count("Category PK") == 2
    assert re.findall(r"Part PK: +(\d+)", components) == ["22", "23", "20", "24"]
    for expected in ("TEST-22", "Altium Symbol", "Altium Footprint", "Missing:Resistor",
                     "bad reference", "Missing Altium Symbol assignment",
                     str(library_layout.symbols_dir / "Missing.SchLib"),
                     str(library_layout.footprints_dir / "Unknown.PcbLib"),
                     "Components / Connectors", "Components / Switches",
                     "All components in this category were excluded."):
        assert expected in log
    assert "Empty Leaf" not in log and "Empty Altium Symbol reference" in components
    assert "Malformed Altium Symbol reference" in components
    assert components.count("Required format:") == 4
    assert "Template PK" not in components and "Parameter PK" not in components
    assert components.count("Assigned value:") == 5
    assert list(destination.parent.iterdir()) == [destination]
    if command == "validate":
        assert "1 component record written." in out and "Schema and records verified" in out
        assert "Publishing database" not in out and "Exported components:" not in out
        assert destination.read_bytes() == original
    else:
        with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [("Resistors",)]
            assert db.execute('SELECT "InvenTree PK", "Power Rating" FROM Resistors').fetchall() == [("21", "0.125W")]
            assert "Package" not in {row[1] for row in db.execute("PRAGMA table_info(Resistors)")}


@pytest.mark.parametrize("command", ["sync", "validate"])
def test_all_excluded_stops_before_sqlite_and_preserves_previous(
    export_config, source_dataset, exclusion_datasets, command, monkeypatch, capsys,
):
    complete, changed = exclusion_datasets
    source_dataset.return_value = complete
    assert main([]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    previous = destination.read_bytes()
    source_dataset.return_value = replace(changed, parameters={**changed.parameters, 21: {}})
    for operation in ("write_sqlite_database", "validate_sqlite_tables"):
        monkeypatch.setattr("inventree_sync.cli." + operation, lambda *a, **kw: pytest.fail("No SQLite work"))
    assert main([command]) == 2
    result = capsys.readouterr()
    assert "No eligible components remain" in result.err
    assert "completed with warnings" not in result.out and "[SKIP]" in result.out
    assert re.search(r"Skipped components: +5", result.err)
    assert re.search(r"Skipped categories: +3", result.err)
    assert re.search(r"Validation issues: +9", result.err)
    assert re.search(r"Errors: +1", result.err)
    assert ("remains available for offline use" in result.err) == (command == "sync")
    assert destination.read_bytes() == previous and list(destination.parent.iterdir()) == [destination]


@pytest.mark.parametrize("blocker", [".sync.lock", "-journal", "-wal", "-shm"])
def test_exclusions_never_override_publication_guards(
    source_dataset, exclusion_datasets, export_config, blocker, capsys,
):
    complete, changed = exclusion_datasets
    source_dataset.return_value = complete
    assert main([]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    original = destination.read_bytes()
    guard = Path(str(destination) + blocker)
    guard.write_bytes(b"another owner")
    source_dataset.return_value = changed
    assert main([]) == 4
    result = capsys.readouterr()
    assert "Components excluded from export: 4" in result.out
    assert "Synchronization failed." in result.err and "completed with warnings" not in result.out
    assert re.search(r"Exported components: +0", result.err)
    assert guard.read_bytes() == b"another owner" and destination.read_bytes() == original
    assert set(destination.parent.iterdir()) == {destination, guard}


def test_exclusion_log_sanitizes_untrusted_model_values(
    export_config, source_dataset, export_dataset, runtime_auth, capsys,
):
    original = export_dataset.parameters[20]
    injected = {
        **original,
        10: replace(original[10], data="https://user:private@example.invalid/file?token=hidden"),
        11: replace(original[11], data=f"bad\n[OK] forged\x1b[33m {runtime_auth.password}"),
    }
    source_dataset.return_value = replace(export_dataset, parameters={**export_dataset.parameters, 20: injected})
    assert main(["--verbose", "sync"]) == 0
    result = capsys.readouterr()
    text = next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert "COMPONENT VALIDATION REPORT" in text and re.search(r"Status: +EXCLUDED", text)
    assert "[redacted]" in text
    for unsafe in ("private@", "token=hidden", runtime_auth.password, "\n[OK] forged", "\x1b"):
        assert unsafe not in text + result.out + result.err


def test_inspect_skips_model_checks_and_exclusion_reporting(
    export_config, source_dataset, export_dataset, monkeypatch, capsys,
):
    source_dataset.return_value = replace(export_dataset, parameters={20: {}, 21: {}})
    monkeypatch.setattr("inventree_sync.cli.prepare_tables", lambda *a, **kw: pytest.fail("No export preparation"))
    assert main(["inspect"]) == 0
    result = capsys.readouterr()
    assert "Inspection completed successfully" in result.out
    assert "Skipped components" not in result.out and "excluded from export" not in result.out
    assert not load_config(export_config).sync.output.exists()


@pytest.mark.parametrize("command", ["sync", "validate"])
def test_missing_model_issues_and_case_mismatch(
    source_dataset, exclusion_datasets, export_config, library_reader, command, capsys,
):
    complete, _ = exclusion_datasets
    source_dataset.return_value = complete
    assert main(["sync"]) == 0
    capsys.readouterr()
    output = load_config(export_config).sync.output
    original = output.read_bytes()
    library_reader.reads.clear()
    parameters = {pk: dict(values) for pk, values in complete.parameters.items()}
    for pk, key, value in (
        (20, 10, "Passives:AbsentSymbol"),
        (20, 11, "Resistors:AbsentFootprint"),
        (22, 10, "Passives:RESISTOR"),
        (23, 11, "Resistors:AbsentFootprint"),
    ):
        parameters[pk][key] = replace(parameters[pk][key], data=value)
    source_dataset.return_value = replace(complete, parameters=parameters)
    assert main([command]) == 0
    report = capsys.readouterr()
    assert "Components excluded from export: 3." in report.out
    assert "Categories excluded from export: 1." in report.out
    for label, count in (("Missing symbols", 1), ("Missing footprints", 2),
                         ("Model name case mismatches", 1), ("Validation issues", 4)):
        assert re.search(rf"{label}: +{count}", report.out)
    assert {path.name for path, _ in library_reader.reads} == {"Passives.SchLib", "Resistors.PcbLib"}
    assert len(library_reader.reads) == 2
    entries = "\n".join(file.read_text(encoding="utf-8") for file in (export_config.parent / "logs").glob("*.log"))
    assert "Expected model:" not in entries
    assert "Altium Symbol not found in library" in entries and "Altium Footprint not found in library" in entries
    assert "Passives:AbsentSymbol" in entries and "Resistors:AbsentFootprint" in entries
    assert re.search(r"Canonical name: +Resistor", entries)
    assert "Components / Connectors" in entries and "Passives:RESISTOR" in entries
    assert "Resistors.PcbLib" in entries and re.search(r"Part PK: +20", entries)
    if command == "sync":
        with closing(sqlite3.connect(output.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall() == [
                ("Resistors",), ("Switches",),
            ]
            assert db.execute('SELECT "InvenTree PK" FROM Resistors').fetchall() == [("21",)]
    else:
        assert output.read_bytes() == original


@pytest.mark.parametrize("command", ["sync", "validate"])
@pytest.mark.parametrize("failure", ["invalid-format", "permission-denied", "short-enumeration"])
def test_library_failure_preserves_existing_snapshot(
    source_dataset, export_config, library_reader, monkeypatch, command, capsys, failure,
):
    from inventree_sync.library_index import pyaltiumlib

    assert main(["sync"]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    before = destination.read_bytes()
    original_reader = pyaltiumlib.read
    calls = []

    def fail_reader(filename, stream):
        if Path(filename).suffix == ".PcbLib":
            calls.append(stream)
            if failure == "invalid-format":
                raise ValueError("Unsupported file format")
            if failure == "permission-denied":
                raise PermissionError("Cannot read file")
            index = original_reader(filename, stream)
            index.ComponentCount += 1
            return index
        return original_reader(filename, stream)

    monkeypatch.setattr(pyaltiumlib, "read", fail_reader)
    assert main([command]) == 2
    report = capsys.readouterr()
    assert "Library parsing failures" in report.err and "Components excluded from export" not in report.out
    assert len(calls) == 1 and calls[0].closed
    assert destination.read_bytes() == before
    assert set(destination.parent.iterdir()) == {destination}
    logs = "\n".join(file.read_text(encoding="utf-8") for file in (export_config.parent / "logs").glob("*.log"))
    assert "Resistors.PcbLib" in logs and re.search(r"Part PK: +20", logs)


def test_no_eligible_parts_when_all_exact_models_are_missing(
    export_dataset, source_dataset, export_config, library_reader, capsys,
):
    assert main(["sync"]) == 0
    capsys.readouterr()
    destination = load_config(export_config).sync.output
    before = destination.read_bytes()
    library_reader.entries["Resistors.PcbLib"] = ["OtherFootprint"]
    assert main(["sync"]) == 2
    report = capsys.readouterr()
    assert "No eligible components remain" in report.err
    assert "Missing footprints: 2" in report.out
    assert destination.read_bytes() == before


def test_interruption_keeps_collected_validation_details(
    export_config, source_dataset, export_dataset, monkeypatch, capsys,
):
    parameters = dict(export_dataset.parameters)
    parameters[20] = {key: value for key, value in parameters[20].items() if key != 10}
    source_dataset.return_value = replace(export_dataset, parameters=parameters)
    monkeypatch.setattr("inventree_sync.cli.Reporter.progress", Mock(side_effect=KeyboardInterrupt))
    assert main(["sync"]) == 2
    assert "Operation cancelled." in capsys.readouterr().err
    log = next((export_config.parent / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert re.search(r"Part PK: +20", log) and "Missing Altium parameters" in log
    assert "No replacement performed" in log and "Operation cancelled." in log
