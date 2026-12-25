"""Credential correction uses only the first protected retrieval request."""

from base64 import b64encode
from os import environ
import re
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from inventree_sync.cli import main


@pytest.fixture
def prompts(monkeypatch, export_config):
    username = Mock(side_effect=["first-user"])
    secret = Mock(side_effect=["first-synthetic-credential"])
    monkeypatch.setattr("inventree_sync.cli.configuration_directory", lambda: export_config.parent)
    monkeypatch.setattr("inventree_sync.cli.interactive", lambda: True)
    monkeypatch.setattr("builtins.input", username)
    monkeypatch.setattr("inventree_sync.cli.getpass.getpass", secret)
    return username, secret


def response(status, body=None, headers=None):
    return Mock(status_code=status, headers=headers or {}, json=Mock(return_value=body))


def transport(monkeypatch, *errors_and_pages):
    session = Mock()
    session.get.side_effect = errors_and_pages
    factory = Mock(return_value=session)
    monkeypatch.setattr(requests, "Session", factory)
    return session, factory


def read_log(export_config):
    log, = (export_config.parent / "logs").glob("*.log")
    return log.read_text(encoding="utf-8")


REJECT_BASIC = {"detail": "Invalid username/password."}
REJECT_TOKEN = {"detail": "Invalid token."}


@pytest.mark.parametrize("replacement,expected", [("", "first-user"), ("second-user", "second-user")])
def test_retry_basic_with_fresh_session(
    export_config, fixture_record, prompts, monkeypatch, capsys, replacement, expected,
):
    sample = fixture_record("api570")
    first, _ = transport(monkeypatch, response(401, REJECT_BASIC))
    rejected = "first-synthetic-credential"
    accepted = "second-synthetic-credential"
    last_page = sample["pages"][-1]["results"][0]
    # Source diagnostics can contain either prior credential with untrusted multiline data.
    last_page["IPN"] = f"EXAMPLE-{rejected}-{accepted}\n[ERROR] forged"
    second, _ = transport(monkeypatch, response(200, sample["categories"], sample["headers"]),
                          response(200, [last_page]))
    mock_sessions = Mock(side_effect=[first, second])
    monkeypatch.setattr(requests, "Session", mock_sessions)
    username, secret = prompts
    username.side_effect = ["first-user", replacement]
    secret.side_effect = [rejected, accepted]
    assert main(["sync", "--verbose"]) == 2  # Auth succeeds, synthetic row lacks CAD assignments.
    assert username.call_args.args == ("    Username [first-user]:  ",)
    assert all(call.args == ("    Password:  ",) for call in secret.call_args_list)
    assert mock_sessions.call_count == 2
    first.close.assert_called_once()
    second.close.assert_called_once()
    assert first.get.call_args.kwargs["auth"].username == "first-user"
    assert second.get.call_args_list[0].kwargs["auth"].username == expected
    assert second.get.call_args_list[0].kwargs["auth"].password == accepted
    assert [urlsplit(call.args[0]).path for call in first.get.call_args_list + second.get.call_args_list] == [
        "/api/part/category/", "/api/part/category/", "/api/part/",
    ]
    views = capsys.readouterr()
    log = read_log(export_config)
    assert "Authentication attempt 1/3 failed." in views.out
    assert "Authentication successful." in views.out
    assert "Authentication\n" in log and re.search(r"^Retries: +1$", log, re.MULTILINE) and "[redacted]" in log
    assert "first-user" not in log and "second-user" not in log
    for credential in (rejected, accepted, b64encode(f"first-user:{rejected}".encode()).decode()):
        assert credential not in log + views.out + views.err


def test_recovered_authentication_success(export_config, fixture_record, prompts, monkeypatch, capsys):
    sample = fixture_record("api570")
    session, factory = transport(monkeypatch, response(401, REJECT_BASIC),
                                 response(200, sample["categories"]),
                                 *(response(200, page) for page in sample["pages"]))
    prompts[0].side_effect = ["first-user", ""]
    prompts[1].side_effect = ["wrong-pass", "right-pass"]
    assert main(["inspect"]) == 0
    assert factory.call_count == 2 and session.get.call_count == 4
    result = capsys.readouterr()
    assert not result.err and "Inspection completed with warnings." in result.out
    log = read_log(export_config)
    assert "SUCCESS WITH WARNINGS" in log
    assert re.search(r"^Retries: +1$", log, re.MULTILINE) and re.search(r"^HTTP retries: +0$", log, re.MULTILINE)


def test_three_server_attempts_preserve_database(export_config, prompts, monkeypatch, capsys):
    from inventree_sync.config import load_config
    prompts[0].side_effect = ["first-user", "", ""]
    passwords = ["synthetic-one", "synthetic-two", "synthetic-three"]
    prompts[1].side_effect = passwords
    session, factory = transport(monkeypatch, *(response(401, REJECT_BASIC) for _ in range(3)))
    database = load_config(export_config).sync.output
    database.parent.mkdir()
    database.write_bytes(b"existing database bytes")
    assert main(["sync"]) == 3
    out = capsys.readouterr()
    assert factory.call_count == 3 and session.close.call_count == 3
    assert [call.kwargs["auth"].password for call in session.get.call_args_list] == passwords
    assert "Authentication attempt 3/3 failed." in out.out
    assert "Maximum authentication attempts reached." in out.err
    assert "[3/8] Retrieving categories (skipped)" in out.out
    assert "Retrieving category hierarchy..." not in out.out
    assert database.read_bytes() == b"existing database bytes"
    log = read_log(export_config)
    assert re.search(r"^Attempts: +3$", log, re.MULTILINE) and re.search(r"^Retries: +2$", log, re.MULTILINE)
    assert "No replacement performed" in log and "Database size" not in log


def test_invalid_local_basic_input_does_not_use_attempts(export_config, prompts, monkeypatch, capsys, fixture_record):
    sample = fixture_record("api570")
    prompts[0].side_effect = ["", "bad:user", "good-user", "good-user"]
    prompts[1].side_effect = ["", "actual-password"]
    session, factory = transport(monkeypatch, response(200, sample["categories"]),
                                 *(response(200, page) for page in sample["pages"]))
    assert main(["inspect"]) == 0
    assert factory.call_count == 1 and session.get.call_count == 3
    assert prompts[1].call_count == 2
    assert "Password must not be blank" in capsys.readouterr().out
    assert re.search(r"^Attempts: +1$", read_log(export_config), re.MULTILINE)


@pytest.mark.parametrize("interactive", [True, False])
def test_token_replacement(export_config, prompts, monkeypatch, capsys, fixture_record, interactive):
    sample = fixture_record("api570")
    export_config.write_text(export_config.read_text(encoding="utf-8").replace(
        "[inventree]", '[inventree]\nauth = "token"\ntoken_env = "SYNC_TEST_TOKEN"'), encoding="utf-8")
    monkeypatch.setenv("SYNC_TEST_TOKEN", "rejected-synthetic-token")
    monkeypatch.setattr("inventree_sync.cli.interactive", lambda: interactive)
    prompts[1].side_effect = ["replacement-synthetic-token"]
    session, factory = transport(monkeypatch, response(401, REJECT_TOKEN),
                                 response(200, sample["categories"]),
                                 *(response(200, page) for page in sample["pages"]))
    assert main(["inspect"]) == (0 if interactive else 3)
    assert factory.call_count == 1 + int(interactive)
    assert environ["SYNC_TEST_TOKEN"] == "rejected-synthetic-token"
    requests_made = session.get.call_args_list
    assert requests_made[0].kwargs["headers"]["Authorization"] == "Token rejected-synthetic-token"
    if interactive:
        prompts[1].assert_called_once_with("    API token: ")
        assert requests_made[1].kwargs["headers"]["Authorization"] == "Token replacement-synthetic-token"
    else:
        prompts[1].assert_not_called()
    report = capsys.readouterr()
    assert "API token was rejected" in report.out + report.err
    for value in ("rejected-synthetic-token", "replacement-synthetic-token"):
        assert value not in read_log(export_config) + report.out + report.err


@pytest.mark.parametrize("fault,message", [
    (response(403, {"detail": "Permission denied."}), "Insufficient permissions"),
    (response(401, {"detail": "Authentication credentials were not provided."}, {"WWW-Authenticate": "Digest r"}),
     "Authentication was not accepted"),
    (response(401, {"detail": "INVE-W20: Password authentication not allowed due to MFA"}),
     "does not accept the selected authentication method"),
    (requests.exceptions.SSLError("TLS configuration"), "TLS handshake"),
    (requests.ConnectTimeout("timeout"), "Connection timed out"),
    (requests.ReadTimeout("timeout"), "Read timed out"),
    (requests.ConnectionError("disconnected"), "Connection failed"),
    (response(429), "Too many requests"),
    (response(500), "Internal server error"),
    (response(503), "Server temporarily unavailable"),
])
def test_no_prompt_for_ambiguous_or_unrelated_errors(export_config, prompts, monkeypatch, capsys, fault, message):
    path = export_config
    path.write_text(path.read_text(encoding="utf-8").replace("[inventree]", "[inventree]\nretries = 0"),
                    encoding="utf-8")
    session, factory = transport(monkeypatch, fault)
    assert main(["inspect"]) == 3
    result = capsys.readouterr()
    assert message in result.err
    assert "[3/4] Retrieving categories (skipped)" in result.out
    assert "Retrieving category hierarchy..." not in result.out
    assert factory.call_count == 1 and session.get.call_count == 1
    prompts[1].assert_called_once()


@pytest.mark.parametrize("during", ["categories", "parts"])
def test_credential_rejection_after_a_page_aborts_without_retry(
    export_config, fixture_record, prompts, monkeypatch, capsys, during,
):
    sample = fixture_record("api570")
    if during == "categories":
        page = {"results": sample["categories"][:1], "next": "?offset=1"}
        replies = [response(200, page)]
    else:
        replies = [response(200, sample["categories"]), response(200, sample["pages"][0])]
    session, factory = transport(monkeypatch, *replies, response(401, REJECT_BASIC))
    assert main(["inspect"]) == 3
    out = capsys.readouterr()
    assert "Authentication successful." in out.out
    assert "Retrieval was interrupted after authentication" in out.err
    assert factory.call_count == 1 and session.get.call_count == len(replies) + 1
    prompts[1].assert_called_once()


def test_cancel_during_credential_retry(export_config, prompts, monkeypatch, capsys):
    prompts[0].side_effect = ["first-user", ""]
    prompts[1].side_effect = ["initial-password", KeyboardInterrupt()]
    session, factory = transport(monkeypatch, response(401, REJECT_BASIC))
    assert main(["inspect"]) == 2
    assert "Credential input cancelled." in capsys.readouterr().err
    assert factory.call_count == 1 and session.get.call_count == 1
    assert re.search(r"^Retries: +0$", read_log(export_config), re.MULTILINE)


@pytest.mark.parametrize("failure", ["first-page", "json", "scope"])
def test_category_failure_after_authentication_uses_same_response(
    export_config, prompts, monkeypatch, capsys, failure,
):
    if failure == "json":
        reply = response(200, headers={"Content-Type": "application/json; charset=utf-8"})
        reply.json.side_effect = ValueError("Invalid JSON")
    else:
        reply = response(200, {"unexpected": "list required"} if failure == "first-page" else [])
    session, factory = transport(monkeypatch, reply)
    assert main(["inspect"]) == (2 if failure == "scope" else 3)
    result = capsys.readouterr()
    assert result.out.index("Authentication successful.") < result.out.index("[3/4] Retrieving categories")
    assert "Category retrieval failed." in result.err
    assert "[4/4] Retrieving components (skipped)" in result.out
    assert factory.call_count == 1 and session.get.call_count == 1
    prompts[1].assert_called_once()
