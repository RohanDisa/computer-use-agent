"""The command line surface. Fast tests only -- no browser is launched here."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from capability.cli import EXIT_BAD_INVOCATION, EXIT_CODES, _load_env, _params, main
from capability.discovery.llm import KEY_FOR
from capability.schema.results import ReplayStatus

ARTIFACT = str(Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "parabank.read_account_activity.v1.json")


def test_a_local_env_file_is_read(tmp_path, monkeypatch) -> None:
    """A .env nobody loads is worse than no .env: it looks configured and is not."""
    (tmp_path / ".env").write_text("LLM_PROVIDER=anthropic\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)

    _load_env()

    assert os.environ["LLM_PROVIDER"] == "anthropic"


def test_an_exported_variable_beats_the_env_file(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("LLM_PROVIDER=anthropic\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "openai")

    _load_env()

    assert os.environ["LLM_PROVIDER"] == "openai"


def test_the_commands_that_need_no_key_say_so_when_there_is_none(monkeypatch, capsys) -> None:
    """Replay must never be blocked by a missing model key. It has no model in it."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["validate", "--artifact", ARTIFACT]) == 0


def test_validate_reports_the_shape_of_an_artifact(capsys) -> None:
    assert main(["validate", "--artifact", ARTIFACT]) == 0
    out = capsys.readouterr().out
    assert "parabank.read_account_activity v1" in out
    assert "password*" in out, "sensitive parameters must be visibly marked"
    assert "ACCOUNT_NOT_FOUND" in out


def test_validate_rejects_a_file_that_is_not_an_artifact(tmp_path, capsys) -> None:
    bad = tmp_path / "nope.json"
    bad.write_text(json.dumps({"schema_version": "1.0", "capability_id": "x"}), encoding="utf-8")
    assert main(["validate", "--artifact", str(bad)]) == EXIT_BAD_INVOCATION
    assert "invalid" in capsys.readouterr().err


def test_bad_params_are_rejected_before_anything_runs(capsys) -> None:
    code = main(["replay", "--artifact", ARTIFACT, "--fixture", "--params", '{"username":"john"}'])
    assert code == EXIT_BAD_INVOCATION
    assert "password" in capsys.readouterr().err


def test_params_can_come_from_a_file_so_credentials_stay_out_of_shell_history(tmp_path) -> None:
    path = tmp_path / "params.json"
    path.write_text('{"username": "john", "password": "demo"}', encoding="utf-8")
    assert _params(f"@{path}") == {"username": "john", "password": "demo"}
    assert _params(path=path) == {"username": "john", "password": "demo"}


def test_powershell_stripped_json_points_at_the_file_flag() -> None:
    """PowerShell turns '{"a":1}' into '{a:1}' before the process sees it."""
    with pytest.raises(SystemExit, match="params-file"):
        _params("{username:john}")


@pytest.mark.parametrize(
    "status,code",
    [
        (ReplayStatus.SUCCESS, 0),
        (ReplayStatus.FAILED, 1),
        (ReplayStatus.BUSINESS_OUTCOME, 2),
        (ReplayStatus.ESCALATED, 3),
    ],
)
def test_exit_codes_let_a_caller_branch_without_parsing_output(status, code) -> None:
    assert EXIT_CODES[status] == code


def test_success_and_business_outcome_are_distinguishable_but_both_non_failing() -> None:
    ok = {EXIT_CODES[ReplayStatus.SUCCESS], EXIT_CODES[ReplayStatus.BUSINESS_OUTCOME]}
    assert EXIT_CODES[ReplayStatus.FAILED] not in ok
    assert len(ok) == 2, "a caller that cares about the difference can see it"


# -- discovery and handoff --------------------------------------------------


def test_discover_without_a_key_says_what_to_do_about_it(tmp_path, monkeypatch, capsys) -> None:
    """The failure mode of a missing key should be a sentence, not a traceback.

    The keys come from the provider table rather than a list written out here, so
    that registering a new provider cannot quietly leave this test passing for the
    wrong reason -- one stray key in the environment and it stops testing anything.

    Run from an empty directory, because ``main`` loads a ``.env`` from the working
    directory and the repository has one. Deleting the variables is not enough when
    the thing under test puts them back.
    """
    for env in KEY_FOR.values():
        monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.chdir(tmp_path)

    code = main(["discover", "--goal", "read a balance", "--url", "http://localhost:8080/parabank/index.htm"])
    err = capsys.readouterr().err

    assert code == EXIT_BAD_INVOCATION
    assert "no LLM provider configured" in err
    assert "ANTHROPIC_API_KEY" in err and "OPENAI_API_KEY" in err


def test_discover_needs_somewhere_to_start(capsys) -> None:
    assert main(["discover", "--goal", "do a thing"]) == EXIT_BAD_INVOCATION
    assert "--url or --fixture" in capsys.readouterr().err


def test_attach_rejects_something_that_is_not_a_session(capsys) -> None:
    assert main(["attach", "--session", "yesterday"]) == EXIT_BAD_INVOCATION
    assert "attachable session reference" in capsys.readouterr().err


def test_the_operator_channel_is_off_unless_asked_for() -> None:
    """An unattended run must not block on a prompt nobody is reading."""
    from capability.cli import _escalator, build_parser

    args = build_parser().parse_args(["replay", "--artifact", ARTIFACT])
    assert args.operator == "none"
    assert _escalator(args) is None

    args = build_parser().parse_args(["replay", "--artifact", ARTIFACT, "--operator", "console"])
    assert type(_escalator(args)).__name__ == "ConsoleEscalator"


def test_guardrails_are_on_unless_explicitly_disabled() -> None:
    from capability.cli import build_parser

    for command in (["replay", "--artifact", ARTIFACT], ["discover", "--goal", "g", "--fixture"]):
        args = build_parser().parse_args(command)
        assert args.no_safety is False, "safety must be opt-out, never opt-in"
