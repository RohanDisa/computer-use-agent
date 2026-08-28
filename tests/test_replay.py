"""Replay, end to end, against the offline fixture.

These are the tests that back the central claim: a recorded artifact executes
deterministically, without a model, and each of the four outcome classes is
reachable and distinguishable.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from capability.errors import ParamValidationError
from capability.evidence.logger import RunLogger, new_run_id
from capability.replay.engine import ReplayEngine, coerce_output, replay
from capability.replay.injection import FaultInjector, UnknownFault
from capability.schema.artifact import OutputSpec, RiskLevel
from capability.schema.results import ErrorClass, ReplayStatus
from capability.store import load_artifact

ARTIFACT_PATH = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "parabank.read_account_activity.v1.json"

GOOD_PARAMS = {"username": "john", "password": "demo", "account_id": "13566"}


@pytest.fixture(scope="session")
def activity_artifact():
    return load_artifact(ARTIFACT_PATH)


@pytest.fixture
def replay_against(fixture_site, tmp_path):
    """Run any artifact against the fixture site, with its origin rebased onto it."""

    def go(artifact, params=None, **kwargs):
        return replay(
            artifact,
            params if params is not None else GOOD_PARAMS,
            base_url=fixture_site.base_url,
            evidence_root=tmp_path / "evidence",
            headless=True,
            trace=False,
            **kwargs,
        )

    return go


@pytest.fixture
def run(activity_artifact, replay_against):
    def go(params=None, **kwargs):
        return replay_against(activity_artifact, params, **kwargs)

    return go


# -- the happy path ---------------------------------------------------------


def test_a_recorded_artifact_replays_without_a_model(run) -> None:
    result = run()
    assert result.status is ReplayStatus.SUCCESS, result.summary_line()
    assert result.ok
    assert result.steps_executed == result.steps_total == 5
    assert result.failure is None


def test_outputs_are_extracted_and_typed(run) -> None:
    result = run()
    assert result.outputs == {"balance": 2345.67, "account_type": "CHECKING"}
    assert isinstance(result.outputs["balance"], float), "currency must arrive parsed, not as a string"


def test_the_run_leaves_a_reviewable_evidence_directory(run) -> None:
    result = run()
    evidence = Path(result.evidence_dir)
    assert evidence.name.startswith("replay-success-")

    events = [json.loads(line) for line in (evidence / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "run_start" and kinds[-1] == "run_end"
    assert kinds.count("step") == 5
    assert "checkpoint" in kinds and "output" in kinds

    saved = json.loads((evidence / "result.json").read_text(encoding="utf-8"))
    assert saved["status"] == "success"
    assert saved["outputs"]["balance"] == 2345.67


def test_every_step_is_recorded_with_the_rung_it_resolved_on(run) -> None:
    result = run()
    by_id = {r.step_id: r for r in result.step_records}
    assert by_id["type_username"].matched_rung.value == "role_name"
    assert by_id["submit_login"].checkpoint_passed is True
    assert by_id["open"].matched_rung is None, "a navigate step resolves nothing"


def test_two_identical_runs_take_identical_paths(run) -> None:
    """Determinism is the property that makes this callable from production."""
    first, second = run(), run()

    def path(result):
        return [(r.step_id, r.action, r.matched_rung, r.checkpoint_passed) for r in result.step_records]

    assert path(first) == path(second)
    assert first.outputs == second.outputs
    assert first.status is second.status
    assert first.run_id != second.run_id, "each run is still separately auditable"


# -- parameterisation -------------------------------------------------------


def test_the_account_is_a_parameter_not_a_recorded_constant(run) -> None:
    """The same artifact, a different account, no re-recording."""
    result = run({**GOOD_PARAMS, "account_id": "13677"})
    assert result.status is ReplayStatus.SUCCESS
    assert result.outputs["balance"] == 100.0
    assert result.outputs["account_type"] == "SAVINGS"


def test_bad_params_fail_before_the_browser_opens(activity_artifact, tmp_path) -> None:
    opened = []

    engine = ReplayEngine(
        activity_artifact,
        lambda: opened.append(1),
        logger=RunLogger(tmp_path),
        run_id="x",
        evidence_dir=tmp_path,
    )
    with pytest.raises(ParamValidationError) as exc:
        engine.run({"username": "john", "account_id": "no-such-format"})

    assert opened == [], "a browser must not be launched to discover a missing argument"
    message = str(exc.value)
    assert "password" in message and "account_id" in message, "all errors at once, not one per attempt"


# -- business outcomes ------------------------------------------------------


def test_a_declared_business_outcome_is_a_result_not_a_failure(run) -> None:
    result = run({**GOOD_PARAMS, "account_id": "99999999"})

    assert result.status is ReplayStatus.BUSINESS_OUTCOME
    assert result.ok, "the capability answered the question it was asked"
    assert result.failure is None
    assert result.outcome is not None
    assert result.outcome.code == "ACCOUNT_NOT_FOUND"
    assert "does not exist" in result.outcome.detected_by
    assert result.outcome.evidence, "an outcome is evidenced like anything else"


def test_a_business_outcome_directory_says_so(run) -> None:
    result = run({**GOOD_PARAMS, "account_id": "99999999"})
    assert Path(result.evidence_dir).name.startswith("replay-business-outcome-")


# -- hard failures ----------------------------------------------------------


def test_a_session_that_expires_mid_run_is_a_hard_failure_with_evidence(run) -> None:
    result = run(inject=("session_timeout",), inject_at=4)

    assert result.status is ReplayStatus.FAILED
    assert not result.ok
    assert result.failure is not None
    assert result.failure.error_class is ErrorClass.HARD_FAILURE
    assert result.failure.step_index == 4
    assert result.failure.evidence, "a hard failure must be debuggable from the evidence alone"
    assert Path(result.evidence_dir).name.startswith("replay-hard-failure-")


def test_an_injected_server_error_is_a_hard_failure(run) -> None:
    result = run(inject=("server_error",), inject_at=4)
    assert result.status is ReplayStatus.FAILED
    assert result.failure.error_class is ErrorClass.HARD_FAILURE


def test_a_target_that_never_renders_escalates_rather_than_guessing(run) -> None:
    """Ladder exhaustion is a stuck session, not a crash. Nobody on call ends it."""
    result = run(inject=("element_missing",), inject_at=3)
    assert result.status is ReplayStatus.ESCALATED
    assert result.failure is not None
    assert result.failure.error_class is ErrorClass.ESCALATE
    assert result.failure.step_index == 3
    assert "log in" in result.failure.message.lower() or "resolve" in result.failure.message.lower()
    assert Path(result.evidence_dir).name.startswith("replay-escalated-")
    request = json.loads((Path(result.evidence_dir) / "intervention_request.json").read_text(encoding="utf-8"))
    assert request["reason"] == "unrecoverable"


def test_a_slow_application_is_not_a_broken_one(run) -> None:
    """Actionability waiting absorbs latency; only the run gets slower."""
    result = run(inject=("slow_load",))
    assert result.status is ReplayStatus.SUCCESS


def test_unknown_faults_are_rejected_by_name() -> None:
    with pytest.raises(UnknownFault) as exc:
        FaultInjector(faults=("melt_the_cpu",))
    assert "session_timeout" in str(exc.value), "the error should list what is available"


# -- escalation -------------------------------------------------------------


def test_a_risky_step_in_unattended_mode_stops_before_acting(replay_against, activity_artifact) -> None:
    risky = activity_artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY  # as if submitting the form were irreversible

    result = replay_against(risky, mode="unattended")

    assert result.status is ReplayStatus.ESCALATED
    assert result.steps_executed == 4, "it stopped at the risky step, not after it"
    assert result.failure is not None and result.failure.error_class is ErrorClass.ESCALATE
    assert "RISKY" in result.failure.message and "unattended" in result.failure.message


def test_an_escalation_writes_a_request_a_human_could_act_on(replay_against, activity_artifact) -> None:
    risky = activity_artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    result = replay_against(risky, mode="unattended")
    request = json.loads(Path(result.intervention_ref).read_text(encoding="utf-8"))

    assert request["reason"] == "risky_action"
    assert request["step_index"] == 3
    assert "Log In" in request["step_description"]
    assert request["session_ref"].startswith("http://127.0.0.1:"), "the live session, not a new one"
    assert request["screenshot"], "a human should not have to imagine the screen"


def test_the_same_risky_step_proceeds_when_attended(replay_against, activity_artifact) -> None:
    risky = activity_artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    result = replay_against(risky, mode="attended")
    assert result.status is ReplayStatus.SUCCESS


# -- determinism guarantee --------------------------------------------------


def test_replay_package_imports_no_llm() -> None:
    """The claim is that no model sits in the decision loop. This checks it.

    An import scan rather than a promise in a README, because the promise is the
    thing a future change would quietly break.
    """
    banned = {"openai", "anthropic", "langchain", "langgraph", "litellm", "transformers", "groq"}
    package = Path(__file__).resolve().parents[1] / "capability" / "replay"

    offenders: list[str] = []
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.split(".")[0] in banned:
                    offenders.append(f"{path.name}: {name}")

    assert offenders == [], f"the replay path must not import a model client: {offenders}"


def test_no_sleeps_in_the_replay_path() -> None:
    """Waiting is the driver's job, with a bounded timeout. Sleeping is guessing.

    ``injection.py`` is exempt: simulating a slow network is the one case where a
    delay is the subject rather than a workaround.
    """
    package = Path(__file__).resolve().parents[1] / "capability" / "replay"
    offenders = [
        path.name
        for path in package.rglob("*.py")
        if path.name != "injection.py" and "time.sleep" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


# -- output coercion --------------------------------------------------------


@pytest.mark.parametrize(
    "raw,type_,transform,expected",
    [
        ("$2,345.67", "currency", "currency", 2345.67),
        ("  $100.00 ", "currency", "currency", 100.0),
        ("-$45.10", "currency", "currency", -45.10),
        ("42", "integer", "number", 42),
        ("Balance: 17.5 USD", "number", "number", 17.5),
        ("CHECKING", "string", "text", "CHECKING"),
        ("  spaced   out ", "string", "text", "spaced out"),
        ("Yes", "boolean", "text", True),
        ("no", "boolean", "text", False),
    ],
)
def test_output_coercion(raw, type_, transform, expected, artifact) -> None:
    spec = OutputSpec(
        name="value",
        type=type_,
        description="",
        extract=artifact.outputs[0].extract,
        transform=transform,
        required=False,
    )
    assert coerce_output(raw, spec) == expected


def test_close_driver_false_finishes_trace_and_leaves_the_window(activity_artifact, tmp_path) -> None:
    """A headed keep-browser run must flush the trace without killing Chromium."""

    class Probe:
        def __init__(self) -> None:
            self.closed = 0
            self.traced = 0

        def close(self) -> None:
            self.closed += 1

        def finish_trace(self) -> None:
            self.traced += 1

        def navigate(self, url: str) -> None:
            raise RuntimeError("stop before a real browser")

    probe = Probe()
    engine = ReplayEngine(
        activity_artifact,
        lambda: probe,
        logger=RunLogger(tmp_path),
        run_id="keep-browser",
        evidence_dir=tmp_path,
        close_driver=False,
    )
    result = engine.run(GOOD_PARAMS)
    assert result.status is ReplayStatus.FAILED
    assert probe.traced == 1
    assert probe.closed == 0
