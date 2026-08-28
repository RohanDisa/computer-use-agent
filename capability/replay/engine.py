"""The production path: execute a recorded capability, deterministically.

No LLM, no graph, no agent. A replay is a loop over recorded steps that resolves a
target, acts, and asserts -- and the value of that is precisely its dullness. A
production system invoking this needs to be able to say what will happen before it
happens, and to get the same answer twice from the same inputs.

Four properties are load-bearing, and each shows up in the code below:

* **Nothing is assumed to have worked.** Every step either verifies its own
  checkpoint or has nothing to verify; a click whose effect is never asserted is a
  click that silently did nothing on the next tenant's build.
* **Nothing sleeps.** Waiting is delegated to the driver's actionability checks and
  to explicit ``wait_for`` steps with bounded timeouts.
* **Nothing guesses.** Ambiguous resolution raises rather than picking a match.
* **Legitimate answers are not failures.** Declared business outcomes are checked
  before anything is classified as an error, and returned to the caller as results.
"""

from __future__ import annotations

import atexit
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from ..errors import (
    AmbiguousTargetError,
    CheckpointFailed,
    ParamValidationError,
    TargetResolutionError,
)
from ..evidence.logger import RunLogger
from ..params import bind_params
from ..schema.artifact import (
    ActionType,
    Artifact,
    AppFingerprint,
    Checkpoint,
    OutputSpec,
    RiskLevel,
    Step,
    render_template,
)
from ..schema.control import InterventionRequest
from ..schema.results import (
    BusinessOutcomeResult,
    DriftWarning,
    ErrorClass,
    EvidenceRef,
    FailureDetail,
    ReplayResult,
    ReplayStatus,
    StepRecord,
)
from .classifier import (
    Classification,
    all_assertions_hold,
    classify,
    detect_business_outcome,
    escalation_required,
    reason_for_error,
)
from .injection import FaultInjector

Mode = Literal["attended", "unattended"]


@dataclass
class EscalationDecision:
    """What came back from a handoff."""

    resumed: bool
    note: str = ""
    intervention_path: str | None = None
    aborted: bool = False


class Escalator(Protocol):
    """Handles a handoff on the live session. Implemented in ``escalation/``.

    The engine deliberately knows nothing about how a human is reached. Its only
    responsibility is to stop before the unsafe thing, describe the situation
    precisely enough to act on, and honour the answer.
    """

    def escalate(self, request: InterventionRequest, driver: Any) -> EscalationDecision: ...


class ReplayEngine:
    def __init__(
        self,
        artifact: Artifact,
        driver_factory: Callable[[], Any],
        *,
        logger: RunLogger,
        run_id: str,
        evidence_dir: str | Path,
        mode: Mode = "attended",
        strict_fingerprint: bool = False,
        base_url: str | None = None,
        injector: FaultInjector | None = None,
        escalator: Escalator | None = None,
        redactor: Any | None = None,
        policy: dict[str, Any] | None = None,
        close_driver: bool = True,
        screenshot_every_step: bool = False,
    ) -> None:
        self.artifact = artifact
        self.redactor = redactor
        self.policy = policy or {"guardrails": "disabled"}
        self.driver_factory = driver_factory
        self.log = logger
        self.run_id = run_id
        self.evidence_dir = Path(evidence_dir)
        self.mode: Mode = mode
        self.strict_fingerprint = strict_fingerprint
        self.base_url = base_url
        self.injector = injector or FaultInjector()
        self.escalator = escalator
        self.close_driver = close_driver
        self.screenshot_every_step = screenshot_every_step

        self.driver: Any = None
        self._drift: list[DriftWarning] = []
        self._records: list[StepRecord] = []
        self._run_retries = 0
        self._evidence: list[EvidenceRef] = []
        # Mid-run values produced by read steps and consumed via ValueRef.kind "context".
        # The artifact stores how to read them; this dict holds this run's values.
        self._context: dict[str, str] = {}

    # -- entry point -------------------------------------------------------

    def run(self, params: dict[str, Any] | None = None) -> ReplayResult:
        started = time.monotonic()

        # Before the browser. There is no reason to spend a session discovering that
        # a required argument was missing.
        bound = bind_params(self.artifact, params)

        # Register secrets before the first line is written, not after. A redactor
        # that learns a password on line two has already leaked it on line one.
        if self.redactor is not None:
            self.redactor.register_params(self.artifact, bound)

        self.log.event(
            "run_start",
            capability_id=self.artifact.capability_id,
            version=self.artifact.version,
            run_id=self.run_id,
            mode=self.mode,
            params=bound,
            faults=self.injector.summary() if self.injector.active else None,
            # The header states the policy in force, so a reviewer reading the log a
            # month later does not have to guess which config file was loaded.
            policy=self.policy,
        )

        status = ReplayStatus.FAILED
        outcome: BusinessOutcomeResult | None = None
        failure: FailureDetail | None = None
        outputs: dict[str, Any] | None = None
        intervention_ref: str | None = None
        steps_executed = 0

        self.driver = self.driver_factory()
        try:
            self.injector.install(self.driver, len(self.artifact.steps))
            self._open_session(bound)

            for step in self.artifact.steps:
                self.injector.before_step(self.driver, step, len(self.artifact.steps))
                classification = self._run_step(step, bound)
                steps_executed += 1

                if classification is None:
                    continue
                if classification.error_class is ErrorClass.BUSINESS_OUTCOME:
                    outcome = classification.outcome_result
                    if outcome is not None:
                        outcome.evidence = [self._snapshot(f"outcome-{outcome.code.lower()}")]
                    status = ReplayStatus.BUSINESS_OUTCOME
                    break
                if classification.error_class is ErrorClass.ESCALATE:
                    status = ReplayStatus.ESCALATED
                    intervention_ref = classification.evidence_hint or None
                    failure = self._failure(step, classification)
                    break
                status = ReplayStatus.FAILED
                failure = self._failure(step, classification)
                break
            else:
                # Belt and braces: the last step already checked, but a declared
                # outcome must never be able to reach the final checkpoint and be
                # reported as a failure to arrive somewhere.
                found = detect_business_outcome(
                    self.driver, self.artifact, bound, step_index=len(self.artifact.steps) - 1
                )
                if found is not None:
                    outcome = found[1]
                    outcome.evidence = [self._snapshot(f"outcome-{outcome.code.lower()}")]
                    status = ReplayStatus.BUSINESS_OUTCOME
                else:
                    passed, observed = self._verify(self.artifact.final_checkpoint, bound)
                    if not passed:
                        status = ReplayStatus.FAILED
                        failure = self._final_checkpoint_failure(observed)
                    else:
                        outputs = self._extract_outputs(bound)
                        status = ReplayStatus.SUCCESS

        except ParamValidationError:
            raise
        except Exception as exc:  # the engine itself must always return a result
            status = ReplayStatus.FAILED
            failure = FailureDetail(
                step_id="<engine>",
                step_index=steps_executed,
                error_class=ErrorClass.HARD_FAILURE,
                expected="the run to complete",
                observed=f"{type(exc).__name__}: {exc}",
                message="unhandled error in the replay engine",
                evidence=self._safe_snapshot("engine-error"),
            )
        finally:
            if self.driver is not None:
                # However the run ended, leave a picture of the last screen the
                # automation saw. A success with no image is the one case a reviewer
                # cannot check by eye, and it is the case they are asked to trust most.
                self._safe_snapshot(f"final-{status.value.lower()}")
                if self.close_driver:
                    self.driver.close()
                elif hasattr(self.driver, "finish_trace"):
                    self.driver.finish_trace()

        result = ReplayResult(
            status=status,
            capability_id=self.artifact.capability_id,
            version=self.artifact.version,
            run_id=self.run_id,
            outputs=outputs,
            outcome=outcome,
            failure=failure,
            steps_executed=steps_executed,
            steps_total=len(self.artifact.steps),
            duration_ms=int((time.monotonic() - started) * 1000),
            drift_warnings=self._drift,
            step_records=self._records,
            evidence_dir=str(self.evidence_dir),
            intervention_ref=intervention_ref,
            mode=self.mode,
        )
        self.log.event("run_end", **result.model_dump(mode="json", exclude={"step_records"}))
        self.log.write_json("result.json", result.model_dump(mode="json"))
        return result

    # -- session -----------------------------------------------------------

    def _rebase(self, url: str) -> str:
        """Point a recorded URL at a different origin, leaving the path alone.

        This is the smallest useful piece of the multi-tenant story and the reason
        one artifact can serve the offline fixture, a local Docker ParaBank and a
        hosted tenant without being re-recorded. Only scheme and host move; the path,
        query and every ``url_matches`` assertion are origin-independent already.
        """
        if not self.base_url:
            return url
        src, dst = urlsplit(url), urlsplit(self.base_url)
        return urlunsplit((dst.scheme or src.scheme, dst.netloc or src.netloc, src.path, src.query, src.fragment))

    def _open_session(self, params: dict[str, Any]) -> None:
        """Open at the recorded entry point and check the app is still the app.

        The fingerprint comparison happens here, before any step runs, because the
        useful version of "this application changed underneath the capability" is the
        one you learn at the start rather than three irreversible steps in.
        """
        entry = self.artifact.surface.entry_url
        if entry:
            self.driver.navigate(self._rebase(render_template(entry, params)))

        recorded = self.artifact.surface.app_fingerprint
        if not (recorded.landmark_names or recorded.title):
            self.log.event("fingerprint_skipped", reason="artifact recorded no app fingerprint")
            return

        live = self.driver.app_fingerprint()
        similarity = recorded.similarity(live)
        if recorded.digest() == live.digest():
            self.log.event("fingerprint_ok", digest=live.digest(), similarity=similarity)
            return

        detail = (
            f"application fingerprint changed since recording (similarity {similarity:.2f}). "
            f"recorded title {recorded.title!r}, live title {live.title!r}"
        )
        if self.strict_fingerprint:
            raise CheckpointFailed("app fingerprint", recorded.digest(), live.digest())
        self._drift.append(
            DriftWarning(
                kind="app_fingerprint_mismatch",
                detail=detail,
                expected=recorded.digest(),
                observed=live.digest(),
            )
        )
        self.log.event("fingerprint_drift", detail=detail, similarity=similarity)

    # -- steps -------------------------------------------------------------

    def _run_step(self, step: Step, params: dict[str, Any]) -> Classification | None:
        """Execute one step. Returns None to continue, or the classification that stops the run."""
        started = time.monotonic()
        record = StepRecord(
            step_id=step.id,
            step_index=step.index,
            action=step.action.value,
            target_description=step.target.description if step.target else None,
        )

        # An outcome may already be on screen from the previous step, in which case
        # resolving this step's target would fail for a reason that is not a failure.
        found = detect_business_outcome(self.driver, self.artifact, params, step_index=step.index)
        if found is not None:
            _, result = found
            record.classification = ErrorClass.BUSINESS_OUTCOME
            record.note = f"outcome {result.code} already present"
            self._finish(record, started)
            return Classification(
                error_class=ErrorClass.BUSINESS_OUTCOME,
                detail=result.description,
                outcome=found[0],
                outcome_result=result,
                detected_by=result.detected_by,
            )

        blocked = escalation_required(step, self.mode)
        if blocked is not None:
            decision = self._escalate(step, "risky_action", blocked, params)
            if not decision.resumed:
                record.classification = ErrorClass.ESCALATE
                record.note = blocked
                self._finish(record, started)
                return Classification(
                    error_class=ErrorClass.ESCALATE,
                    detail=blocked,
                    evidence_hint=decision.intervention_path or "",
                )
            self.log.event("escalation_resumed", step_index=step.index, note=decision.note)
            self._allow_approved_risk()

        attempts = 0
        escalated = False
        while True:
            try:
                self._perform(step, params, record)

                found = detect_business_outcome(self.driver, self.artifact, params, step_index=step.index)
                if found is not None:
                    _, result = found
                    record.classification = ErrorClass.BUSINESS_OUTCOME
                    self._finish(record, started)
                    return Classification(
                        error_class=ErrorClass.BUSINESS_OUTCOME,
                        detail=result.description,
                        outcome=found[0],
                        outcome_result=result,
                        detected_by=result.detected_by,
                    )

                if step.checkpoint is not None:
                    passed, observed = self._verify(step.checkpoint, params)
                    record.checkpoint_passed = passed
                    if not passed:
                        raise CheckpointFailed(step.checkpoint.description, _expected(step.checkpoint), observed)

                self._finish(record, started)
                return None

            except Exception as exc:
                classification = classify(
                    self.driver,
                    self.artifact,
                    step,
                    params,
                    mode=self.mode,
                    error=exc,
                    retries_used=attempts,
                    run_retries_used=self._run_retries,
                )
                record.classification = classification.error_class

                if classification.error_class is ErrorClass.RECOVERABLE and classification.rule is not None:
                    attempts += 1
                    self._run_retries += 1
                    record.retries = attempts
                    self._apply_remedy(classification.rule, params, step)
                    self._drift.append(
                        DriftWarning(
                            kind="recoverable_retry",
                            step_id=step.id,
                            step_index=step.index,
                            detail=(
                                f"recoverable {classification.rule.id!r} handled by "
                                f"{classification.rule.remedy!r}, attempt {attempts}"
                            ),
                        )
                    )
                    self.log.event(
                        "recoverable",
                        step_index=step.index,
                        rule=classification.rule.id,
                        remedy=classification.rule.remedy,
                        attempt=attempts,
                    )
                    continue

                if classification.error_class is ErrorClass.ESCALATE and not escalated:
                    # The step failed in a way a person can fix: an element that is
                    # not where it was recorded, or a risk the live policy disagrees
                    # with the artifact about. Offer the live session rather than
                    # ending the run, and retry once if the human resolved it.
                    escalated = True
                    decision = self._escalate(
                        step, reason_for_error(exc), classification.detail, params
                    )
                    if decision.resumed:
                        self.log.event("escalation_resumed", step_index=step.index, note=decision.note)
                        self._allow_approved_risk()
                        record.retries = attempts
                        continue
                    classification.evidence_hint = decision.intervention_path or classification.evidence_hint

                record.note = classification.detail
                self._finish(record, started, error=str(exc))
                return classification

    def _perform(self, step: Step, params: dict[str, Any], record: StepRecord) -> None:
        if step.action is ActionType.NAVIGATE:
            url = self._rebase(self._value_of(step, params) or "")
            self.driver.navigate(url, step_id=step.id, step_index=step.index)
            self.log.event("act", step_index=step.index, action="navigate", url=url)
            return

        assert step.target is not None  # guaranteed by the schema
        resolved = self.driver.resolve(
            step.target,
            params,
            timeout_ms=step.timeout_ms,
            step_id=step.id,
            step_index=step.index,
        )
        record.matched_rung = resolved.matched_rung
        record.resolution_ms = resolved.resolution_ms

        resolution = self.driver.last_resolution()
        if resolution is not None and resolution.drift:
            self._drift.extend(resolution.drift)
            for warning in resolution.drift:
                self.log.event("drift", step_index=step.index, drift=warning.kind, detail=warning.detail)

        self.log.event(
            "resolve",
            step_index=step.index,
            target=step.target.description,
            matched_rung=resolved.matched_rung.value,
            attempts=resolution.attempts if resolution else [],
        )

        value = self._value_of(step, params)
        shown = self._loggable(step, value)
        if step.action is ActionType.READ:
            text = self.driver.read(resolved)
            self._context[step.id] = text
            if self.redactor is not None and hasattr(self.redactor, "register_secret"):
                self.redactor.register_secret(text, step.id)
            record.note = f"read [REDACTED:{step.id}]"
            self.log.event("read", step_index=step.index, value=f"[REDACTED:{step.id}]")
            return

        self.driver.act(
            resolved,
            step.action,
            value,
            timeout_ms=step.timeout_ms,
            step_id=step.id,
            step_index=step.index,
        )
        self.log.event(
            "act",
            step_index=step.index,
            action=step.action.value,
            target=step.target.description,
            value=shown,
        )
        if self.screenshot_every_step:
            self._snapshot(f"step-{step.index:02d}-{step.action.value}")

    def _value_of(self, step: Step, params: dict[str, Any]) -> str | None:
        ref = step.value
        if ref is None:
            return None
        if ref.kind == "param":
            return str(params.get(ref.param, ""))
        if ref.kind == "context":
            key = ref.context or ""
            if key not in self._context:
                raise CheckpointFailed(
                    f"run context {key!r}",
                    "a value read by an earlier step in this run",
                    "(missing)",
                )
            return self._context[key]
        return render_template(ref.literal or "", params)

    def _loggable(self, step: Step, value: str | None) -> str | None:
        """What may be written about this value.

        Redaction by pattern is a backstop, not the primary control. Here the
        artifact has already declared which parameter is sensitive, so the honest
        thing is to never emit the value at all rather than to emit it and hope a
        regex catches it -- which it would not, for a short password.

        Context values are secrets of the run (transaction tokens). They are never
        logged, the same way a sensitive param is never logged.
        """
        ref = step.value
        if ref is None:
            return value
        if ref.kind == "context":
            return f"[REDACTED:{ref.context}]"
        if ref.kind != "param":
            return value
        for spec in self.artifact.params:
            if spec.name == ref.param and spec.sensitive:
                return f"[REDACTED:{spec.name}]"
        return value

    def _apply_remedy(self, rule, params: dict[str, Any], step: Step) -> None:
        if rule.remedy == "dismiss" and rule.dismiss_target is not None:
            resolved = self.driver.resolve(rule.dismiss_target, params, timeout_ms=step.timeout_ms)
            self.driver.act(resolved, ActionType.CLICK)
        elif rule.remedy == "reload":
            self.driver.navigate(self.driver.current_location())
        # "retry" and "wait" need no action: the loop re-runs the step, and the
        # driver's own actionability waiting supplies the waiting.

    # -- assertions and outputs -------------------------------------------

    def _verify(self, checkpoint: Checkpoint, params: dict[str, Any]) -> tuple[bool, str]:
        passed, deciding = all_assertions_hold(self.driver, checkpoint.assertions, params)
        self.log.event(
            "checkpoint",
            description=checkpoint.description,
            passed=passed,
            deciding=deciding,
            location=self.driver.current_location(),
        )
        if passed:
            return True, deciding
        return False, f"{deciding} did not hold at {self.driver.current_location()}"

    def _extract_outputs(self, params: dict[str, Any]) -> dict[str, Any]:
        outputs: dict[str, Any] = {}
        for spec in self.artifact.outputs:
            try:
                resolved = self.driver.resolve(spec.extract, params)
                raw = self.driver.read(resolved)
            except (TargetResolutionError, AmbiguousTargetError) as exc:
                if spec.required:
                    raise
                outputs[spec.name] = None
                self.log.event("output_missing", name=spec.name, reason=str(exc))
                continue
            value = coerce_output(raw, spec)
            outputs[spec.name] = value
            self.log.event(
                "output",
                name=spec.name,
                type=spec.type,
                # Sensitive outputs are named in the log but never valued; the
                # redactor is the backstop, this is the intent.
                value="[REDACTED:%s]" % spec.name if spec.sensitive else value,
            )
        return outputs

    # -- escalation --------------------------------------------------------

    def _escalate(self, step: Step, reason: str, detail: str, params: dict[str, Any]) -> EscalationDecision:
        shot = self._safe_snapshot(f"escalation-step-{step.index:02d}")
        request = InterventionRequest(
            run_id=self.run_id,
            capability_id=self.artifact.capability_id,
            goal=self.artifact.provenance.goal,
            step_index=step.index,
            step_description=(
                f"{step.action.value} on "
                f"{step.target.description if step.target else self.driver.current_location()}"
            ),
            reason=reason,  # type: ignore[arg-type]
            observed_state=self.driver.current_location(),
            screenshot=shot[0] if shot else None,
            session_ref=self.driver.session_ref(),
            expected_state=step.checkpoint.description if step.checkpoint else None,
            suggested_action=detail,
        )
        self.log.event("escalation", step_index=step.index, reason=reason, detail=detail)

        if self.escalator is None:
            path = self.log.write_json("intervention_request.json", request.model_dump(mode="json"))
            return EscalationDecision(resumed=False, note="no operator attached", intervention_path=str(path))
        return self.escalator.escalate(request, self.driver)

    def _allow_approved_risk(self) -> None:
        """The human already signed off. Do not re-block the same click as unattended."""
        if self.driver is None:
            return
        for gate in self.driver.gates:
            if getattr(gate, "name", None) == "risk" and hasattr(gate, "mode"):
                gate.mode = "attended"

    # -- bookkeeping -------------------------------------------------------

    def _finish(self, record: StepRecord, started: float, error: str | None = None) -> None:
        record.duration_ms = int((time.monotonic() - started) * 1000)
        self._records.append(record)
        self.log.event(
            "step",
            **record.model_dump(mode="json"),
            error=error,
        )

    def _snapshot(self, label: str) -> EvidenceRef:
        ref = self.driver.snapshot(label)
        self._evidence.append(ref)
        return ref

    def _safe_snapshot(self, label: str) -> list[EvidenceRef]:
        """Evidence capture must never be the reason a run reports the wrong thing."""
        try:
            return [self._snapshot(label)]
        except Exception:
            return []

    def _failure(self, step: Step, classification: Classification) -> FailureDetail:
        record = self._records[-1] if self._records else None
        return FailureDetail(
            step_id=step.id,
            step_index=step.index,
            error_class=classification.error_class,
            expected=(
                step.checkpoint.description
                if step.checkpoint
                else (step.target.description if step.target else "the step to complete")
            ),
            observed=self.driver.current_location() if self.driver else "",
            matched_rung=record.matched_rung if record else None,
            message=classification.detail,
            evidence=self._safe_snapshot(f"failure-step-{step.index:02d}"),
        )

    def _final_checkpoint_failure(self, observed: str) -> FailureDetail:
        last = self.artifact.steps[-1]
        return FailureDetail(
            step_id=last.id,
            step_index=last.index,
            error_class=ErrorClass.HARD_FAILURE,
            expected=self.artifact.final_checkpoint.description,
            observed=observed,
            message="every step ran but the capability did not reach its declared end state",
            evidence=self._safe_snapshot("failure-final-checkpoint"),
        )


# --------------------------------------------------------------------------
# Output coercion
# --------------------------------------------------------------------------

_NUMERIC = re.compile(r"[\d,]*\.?\d+")

#: A minus separated from its digits by a currency symbol ("-$45.10"), or the
#: accounting parenthesis ("($45.10)"). Both are common in banking UIs and both
#: mean the same thing, so the sign is read separately from the magnitude.
_NEGATIVE = re.compile(r"-\s*\D*\d")


def _parse_number(text: str) -> float | None:
    match = _NUMERIC.search(text)
    if match is None:
        return None
    value = float(match.group(0).replace(",", ""))
    negative = bool(_NEGATIVE.search(text)) or (text.startswith("(") and text.endswith(")"))
    return -value if negative else value


def coerce_output(raw: str, spec: OutputSpec) -> Any:
    """Read text to the declared type.

    Currency is parsed rather than kept as a string because a caller that receives
    ``"$2,345.67"`` will parse it themselves, badly, and in a locale that may not
    match. Doing it once here, against a declared type, is the whole reason
    ``OutputSpec`` carries a type at all.
    """
    text = " ".join((raw or "").split())

    if spec.transform in ("number", "currency") or spec.type in ("number", "currency", "integer"):
        number = _parse_number(text)
        if number is None:
            if spec.required:
                raise CheckpointFailed(f"output {spec.name}", f"a {spec.type}", text or "(empty)")
            return None
        return int(number) if spec.type == "integer" else number

    if spec.type == "boolean":
        return text.strip().lower() in {"true", "yes", "1", "on", "enabled"}

    return text


def _expected(checkpoint: Checkpoint) -> str:
    return "; ".join(f"{a.kind}({a.value!r})" for a in checkpoint.assertions)


# --------------------------------------------------------------------------
# Convenience entry point
# --------------------------------------------------------------------------


def replay(
    artifact: Artifact,
    params: dict[str, Any] | None = None,
    *,
    base_url: str | None = None,
    mode: Mode = "attended",
    headless: bool = True,
    inject: tuple[str, ...] = (),
    inject_at: int | None = None,
    strict_fingerprint: bool = False,
    evidence_root: str | Path = "evidence",
    run_id: str | None = None,
    label: str | None = None,
    safety: bool = True,
    redactor: Any | None = None,
    escalator: Escalator | None = None,
    extra_gates: Iterable[Any] = (),
    screenshot_every_step: bool = False,
    trace: bool = True,
    echo: bool = False,
    allowlist: Any | None = None,
    risk_policy: Any | None = None,
    allowlist_path: str | Path | None = None,
    risk_policy_path: str | Path | None = None,
    injector: FaultInjector | None = None,
    keep_browser: bool = False,
) -> ReplayResult:
    """Run one capability end to end and leave a reviewable evidence directory behind.

    ``keep_browser`` leaves the headed window on the last page (escalate, outcome,
    or success) so a person can see it. Tracing is still flushed. The next replay
    closes that window before opening a new one.
    """
    from ..drivers.web_playwright import WebPlaywrightDriver
    from ..evidence.capture import EvidenceCapture
    from ..evidence.logger import new_run_id
    from ..evidence.naming import slugify
    from ..safety import Allowlist, BlockLog, Redactor, RiskGate, RiskPolicy

    close_headed_driver()
    run_id = run_id or new_run_id()
    root = Path(evidence_root)
    # The label goes in at creation, not at the rename. If the rename is beaten by a
    # file lock the label is the part that cannot be reconstructed afterwards -- the
    # status is written inside result.json, but nothing on disk remembers what the
    # caller was trying to demonstrate.
    run_dir = root / slugify("replay", label, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    if safety:
        if allowlist is None:
            allowlist = Allowlist.load(allowlist_path) if allowlist_path else Allowlist.load()
        if risk_policy is None:
            risk_policy = (
                RiskPolicy.load(risk_policy_path) if risk_policy_path else RiskPolicy.load()
            )
    else:
        allowlist = None
        risk_policy = None
    if allowlist is not None and base_url:
        allowlist = allowlist.widen(base_url, "origin supplied by the caller for this run")
    if redactor is None:
        redactor = Redactor.load() if safety else Redactor.disabled()

    capture = EvidenceCapture(run_dir, redactor=redactor)
    logger = RunLogger(run_dir, redactor=redactor, echo=echo)
    if injector is None:
        injector = FaultInjector(
            faults=tuple(inject), at_step=inject_at, log=lambda f, d: logger.event("fault", fault=f, **d)
        )

    gates = list(extra_gates)
    if escalator is not None:
        from ..escalation import gates_for

        gates.extend(gates_for(escalator))
        if getattr(escalator, "logger", None) is None:
            escalator.logger = logger

    blocks = BlockLog()
    if safety:
        assert allowlist is not None and risk_policy is not None
        gates.append(allowlist)
        gates.append(
            RiskGate(
                risk_policy,
                mode=mode,
                on_decision=lambda req, dec: logger.event(
                    "risk",
                    action=req.action.value,
                    target=req.target_description,
                    level=dec.level.value,
                    rule=dec.rule_id,
                ),
            )
        )
        policy_note = {
            "allowlist": allowlist.describe(),
            "widened": list(allowlist.notes),
            "risk_mode": mode,
            "redaction": "on",
        }
    else:
        policy_note = {"guardrails": "disabled for this run"}

    def make_driver():
        driver = WebPlaywrightDriver(
            headless=headless,
            capture=capture,
            gates=gates,
            trace=trace,
        ).start()
        if allowlist is not None:
            # Also at the network layer, so a redirect or a form post is subject to
            # the same policy as an explicit navigate.
            driver.add_route_guard(
                blocks.guard_for(
                    allowlist,
                    on_block=lambda url, reason, kind: logger.event(
                        "blocked", url=url, reason=reason, resource_type=kind
                    ),
                )
            )
        return driver

    engine = ReplayEngine(
        artifact,
        make_driver,
        logger=logger,
        run_id=run_id,
        evidence_dir=run_dir,
        mode=mode,
        strict_fingerprint=strict_fingerprint,
        base_url=base_url,
        injector=injector,
        escalator=escalator,
        redactor=redactor,
        policy=policy_note,
        screenshot_every_step=screenshot_every_step,
        close_driver=not keep_browser,
    )

    try:
        result = engine.run(params)
    finally:
        if blocks.blocked:
            logger.event("blocked_summary", count=len(blocks.blocked), first=blocks.blocked[0][1])
        logger.close()

    if keep_browser and engine.driver is not None:
        _stash_headed_driver(engine.driver)

    return _rename_by_status(result, run_dir, root, label)


_HEADED_DRIVER = None


def close_headed_driver() -> None:
    """Close a window left open after a headed keep-browser run."""
    global _HEADED_DRIVER
    if _HEADED_DRIVER is None:
        return
    try:
        _HEADED_DRIVER.close()
    except Exception:
        pass
    _HEADED_DRIVER = None


def _stash_headed_driver(driver: Any) -> None:
    global _HEADED_DRIVER
    previous = _HEADED_DRIVER
    _HEADED_DRIVER = driver
    if previous is not None and previous is not driver:
        try:
            previous.close()
        except Exception:
            pass


atexit.register(close_headed_driver)


def _rename_by_status(
    result: ReplayResult, run_dir: Path, root: Path, label: str | None
) -> ReplayResult:
    """Insert what the run turned out to demonstrate into its directory name.

    The directory already carries the caller's label from when it was created; this
    adds the status, which is only knowable now. An earlier version used the label
    *instead of* the status when one was given, which meant the injected-fault runs
    were the only ones that did not say how they ended -- exactly the runs a reviewer
    opens first.

    Evidence paths recorded inside the result are rewritten to match, otherwise the
    screenshot links in ``result.json`` would point at a directory that no longer
    exists. The rewrite is on the directory's name rather than its full path, because
    some references are recorded relative to the evidence root and some are absolute,
    and the name is the part they share.
    """
    from ..evidence.naming import STATUS_SLUG, finalise_run_dir, slugify

    name = slugify("replay", STATUS_SLUG.get(result.status.value, "run"), label, result.run_id)
    target = finalise_run_dir(run_dir, root / name)
    if target == run_dir:
        return result

    updated = ReplayResult.model_validate_json(
        result.model_dump_json().replace(run_dir.name, target.name)
    )
    (target / "result.json").write_text(updated.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return updated
