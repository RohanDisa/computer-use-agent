"""The four-way classification, and specifically the order it happens in.

No browser here on purpose. Ordering is the part of the taxonomy most likely to be
broken by a well-meaning refactor, and it deserves tests that run in milliseconds
and say exactly which rule fired.
"""

from __future__ import annotations

import re

import pytest

from capability.drivers.base import AssertionResult
from capability.replay.classifier import (
    MAX_RETRIES_PER_RUN,
    Classification,
    all_assertions_hold,
    classify,
    detect_business_outcome,
    escalation_required,
    reason_for_error,
)
from capability.errors import AmbiguousTargetError, TargetResolutionError
from capability.schema.artifact import (
    ActionType,
    Assertion,
    BusinessOutcome,
    Checkpoint,
    RecoverableRule,
    RiskLevel,
    Step,
    Strategy,
)
from capability.schema.results import ErrorClass

from conftest import make_artifact, make_target


class FakeScreen:
    """A driver-shaped object that answers assertions about a fixed page.

    Only the four methods the classifier actually uses. Anything more would be
    testing the double rather than the code.
    """

    def __init__(self, text: str = "", url: str = "http://bank.example/overview") -> None:
        self.text = text
        self.url = url
        self.asked: list[str] = []

    def check_assertion(self, assertion: Assertion, params=None, *, timeout_ms=None) -> AssertionResult:
        self.asked.append(f"{assertion.kind}:{assertion.value}")
        value = assertion.value
        for key, replacement in (params or {}).items():
            value = value.replace("{{%s}}" % key, str(replacement))

        if assertion.kind == "text_present":
            passed = value.lower() in self.text.lower()
        elif assertion.kind == "text_absent":
            passed = value.lower() not in self.text.lower()
        elif assertion.kind == "url_matches":
            passed = bool(re.search(value, self.url))
        else:
            passed = value.lower() in self.text.lower()
        return AssertionResult(passed, self.text[:40], value)

    def current_location(self) -> str:
        return self.url


def step_with(*, risk=RiskLevel.SAFE, recoverables=(), index=2) -> Step:
    return Step(
        id=f"s{index}",
        index=index,
        action=ActionType.CLICK,
        target=make_target("the Transfer button", role="button", name="Transfer"),
        risk=risk,
        recoverables=list(recoverables),
        checkpoint=Checkpoint(
            description="the transfer completed",
            assertions=[Assertion(kind="text_present", value="Transfer Complete")],
        ),
    )


def artifact_with_outcome(code: str = "ACCOUNT_NOT_FOUND", needle: str = "does not exist"):
    return make_artifact(
        known_outcomes=[
            BusinessOutcome(
                code=code,
                description="The account does not exist.",
                detect=[Assertion(kind="text_present", value=needle)],
            )
        ]
    )


MODAL = RecoverableRule(
    id="session_extension_modal",
    detect=[Assertion(kind="text_present", value="Continue your session")],
    remedy="retry",
    max_attempts=2,
)


# -- the ordering -----------------------------------------------------------


def test_a_declared_outcome_wins_over_the_exception_that_surfaced_it() -> None:
    """The button was missing *because* the bank said no. That is not a crash."""
    screen = FakeScreen("Error! The account number 99999 does not exist.")
    result = classify(
        screen,
        artifact_with_outcome(),
        step_with(),
        {},
        error=RuntimeError("could not resolve 'the Transfer button'"),
    )
    assert result.error_class is ErrorClass.BUSINESS_OUTCOME
    assert result.outcome_result.code == "ACCOUNT_NOT_FOUND"
    assert result.outcome_result.detected_at_step == 2


def test_a_declared_outcome_wins_over_a_matching_recoverable() -> None:
    """Both match. The outcome is an answer; retrying past it would lose it."""
    screen = FakeScreen("Continue your session? The account does not exist.")
    result = classify(screen, artifact_with_outcome(), step_with(recoverables=[MODAL]), {})
    assert result.error_class is ErrorClass.BUSINESS_OUTCOME


def test_a_declared_outcome_wins_over_a_risky_step_in_unattended_mode() -> None:
    """No point waking a human to approve a step whose answer already arrived."""
    screen = FakeScreen("The account does not exist.")
    result = classify(
        screen, artifact_with_outcome(), step_with(risk=RiskLevel.RISKY), {}, mode="unattended"
    )
    assert result.error_class is ErrorClass.BUSINESS_OUTCOME


def test_a_recoverable_wins_over_escalation_and_hard_failure() -> None:
    screen = FakeScreen("Continue your session?")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(risk=RiskLevel.RISKY, recoverables=[MODAL]),
        {},
        mode="unattended",
        error=RuntimeError("boom"),
    )
    assert result.error_class is ErrorClass.RECOVERABLE
    assert result.rule.id == "session_extension_modal"


def test_escalation_wins_over_hard_failure() -> None:
    screen = FakeScreen("nothing in particular")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(risk=RiskLevel.RISKY),
        {},
        mode="unattended",
        error=RuntimeError("boom"),
    )
    assert result.error_class is ErrorClass.ESCALATE
    assert "RISKY" in result.detail


def _ambiguous() -> AmbiguousTargetError:
    return AmbiguousTargetError(
        make_target("the Transfer button"),
        Strategy.ROLE_NAME,
        2,
        ["role_name role='button' name='Transfer': 2 match(es)"],
    )


def _missing() -> TargetResolutionError:
    return TargetResolutionError(
        make_target("the Transfer button"),
        ["role_name role='button' name='Transfer': 0 match(es)"],
    )


def test_an_ambiguous_target_escalates_rather_than_hard_failing() -> None:
    screen = FakeScreen("nothing in particular")
    result = classify(screen, make_artifact(known_outcomes=[]), step_with(), {}, error=_ambiguous())
    assert result.error_class is ErrorClass.ESCALATE
    assert reason_for_error(_ambiguous()) == "resolution_failed"


def test_an_exhausted_ladder_escalates_rather_than_hard_failing() -> None:
    screen = FakeScreen("nothing in particular")
    result = classify(screen, make_artifact(known_outcomes=[]), step_with(), {}, error=_missing())
    assert result.error_class is ErrorClass.ESCALATE
    assert reason_for_error(_missing()) == "unrecoverable"


def test_a_declared_outcome_wins_over_an_ambiguous_target() -> None:
    screen = FakeScreen("The account does not exist.")
    result = classify(screen, artifact_with_outcome(), step_with(), {}, error=_ambiguous())
    assert result.error_class is ErrorClass.BUSINESS_OUTCOME


def test_a_recoverable_wins_over_an_ambiguous_target() -> None:
    screen = FakeScreen("Continue your session?")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(recoverables=[MODAL]),
        {},
        error=_ambiguous(),
    )
    assert result.error_class is ErrorClass.RECOVERABLE


def test_risk_based_escalation_still_wins_over_a_resolution_error() -> None:
    """Unattended + risky is classified before the exception is inspected."""
    screen = FakeScreen("nothing in particular")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(risk=RiskLevel.RISKY),
        {},
        mode="unattended",
        error=_ambiguous(),
    )
    assert result.error_class is ErrorClass.ESCALATE
    assert "RISKY" in result.detail


def test_everything_else_is_a_hard_failure_carrying_the_original_error() -> None:
    screen = FakeScreen("nothing in particular")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(),
        {},
        error=RuntimeError("ladder exhausted for 'the Transfer button'"),
    )
    assert result.error_class is ErrorClass.HARD_FAILURE
    assert "ladder exhausted" in result.detail


# -- retry budgets ----------------------------------------------------------


def test_a_recoverable_becomes_a_hard_failure_once_its_budget_is_spent() -> None:
    screen = FakeScreen("Continue your session?")
    step = step_with(recoverables=[MODAL])
    artifact = make_artifact(known_outcomes=[])

    assert classify(screen, artifact, step, {}, retries_used=1).error_class is ErrorClass.RECOVERABLE

    spent = classify(screen, artifact, step, {}, retries_used=2)
    assert spent.error_class is ErrorClass.HARD_FAILURE
    assert "did not clear within its retry budget" in spent.detail
    assert spent.rule is MODAL, "the rule that failed is still named"


def test_the_run_wide_retry_cap_stops_a_loop_the_step_budget_would_allow() -> None:
    screen = FakeScreen("Continue your session?")
    result = classify(
        screen,
        make_artifact(known_outcomes=[]),
        step_with(recoverables=[MODAL]),
        {},
        retries_used=0,
        run_retries_used=MAX_RETRIES_PER_RUN,
    )
    assert result.error_class is ErrorClass.HARD_FAILURE


# -- escalation conditions --------------------------------------------------


@pytest.mark.parametrize(
    "risk,mode,expected",
    [
        (RiskLevel.RISKY, "unattended", True),
        (RiskLevel.RISKY, "attended", False),
        (RiskLevel.SAFE, "unattended", False),
        (RiskLevel.SAFE, "attended", False),
    ],
)
def test_only_a_risky_step_in_unattended_mode_is_blocked(risk, mode, expected) -> None:
    assert (escalation_required(step_with(risk=risk), mode) is not None) is expected


def test_the_block_message_names_the_step_and_says_why() -> None:
    message = escalation_required(step_with(risk=RiskLevel.RISKY), "unattended")
    assert "step 2" in message and "click" in message and "Transfer button" in message
    assert "Irreversible" in message


# -- detection details ------------------------------------------------------


def test_detection_requires_every_assertion_to_hold() -> None:
    artifact = make_artifact(
        known_outcomes=[
            BusinessOutcome(
                code="NO_TRANSACTIONS",
                description="",
                detect=[
                    Assertion(kind="text_present", value="Account Details"),
                    Assertion(kind="text_present", value="No transactions found"),
                ],
            )
        ]
    )
    partial = FakeScreen("Account Details for 13566")
    assert detect_business_outcome(partial, artifact, {}, step_index=0) is None

    both = FakeScreen("Account Details. No transactions found.")
    assert detect_business_outcome(both, artifact, {}, step_index=0) is not None


def test_detection_substitutes_parameters() -> None:
    artifact = make_artifact(
        known_outcomes=[
            BusinessOutcome(
                code="ACCOUNT_NOT_FOUND",
                description="",
                detect=[Assertion(kind="text_present", value="account {{account_id}} does not exist")],
            )
        ]
    )
    screen = FakeScreen("Error: account 13566 does not exist.")
    assert detect_business_outcome(screen, artifact, {"account_id": "13566"}, step_index=0) is not None
    assert detect_business_outcome(screen, artifact, {"account_id": "99999"}, step_index=0) is None


def test_the_deciding_assertion_is_reported_either_way() -> None:
    screen = FakeScreen("Accounts Overview")
    assertions = [
        Assertion(kind="text_present", value="Accounts Overview"),
        Assertion(kind="text_present", value="Transfer Complete"),
    ]
    passed, deciding = all_assertions_hold(screen, assertions, {})
    assert passed is False
    assert deciding == "text_present('Transfer Complete')", "name the check that failed, not the group"

    passed, deciding = all_assertions_hold(screen, assertions[:1], {})
    assert passed is True and "Accounts Overview" in deciding


def test_assertions_short_circuit_on_the_first_failure() -> None:
    screen = FakeScreen("")
    all_assertions_hold(
        screen,
        [Assertion(kind="text_present", value="nope"), Assertion(kind="text_present", value="also nope")],
        {},
    )
    assert screen.asked == ["text_present:nope"], "no reason to keep asking once one has failed"


# -- terminality ------------------------------------------------------------


def test_a_non_terminal_outcome_does_not_stop_the_run() -> None:
    ongoing = BusinessOutcome(
        code="PARTIAL_MATCH",
        description="",
        detect=[Assertion(kind="text_present", value="x")],
        terminal=False,
    )
    assert Classification(ErrorClass.BUSINESS_OUTCOME, outcome=ongoing).is_terminal is False
    assert Classification(ErrorClass.RECOVERABLE).is_terminal is False
    assert Classification(ErrorClass.ESCALATE).is_terminal is True
    assert Classification(ErrorClass.HARD_FAILURE).is_terminal is True
