"""Handing a stuck run to a person, on the session that is already open.

The requirement this is built around is narrow and easy to get wrong: the human must
land in *this* session, not a fresh one. Starting a new browser and asking someone to
log in again throws away the state the run spent twenty seconds building, and for a
banking flow it can mean a second one-time password. So the driver keeps a remote
debugging endpoint open, ``session_ref`` names it, and the operator attaches to the
live page.

The shared machinery lives in :class:`BaseEscalator`: take control, describe the
situation, record what changed while the human held it, give control back. Subclasses
supply only the part that differs -- how the person is reached.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..schema.control import ControlState, InterventionRequest
from .control import ControlToken


@dataclass
class Handoff:
    """The answer from a handoff, in the shape both the engine and the graph expect."""

    resumed: bool
    note: str = ""
    intervention_path: str | None = None
    aborted: bool = False
    duration_s: float = 0.0
    changed: list[str] = field(default_factory=list)

    def summary(self) -> str:
        verb = "resumed" if self.resumed else ("aborted" if self.aborted else "not resumed")
        return f"{verb} after {self.duration_s:.1f}s: {self.note}"


class BaseEscalator:
    """Control transfer, evidence and state diffing. Subclasses decide how to reach a human."""

    def __init__(self, token: ControlToken | None = None, logger: Any = None, actor: str = "operator") -> None:
        self.token = token or ControlToken()
        self.logger = logger
        self.actor = actor
        self.history: list[Handoff] = []

    # -- subclass hook -----------------------------------------------------

    def hold(self, request: InterventionRequest, driver: Any) -> tuple[bool, str]:
        """Block until the human is done. Return (resume?, what they did)."""
        raise NotImplementedError

    # -- the protocol the engine and the graph call ------------------------

    def escalate(self, request: InterventionRequest, driver: Any) -> Handoff:
        started = time.monotonic()
        before_url = _location(driver)

        self.token.request_handoff(note=request.suggested_action)
        self.token.accept(self.actor)
        self._log("control_transferred", to="human", state=self.token.state.value, reason=request.reason)

        path = self._write_request(request)
        lifted = _suspend_guards(driver)
        if lifted:
            self._log("route_guards_suspended", count=lifted, why="the session belongs to a human")

        try:
            resume, note = self.hold(request, driver)
        except KeyboardInterrupt:
            resume, note = False, "the operator interrupted the handoff"
        except Exception as exc:  # a broken operator channel must not strand the token
            resume, note = False, f"the handoff failed: {type(exc).__name__}: {exc}"
        finally:
            restored = _resume_guards(driver)
            if restored:
                self._log("route_guards_restored", count=restored)

        after_url = _location(driver)
        changed = []
        if before_url != after_url:
            changed.append(f"location: {before_url} -> {after_url}")
            self.token.note("url_change", "the human moved the session", before_url, after_url)
        if note:
            self.token.note("note", note)

        if resume:
            self.token.release(self.actor, note)
            self.token.resume()
        else:
            self.token.abort(self.actor, note or "not resumed")

        handoff = Handoff(
            resumed=resume,
            note=note,
            intervention_path=path,
            aborted=not resume,
            duration_s=time.monotonic() - started,
            changed=changed,
        )
        self.history.append(handoff)
        self._log(
            "control_returned",
            to="automation" if resume else "nobody",
            state=self.token.state.value,
            resumed=resume,
            note=note,
            changed=changed,
        )
        self._write_resolution(request, handoff)
        return handoff

    # -- evidence ----------------------------------------------------------

    def _write_request(self, request: InterventionRequest) -> str | None:
        if self.logger is None:
            return None
        return str(self.logger.write_json("intervention_request.json", request.model_dump(mode="json")))

    def _write_resolution(self, request: InterventionRequest, handoff: Handoff) -> None:
        if self.logger is None:
            return
        self.logger.write_json(
            "intervention_resolution.json",
            {
                "run_id": request.run_id,
                "reason": request.reason,
                "step_index": request.step_index,
                "resumed": handoff.resumed,
                "note": handoff.note,
                "duration_s": round(handoff.duration_s, 2),
                "changed": handoff.changed,
                # The control ledger is the audit trail: every transition, who made
                # it, and what moved while the human held the session.
                "control_transitions": [t.model_dump(mode="json") for t in self.token.transitions],
                "human_actions": self.token.audit(),
            },
        )

    def _log(self, kind: str, **fields: Any) -> None:
        if self.logger is not None:
            self.logger.event(kind, **fields)


class ConsoleEscalator(BaseEscalator):
    """Reaches a human at the terminal that started the run.

    Deliberately the whole interface. A ticketing integration would be more
    impressive and would demonstrate nothing extra: what has to be proved is that the
    session survives the handoff, and a prompt on stdout proves that as well as a
    webhook would.
    """

    def __init__(self, *args, stream=None, prompt_input: Callable[[str], str] = input, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.prompt_input = prompt_input
        self._stream = stream

    def _print(self, text: str = "") -> None:
        import sys

        print(text, file=self._stream or sys.stderr, flush=True)

    def hold(self, request: InterventionRequest, driver: Any) -> tuple[bool, str]:
        self._print("\n" + "=" * 72)
        self._print(f"  HANDOFF REQUESTED -- {request.reason.replace('_', ' ')}")
        self._print("=" * 72)
        self._print(f"  goal          : {request.goal}")
        self._print(f"  step          : {request.step_index} -- {request.step_description}")
        self._print(f"  why           : {request.suggested_action or '(not given)'}")
        if request.expected_state:
            self._print(f"  expected      : {request.expected_state}")
        self._print(f"  now at        : {request.observed_state}")
        if request.screenshot is not None:
            self._print(f"  screenshot    : {request.screenshot.path}")
        self._print("")
        self._print("  The browser window in front of you IS this run's session. Fix the")
        self._print("  situation in it directly; do not open a new tab or log in again.")
        self._print(f"  To drive it from another process instead:")
        self._print(f"      capability attach --session {request.session_ref}")
        self._print("")
        self._print("  The automation cannot act until you hand the session back.")
        self._print("=" * 72)

        answer = self.prompt_input("  [r]esume, [a]bort, or describe what you did then Enter: ").strip()
        if answer.lower() in ("a", "abort", "q", "quit"):
            return False, "the operator aborted the run"
        note = answer if answer.lower() not in ("", "r", "resume") else "the operator resolved it manually"
        return True, note


class ScriptedEscalator(BaseEscalator):
    """A programmatic operator: a callback that fixes the session and says what it did.

    This is how the handoff is tested end to end without a person. The callback is
    handed the live driver, but it is expected to work the way a human does -- through
    ``driver.page`` or an attachment over ``session_ref`` -- rather than through
    ``driver.act``. That is not a testing convenience: the control gate exists to stop
    *the automation* acting during a handoff, and calling ``driver.act`` here is the
    automation acting. It is correct for that to be refused, and there is a test that
    it is.
    """

    def __init__(self, handler: Callable[[InterventionRequest, Any], tuple[bool, str] | bool], **kwargs) -> None:
        super().__init__(**kwargs)
        self.handler = handler
        self.seen: list[InterventionRequest] = []

    def hold(self, request: InterventionRequest, driver: Any) -> tuple[bool, str]:
        self.seen.append(request)
        result = self.handler(request, driver)
        if isinstance(result, tuple):
            return result
        return bool(result), "handled by a scripted operator"


class AbortingEscalator(BaseEscalator):
    """Never resumes. Models an unattended run with nobody on call."""

    def hold(self, request: InterventionRequest, driver: Any) -> tuple[bool, str]:
        return False, "no operator was available"


def _suspend_guards(driver: Any) -> int:
    suspend = getattr(driver, "suspend_route_guards", None)
    try:
        return suspend() if suspend else 0
    except Exception:
        return 0


def _resume_guards(driver: Any) -> int:
    resume = getattr(driver, "resume_route_guards", None)
    try:
        return resume() if resume else 0
    except Exception:
        return 0


def _location(driver: Any) -> str:
    try:
        return driver.current_location()
    except Exception:
        return "(unavailable)"
