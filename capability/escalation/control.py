"""Who is allowed to drive, enforced rather than announced.

A handoff that consists of printing "over to you" and continuing to hold the browser
is not a handoff. The token here is consulted by a gate on the driver before every
action, so while a human holds the session the automation is *physically unable* to
act -- an attempted action raises instead of racing the person who is typing.

The state machine is small and total. Illegal transitions raise rather than being
tolerated, because the states that matter are the ones nobody planned for: an
operator who walks away, a resume that arrives twice, an abort during a handoff.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from ..drivers.base import ActionRequest
from ..errors import ControlTransferError, NotHoldingControl
from ..schema.control import (
    ALLOWED_TRANSITIONS,
    STATE_HOLDER,
    ControlState,
    ControlTransition,
    Holder,
    HumanAction,
)


@dataclass
class ControlToken:
    """The single source of truth about who holds the session."""

    state: ControlState = ControlState.AUTOMATION_CONTROL
    transitions: list[ControlTransition] = field(default_factory=list)
    human_actions: list[HumanAction] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # -- queries -----------------------------------------------------------

    @property
    def holder(self) -> Holder:
        return STATE_HOLDER[self.state]

    @property
    def automation_may_act(self) -> bool:
        return self.holder is Holder.AUTOMATION

    def require_automation(self, what: str = "act") -> None:
        if not self.automation_may_act:
            raise NotHoldingControl(self.state.value, self.holder.value)

    # -- transitions -------------------------------------------------------

    def _to(self, target: ControlState, actor: str, note: str | None = None) -> None:
        with self._lock:
            if target not in ALLOWED_TRANSITIONS[self.state]:
                raise ControlTransferError(
                    f"cannot move from {self.state.value} to {target.value}. "
                    f"Legal from here: {sorted(s.value for s in ALLOWED_TRANSITIONS[self.state]) or ['(none)']}"
                )
            transition = ControlTransition(
                from_state=self.state, to_state=target, actor=actor, note=note
            )
            self.state = target
            self.transitions.append(transition)
            self.human_actions.append(
                HumanAction(
                    kind="control_transition",
                    detail=f"{transition.from_state.value} -> {target.value} by {actor}",
                    before=transition.from_state.value,
                    after=target.value,
                )
            )

    def request_handoff(self, actor: str = "automation", note: str | None = None) -> None:
        self._to(ControlState.PENDING_HANDOFF, actor, note)

    def accept(self, actor: str = "operator") -> None:
        self._to(ControlState.HUMAN_CONTROL, actor)

    def release(self, actor: str = "operator", note: str | None = None) -> None:
        self._to(ControlState.RESUMING, actor, note)

    def resume(self, actor: str = "automation") -> None:
        self._to(ControlState.AUTOMATION_CONTROL, actor)

    def abort(self, actor: str, reason: str) -> None:
        self._to(ControlState.ABORTED, actor, reason)

    # -- record ------------------------------------------------------------

    def note(self, kind: str, detail: str, before: str | None = None, after: str | None = None) -> None:
        self.human_actions.append(HumanAction(kind=kind, detail=detail, before=before, after=after))  # type: ignore[arg-type]

    def audit(self) -> list[dict[str, Any]]:
        return [action.model_dump(mode="json") for action in self.human_actions]


class ControlGate:
    """Refuses automation actions unless the token says automation holds the session.

    Installed on the driver alongside the allowlist and the risk policy, for the same
    reason: a check the caller has to remember to make is a check that will be
    forgotten in the one code path that mattered.
    """

    name = "control"

    def __init__(self, token: ControlToken) -> None:
        self.token = token

    def check(self, request: ActionRequest) -> None:
        self.token.require_automation(request.action.value)
