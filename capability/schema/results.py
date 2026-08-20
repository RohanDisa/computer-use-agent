"""What a replay run returns to its caller.

The contract that matters here is that SUCCESS and BUSINESS_OUTCOME are both
non-error returns. A capability that reports "that account does not exist" has
worked correctly; it has not failed. Replay never raises for a business outcome.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .artifact import Strategy


class EvidenceRef(BaseModel):
    """A pointer to something on disk that shows what happened."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["screenshot", "trace", "page_snapshot", "log", "dom_dump"]
    path: str
    label: str
    captured_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ErrorClass(str, Enum):
    """The four-way classification every observed state gets put through.

    Order is meaningful and is enforced in ``replay/classifier.py``: declared
    business outcomes are checked first, then recoverable rules, then escalation
    conditions, and only then does something become a hard failure. Defaulting the
    other way -- treating anything unexpected as a crash -- is the failure mode this
    taxonomy exists to avoid.
    """

    BUSINESS_OUTCOME = "business_outcome"
    RECOVERABLE = "recoverable"
    ESCALATE = "escalate"
    HARD_FAILURE = "hard_failure"


class ReplayStatus(str, Enum):
    SUCCESS = "success"
    BUSINESS_OUTCOME = "business_outcome"
    FAILED = "failed"
    ESCALATED = "escalated"


class DriftWarning(BaseModel):
    """The application moved but the run survived. Recorded, never fatal on its own.

    Fall-through to a lower rung is the early-warning signal that an artifact is
    aging: it still works, but it is now leaning on a less portable strategy than
    the one it was recorded with.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "rung_fallthrough",
        "fingerprint_mismatch",
        "app_fingerprint_mismatch",
        "recoverable_retry",
        "slow_step",
    ]
    step_id: str | None = None
    step_index: int | None = None
    detail: str
    expected: str | None = None
    observed: str | None = None
    matched_rung: Strategy | None = None


class FailureDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    step_index: int
    error_class: ErrorClass
    expected: str
    observed: str
    matched_rung: Strategy | None = None
    message: str = ""
    evidence: list[EvidenceRef] = Field(default_factory=list)


class BusinessOutcomeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    description: str
    detected_at_step: int
    detected_by: str  # the assertion that fired
    evidence: list[EvidenceRef] = Field(default_factory=list)


class StepRecord(BaseModel):
    """Per-step audit row. Written to run.jsonl and summarised in the result."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    step_index: int
    action: str
    target_description: str | None = None
    matched_rung: Strategy | None = None
    resolution_ms: int = 0
    duration_ms: int = 0
    checkpoint_passed: bool | None = None
    retries: int = 0
    classification: ErrorClass | None = None
    note: str | None = None


class ReplayResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ReplayStatus
    capability_id: str
    version: int
    run_id: str
    outputs: dict[str, Any] | None = None
    outcome: BusinessOutcomeResult | None = None
    failure: FailureDetail | None = None
    steps_executed: int = 0
    steps_total: int = 0
    duration_ms: int = 0
    drift_warnings: list[DriftWarning] = Field(default_factory=list)
    step_records: list[StepRecord] = Field(default_factory=list)
    evidence_dir: str = ""
    intervention_ref: str | None = None
    mode: Literal["attended", "unattended"] = "attended"

    @property
    def ok(self) -> bool:
        """True when the capability did its job, whatever the answer turned out to be."""
        return self.status in (ReplayStatus.SUCCESS, ReplayStatus.BUSINESS_OUTCOME)

    def summary_line(self) -> str:
        bits = [f"{self.status.value.upper()}", f"{self.capability_id} v{self.version}"]
        if self.outcome:
            bits.append(f"outcome={self.outcome.code}")
        if self.failure:
            bits.append(f"failed at step {self.failure.step_index} ({self.failure.error_class.value})")
        bits.append(f"{self.steps_executed}/{self.steps_total} steps")
        bits.append(f"{self.duration_ms}ms")
        if self.drift_warnings:
            bits.append(f"{len(self.drift_warnings)} drift warning(s)")
        return " | ".join(bits)
