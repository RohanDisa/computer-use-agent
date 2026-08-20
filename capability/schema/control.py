"""Control transfer types: who is allowed to drive the session right now.

The state machine here is not advisory. The driver consults the live token before
every single action and refuses to act when the holder is not AUTOMATION, which is
what makes a handoff a real transfer of control rather than a note in a log.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .results import EvidenceRef


class ControlState(str, Enum):
    AUTOMATION_CONTROL = "automation_control"
    PENDING_HANDOFF = "pending_handoff"
    HUMAN_CONTROL = "human_control"
    RESUMING = "resuming"
    ABORTED = "aborted"


class Holder(str, Enum):
    AUTOMATION = "automation"
    HUMAN = "human"
    NOBODY = "nobody"


#: Legal transitions. Anything not listed raises.
ALLOWED_TRANSITIONS: dict[ControlState, set[ControlState]] = {
    ControlState.AUTOMATION_CONTROL: {ControlState.PENDING_HANDOFF, ControlState.ABORTED},
    ControlState.PENDING_HANDOFF: {ControlState.HUMAN_CONTROL, ControlState.ABORTED},
    ControlState.HUMAN_CONTROL: {ControlState.RESUMING, ControlState.ABORTED},
    ControlState.RESUMING: {ControlState.AUTOMATION_CONTROL, ControlState.ABORTED},
    ControlState.ABORTED: set(),
}

#: Who holds the session in each state. PENDING_HANDOFF belongs to nobody on
#: purpose: automation has stopped and the operator has not accepted yet, so any
#: action arriving in that window is a bug and should be refused.
STATE_HOLDER: dict[ControlState, Holder] = {
    ControlState.AUTOMATION_CONTROL: Holder.AUTOMATION,
    ControlState.PENDING_HANDOFF: Holder.NOBODY,
    ControlState.HUMAN_CONTROL: Holder.HUMAN,
    ControlState.RESUMING: Holder.NOBODY,
    ControlState.ABORTED: Holder.NOBODY,
}

InterventionReason = Literal["stuck", "risky_action", "unrecoverable", "resolution_failed"]


class InterventionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    capability_id: str
    goal: str
    step_index: int
    step_description: str
    reason: InterventionReason
    observed_state: str
    screenshot: EvidenceRef | None = None
    session_ref: str  # identifies the LIVE session, not a new one
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    suggested_action: str | None = None
    expected_state: str | None = None
    status: Literal["open", "accepted", "resolved", "aborted"] = "open"


class ControlTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    from_state: ControlState
    to_state: ControlState
    actor: str
    note: str | None = None


class HumanAction(BaseModel):
    """What changed while the human held the session.

    Not a keystroke recorder. It is a before/after diff of the observable session
    state, which is the part an auditor actually needs: where the session ended up
    and what moved.
    """

    model_config = ConfigDict(extra="forbid")

    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    kind: Literal["control_transition", "url_change", "state_delta", "note"]
    detail: str
    before: str | None = None
    after: str | None = None
