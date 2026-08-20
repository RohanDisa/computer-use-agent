"""Observed state to one of four error classes.

The order is the whole point, and it is enforced here rather than left to each call
site:

1. **Declared business outcomes.** "That account does not exist" is an answer, not a
   crash. A capability that reports it has worked correctly.
2. **Declared recoverable rules.** A known interstitial or transient condition, with
   a bounded remedy.
3. **Escalation conditions.** Something a human could do that the automation may not:
   a risky step in unattended mode, or a target the ladder cannot uniquely resolve.
4. **Hard failure.** Everything else.

Defaulting the other way -- treating anything unexpected as a crash and only then
asking whether it was actually a legitimate result -- is the mistake this taxonomy
exists to prevent. It produces automation that pages a human because a customer has
no transactions this month.

Note what is *not* here: no heuristics over page text looking for the word "error",
no guessing. A state is a business outcome only because the artifact declared it one,
which keeps classification reviewable and keeps this module honest about the fact
that it cannot infer intent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..errors import AmbiguousTargetError, RiskBlocked, TargetResolutionError
from ..schema.artifact import Artifact, Assertion, BusinessOutcome, RecoverableRule, RiskLevel, Step
from ..schema.results import BusinessOutcomeResult, ErrorClass

if TYPE_CHECKING:  # pragma: no cover
    from ..drivers.base import SurfaceDriver

#: Bounds on recovery. Unbounded retries turn a broken app into a hung run.
MAX_RETRIES_PER_STEP = 2
MAX_RETRIES_PER_RUN = 5


@dataclass
class Classification:
    error_class: ErrorClass
    detail: str = ""
    outcome: BusinessOutcome | None = None
    outcome_result: BusinessOutcomeResult | None = None
    rule: RecoverableRule | None = None
    detected_by: str = ""
    evidence_hint: str = ""

    @property
    def is_terminal(self) -> bool:
        if self.error_class is ErrorClass.BUSINESS_OUTCOME:
            return self.outcome.terminal if self.outcome else True
        return self.error_class in (ErrorClass.HARD_FAILURE, ErrorClass.ESCALATE)


def _describe(assertion: Assertion) -> str:
    return f"{assertion.kind}({assertion.value!r})"


def all_assertions_hold(
    driver: "SurfaceDriver", assertions: list[Assertion], params: dict[str, Any]
) -> tuple[bool, str]:
    """Whether every assertion holds, and the first one that decided it.

    Returns the *deciding* assertion either way: the one that failed, or the last one
    that passed. That string ends up in the result, so it needs to name a specific
    check rather than the group.
    """
    deciding = ""
    for assertion in assertions:
        result = driver.check_assertion(assertion, params)
        deciding = _describe(assertion)
        if not result.passed:
            return False, deciding
    return True, deciding


def detect_business_outcome(
    driver: "SurfaceDriver",
    artifact: Artifact,
    params: dict[str, Any],
    *,
    step_index: int,
) -> tuple[BusinessOutcome, BusinessOutcomeResult] | None:
    """First declared outcome whose detection assertions all hold."""
    for outcome in artifact.known_outcomes:
        holds, deciding = all_assertions_hold(driver, outcome.detect, params)
        if holds:
            return outcome, BusinessOutcomeResult(
                code=outcome.code,
                description=outcome.description,
                detected_at_step=step_index,
                detected_by=deciding,
            )
    return None


def detect_recoverable(
    driver: "SurfaceDriver", step: Step, params: dict[str, Any]
) -> RecoverableRule | None:
    """First recoverable rule declared on this step whose detection holds."""
    for rule in step.recoverables:
        holds, _ = all_assertions_hold(driver, rule.detect, params)
        if holds:
            return rule
    return None


def reason_for_error(exc: Exception) -> str:
    """Map a mechanical failure onto an ``InterventionReason``.

    Risk disagreements are ``risky_action``. An ambiguous ladder is
    ``resolution_failed`` -- a person can point at the right control. A ladder that
    matched nothing is ``unrecoverable`` -- the control is gone and a person may
    still be able to find it on the live session. Anything else keeps the same
    label so the engine has a reason string even when classification stays a hard
    failure.
    """
    if isinstance(exc, RiskBlocked):
        return "risky_action"
    if isinstance(exc, AmbiguousTargetError):
        return "resolution_failed"
    if isinstance(exc, TargetResolutionError):
        return "unrecoverable"
    return "unrecoverable"


def escalation_required(step: Step, mode: str) -> str | None:
    """Whether this step may not be executed in this mode, and why.

    Checked *before* acting, never after. The whole value of blocking a risky action
    is that it happens while the action is still hypothetical.
    """
    if step.risk is RiskLevel.RISKY and mode == "unattended":
        return (
            f"step {step.index} ({step.action.value} on "
            f"{step.target.description if step.target else 'the page'}) is classified "
            "RISKY and this run is unattended. Irreversible actions require a human."
        )
    return None


def classify(
    driver: "SurfaceDriver",
    artifact: Artifact,
    step: Step,
    params: dict[str, Any],
    *,
    mode: str = "attended",
    error: Exception | None = None,
    retries_used: int = 0,
    run_retries_used: int = 0,
) -> Classification:
    """Classify the current state, in the order that matters.

    ``error`` is whatever went wrong mechanically, if anything. It is deliberately
    consulted last: a step can fail to resolve its target precisely *because* the
    application answered with a legitimate outcome, and asking "did something throw"
    first would report that as a crash.
    """
    found = detect_business_outcome(driver, artifact, params, step_index=step.index)
    if found is not None:
        outcome, result = found
        return Classification(
            error_class=ErrorClass.BUSINESS_OUTCOME,
            detail=outcome.description,
            outcome=outcome,
            outcome_result=result,
            detected_by=result.detected_by,
        )

    rule = detect_recoverable(driver, step, params)
    if rule is not None:
        exhausted = (
            retries_used >= min(rule.max_attempts, MAX_RETRIES_PER_STEP)
            or run_retries_used >= MAX_RETRIES_PER_RUN
        )
        if not exhausted:
            return Classification(
                error_class=ErrorClass.RECOVERABLE,
                detail=f"recoverable condition {rule.id!r}, remedy {rule.remedy!r}",
                rule=rule,
            )
        return Classification(
            error_class=ErrorClass.HARD_FAILURE,
            detail=(
                f"recoverable condition {rule.id!r} did not clear within its retry "
                f"budget ({retries_used} on this step, {run_retries_used} in this run)"
            ),
            rule=rule,
        )

    blocked = escalation_required(step, mode)
    if blocked is not None:
        return Classification(error_class=ErrorClass.ESCALATE, detail=blocked)

    if isinstance(error, RiskBlocked):
        # The risk gate re-derived risk from the live page and disagreed with the
        # recorded level. That is a disagreement to hand to a human, not a crash --
        # and it is the case the second evaluation exists to catch.
        return Classification(
            error_class=ErrorClass.ESCALATE,
            detail=(
                f"{error}. The recorded risk for this step was {step.risk.value}, but the "
                "live policy classified it RISKY. Escalating rather than trusting the artifact."
            ),
        )

    # Ambiguous or exhausted resolution is something a person on the live session
    # can fix. Classify it as escalate here so the engine offers the handoff;
    # nobody-on-call still ends the run, the same way a risky step does.
    if isinstance(error, TargetResolutionError):
        return Classification(
            error_class=ErrorClass.ESCALATE,
            detail=str(error),
        )

    return Classification(
        error_class=ErrorClass.HARD_FAILURE,
        detail=str(error) if error is not None else "state did not match the recorded expectation",
    )
