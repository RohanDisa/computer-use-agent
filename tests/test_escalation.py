"""Escalation: stop safely, hand over the session that is already open, resume on it.

The claim being tested is specific. Not "the run stops and someone is notified" --
that is easy and nearly useless. The claim is that a second process can attach to the
paused run's browser, fix the thing that stopped it, and hand it back, with the
automation provably unable to act in the meantime.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from capability.errors import ControlTransferError, NotHoldingControl
from capability.escalation import (
    AbortingEscalator,
    ConsoleEscalator,
    ControlGate,
    ControlToken,
    ScriptedEscalator,
    attach,
    attach_in_thread,
)
from capability.drivers.base import ActionRequest
from capability.schema.artifact import (
    ActionType,
    Fingerprint,
    RiskLevel,
    Step,
    Strategy,
    Target,
    TargetCandidate,
)
from capability.schema.control import ControlState, Holder
from capability.schema.results import ReplayStatus

ARTIFACTS = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
PARAMS = {"username": "john", "password": "demo", "account_id": "13566"}


@pytest.fixture
def artifact():
    from capability.store import load_artifact

    return load_artifact(ARTIFACTS / "parabank.read_account_activity.v1.json")


def request_for(action=ActionType.CLICK) -> ActionRequest:
    return ActionRequest(action=action, location="http://localhost:8080/parabank/index.htm")


def with_ambiguous_balance_read(artifact):
    """After login, two overview cells share the accessible name $2,345.67.

    Replacing the last step with a role_name-only read of that amount is how replay
    is forced to see an ambiguous target rather than a missing one.
    """
    clone = artifact.model_copy(deep=True)
    clone.steps[4] = Step(
        id="read_balance_cell",
        index=4,
        action=ActionType.READ,
        target=Target(
            description="the $2,345.67 cell",
            candidates=[
                TargetCandidate(
                    strategy=Strategy.ROLE_NAME,
                    role="cell",
                    name="$2,345.67",
                    name_match="exact",
                    confidence=0.9,
                )
            ],
            fingerprint=Fingerprint(role="cell", name="$2,345.67"),
        ),
    )
    return clone


# -- the token --------------------------------------------------------------


def test_the_happy_path_of_a_handoff() -> None:
    token = ControlToken()
    assert token.holder is Holder.AUTOMATION

    token.request_handoff(note="cannot resolve the submit button")
    assert token.holder is Holder.NOBODY, "between the ask and the accept, nobody drives"

    token.accept("alice")
    assert token.holder is Holder.HUMAN

    token.release("alice", "clicked it manually")
    token.resume()
    assert token.holder is Holder.AUTOMATION
    assert [t.to_state for t in token.transitions] == [
        ControlState.PENDING_HANDOFF,
        ControlState.HUMAN_CONTROL,
        ControlState.RESUMING,
        ControlState.AUTOMATION_CONTROL,
    ]


def test_illegal_transitions_raise_rather_than_being_tolerated() -> None:
    token = ControlToken()
    with pytest.raises(ControlTransferError):
        token.accept("alice")  # nobody asked for a handoff

    token.abort("alice", "giving up")
    with pytest.raises(ControlTransferError) as exc:
        token.request_handoff()
    assert "aborted" in str(exc.value)


def test_the_gate_refuses_automation_while_a_human_holds_the_session() -> None:
    """The point of the token: the automation cannot race the person fixing things."""
    token = ControlToken()
    gate = ControlGate(token)

    gate.check(request_for())  # fine, automation holds it

    token.request_handoff()
    with pytest.raises(NotHoldingControl) as exc:
        gate.check(request_for())
    assert "pending_handoff" in str(exc.value)

    token.accept("alice")
    with pytest.raises(NotHoldingControl):
        gate.check(request_for())

    token.release("alice")
    token.resume()
    gate.check(request_for())  # and it works again afterwards


def test_the_ledger_records_what_moved(fixture_site, tmp_path) -> None:
    token = ControlToken()
    token.request_handoff()
    token.accept("alice")
    token.note("url_change", "operator navigated", "index.htm", "overview.htm")
    token.release("alice", "logged in by hand")
    token.resume()

    kinds = [a["kind"] for a in token.audit()]
    assert kinds.count("control_transition") == 4
    assert "url_change" in kinds


# -- the console operator ---------------------------------------------------


def test_the_console_tells_the_operator_how_to_reach_the_live_session(capsys) -> None:
    from capability.schema.control import InterventionRequest

    request = InterventionRequest(
        run_id="r1", capability_id="parabank.x", goal="do the thing", step_index=3,
        step_description="click Submit", reason="risky_action",
        observed_state="http://localhost:8080/parabank/transfer.htm",
        session_ref="http://127.0.0.1:9222", suggested_action="this moves money",
    )
    lines: list[str] = []
    escalator = ConsoleEscalator(prompt_input=lambda _: "clicked it myself", stream=_Collector(lines))

    handoff = escalator.escalate(request, driver=None)

    printed = "\n".join(lines)
    assert "HANDOFF REQUESTED -- risky action" in printed
    assert "this moves money" in printed
    assert "capability attach --session http://127.0.0.1:9222" in printed
    assert "IS this run's session" in printed
    assert handoff.resumed and handoff.note == "clicked it myself"


def test_an_operator_can_abort(capsys) -> None:
    from capability.schema.control import InterventionRequest

    request = InterventionRequest(
        run_id="r1", capability_id="parabank.x", goal="g", step_index=0,
        step_description="s", reason="stuck", observed_state="about:blank",
        session_ref="http://127.0.0.1:9222",
    )
    escalator = ConsoleEscalator(prompt_input=lambda _: "abort", stream=_Collector([]))
    handoff = escalator.escalate(request, driver=None)

    assert not handoff.resumed and handoff.aborted
    assert escalator.token.state is ControlState.ABORTED


class _Collector:
    def __init__(self, sink: list[str]) -> None:
        self.sink = sink

    def write(self, text: str) -> None:
        if text.strip():
            self.sink.append(text.rstrip("\n"))

    def flush(self) -> None:
        pass


# -- escalation inside a real run -------------------------------------------


def test_a_risky_step_hands_over_and_the_run_continues(artifact, fixture_site, tmp_path) -> None:
    """Unattended + risky = stop and ask. If the human says go, the run finishes."""
    from capability.replay.engine import replay

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY  # the login submit

    escalator = ScriptedEscalator(handler=lambda req, drv: (True, "approved by the duty operator"))
    result = replay(
        risky, PARAMS, base_url=fixture_site.base_url, mode="unattended",
        escalator=escalator, evidence_root=tmp_path / "evidence", trace=False,
    )

    assert result.status is ReplayStatus.SUCCESS, result.summary_line()
    assert len(escalator.seen) == 1
    assert escalator.seen[0].reason == "risky_action"
    assert escalator.token.state is ControlState.AUTOMATION_CONTROL


def test_after_resume_a_live_risky_click_is_allowed(artifact, fixture_site, tmp_path) -> None:
    """MERIDIAN posts are risky in the live YAML as well as the artifact.

    Without flipping the gate after a human says go, resume would re-block the click.
    """
    from capability.replay.engine import replay
    from capability.safety.risk import RiskPolicy, RiskRule

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY
    policy = RiskPolicy(
        rules=(
            RiskRule(
                id="every_click",
                risk=RiskLevel.RISKY,
                action="click",
                reason="test: every click is irreversible",
            ),
        ),
        default=RiskLevel.SAFE,
        default_submit=RiskLevel.RISKY,
        submit_indicators=("submit",),
    )
    result = replay(
        risky,
        PARAMS,
        base_url=fixture_site.base_url,
        mode="unattended",
        escalator=ScriptedEscalator(handler=lambda req, drv: (True, "approved")),
        risk_policy=policy,
        evidence_root=tmp_path / "evidence",
        trace=False,
    )
    assert result.status is ReplayStatus.SUCCESS, result.summary_line()


def test_nobody_on_call_means_the_run_ends_escalated(artifact, fixture_site, tmp_path) -> None:
    from capability.replay.engine import replay

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    result = replay(
        risky, PARAMS, base_url=fixture_site.base_url, mode="unattended",
        escalator=AbortingEscalator(), evidence_root=tmp_path / "evidence", trace=False,
    )

    assert result.status is ReplayStatus.ESCALATED
    assert "escalated" in Path(result.evidence_dir).name


def test_an_ambiguous_target_escalates_when_an_operator_is_on_call(artifact, fixture_site, tmp_path) -> None:
    """Two matches is stuck, not a guess. Unattended replay offers the live session."""
    from capability.replay.engine import replay

    seen: list[str] = []

    def handler(request, driver):
        seen.append(request.reason)
        return True, "operator saw two matching cells"

    result = replay(
        with_ambiguous_balance_read(artifact),
        PARAMS,
        base_url=fixture_site.base_url,
        mode="unattended",
        escalator=ScriptedEscalator(handler=handler),
        evidence_root=tmp_path / "evidence",
        trace=False,
    )

    assert seen == ["resolution_failed"]
    assert result.status is ReplayStatus.ESCALATED
    assert result.failure is not None
    assert "ambiguous" in result.failure.message.lower()
    request = json.loads((Path(result.evidence_dir) / "intervention_request.json").read_text(encoding="utf-8"))
    assert request["reason"] == "resolution_failed"


def test_an_ambiguous_target_without_an_operator_stops_the_same_way_as_nobody_on_call(
    artifact, fixture_site, tmp_path
) -> None:
    from capability.replay.engine import replay

    result = replay(
        with_ambiguous_balance_read(artifact),
        PARAMS,
        base_url=fixture_site.base_url,
        mode="unattended",
        escalator=AbortingEscalator(),
        evidence_root=tmp_path / "evidence",
        trace=False,
    )

    assert result.status is ReplayStatus.ESCALATED
    request = json.loads((Path(result.evidence_dir) / "intervention_request.json").read_text(encoding="utf-8"))
    assert request["reason"] == "resolution_failed"


def test_the_automation_is_locked_out_while_the_human_holds_it(artifact, fixture_site, tmp_path) -> None:
    """Not bookkeeping: the driver physically refuses during a handoff."""
    from capability.replay.engine import replay
    from capability.schema.artifact import Target

    refusals: list[str] = []

    def handler(request, driver):
        # What the automation would do if it ignored the handoff. It must not work.
        try:
            driver.navigate(fixture_site.url("index.htm"))
            refusals.append("NOT REFUSED")
        except NotHoldingControl as exc:
            refusals.append(str(exc))
        return True, "checked the lock, then fixed it"

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    replay(
        risky, PARAMS, base_url=fixture_site.base_url, mode="unattended",
        escalator=ScriptedEscalator(handler=handler),
        evidence_root=tmp_path / "evidence", trace=False,
    )

    assert refusals and "NOT REFUSED" not in refusals[0]
    assert "human_control" in refusals[0]


def test_the_handoff_leaves_an_auditable_record(artifact, fixture_site, tmp_path) -> None:
    from capability.replay.engine import replay

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    result = replay(
        risky, PARAMS, base_url=fixture_site.base_url, mode="unattended",
        escalator=ScriptedEscalator(handler=lambda req, drv: (True, "approved")),
        evidence_root=tmp_path / "evidence", trace=False,
    )

    evidence = Path(result.evidence_dir)
    request = json.loads((evidence / "intervention_request.json").read_text(encoding="utf-8"))
    resolution = json.loads((evidence / "intervention_resolution.json").read_text(encoding="utf-8"))

    assert request["reason"] == "risky_action"
    assert request["session_ref"].startswith("http://127.0.0.1:")
    assert resolution["resumed"] is True
    assert resolution["note"] == "approved"
    assert [t["to_state"] for t in resolution["control_transitions"]] == [
        "pending_handoff", "human_control", "resuming", "automation_control",
    ]


# -- the part that is easy to claim and hard to fake ------------------------


def test_the_operator_attaches_to_the_same_live_session(artifact, fixture_site, tmp_path) -> None:
    """A second process drives the paused run's own browser, and the run sees it.

    If the handoff opened a fresh browser, the page the operator navigated would be
    invisible to the driver afterwards. It is not: the driver, on resuming, is
    standing exactly where the operator left it.
    """
    from capability.replay.engine import replay

    observed: dict[str, str] = {}

    def operator_work(session):
        # A genuinely separate connection to the same browser.
        observed["operator_saw"] = session.view().url
        session.goto(fixture_site.url("about.htm"))
        observed["operator_left_at"] = session.page.url

    def handler(request, driver):
        attach_in_thread(request.session_ref, operator_work)
        observed["driver_now_at"] = driver.current_location()
        return True, "browsed to the about page as the operator"

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    replay(
        risky, PARAMS, base_url=fixture_site.base_url, mode="unattended",
        escalator=ScriptedEscalator(handler=handler),
        evidence_root=tmp_path / "evidence", trace=False,
    )

    assert "parabank" in observed["operator_saw"], "the operator landed in the run's session"
    assert observed["operator_saw"].startswith(fixture_site.base_url)
    assert observed["operator_left_at"].endswith("about.htm")
    assert observed["driver_now_at"].endswith("about.htm"), (
        "the driver must see the operator's navigation -- otherwise it was a different browser"
    )


def test_attaching_to_nothing_fails_with_something_actionable() -> None:
    from capability.errors import DriverError

    with pytest.raises(DriverError) as exc:
        with attach("not-a-session"):
            pass
    assert "attachable session reference" in str(exc.value)

    with pytest.raises(DriverError) as exc:
        with attach("http://127.0.0.1:1"):
            pass
    assert "may have finished" in str(exc.value)


# -- escalation during discovery --------------------------------------------


def test_a_stuck_discovery_run_can_be_rescued_and_continue(fixture_site, tmp_path) -> None:
    """The loop hands over, a human moves the session on, and discovery carries on."""
    from capability.discovery import Decision, ScriptedLLM, discover

    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_discovery import index_of

    rescued: list[str] = []

    def script(rendered: str, turn: int) -> Decision:
        if "Accounts Overview" in rendered:
            return Decision(action="done", expected_after='the page shows "Accounts Overview"')
        # Spin on the login page until a human logs in for us.
        return Decision(
            action="wait_for", element_index=index_of(rendered, "button", "Log In"), expected_after=""
        )

    def handler(request, driver):
        attach_in_thread(
            request.session_ref,
            lambda session: session.goto(fixture_site.url("overview.htm?username=john&password=demo")),
        )
        rescued.append(request.reason)
        return True, "logged in on the operator's behalf"

    result = discover(
        "get to the accounts overview",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(resolver=script),
        params={},
        capability_id="parabank.rescued",
        escalator=ScriptedEscalator(handler=handler),
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=12, trace=False, screenshots=False, save=False,
    )

    assert rescued == ["stuck"], "the loop should have asked for help exactly once"
    assert result.status == "recorded", result.summary_line()
