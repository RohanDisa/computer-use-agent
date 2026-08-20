"""The discovery loop, as a LangGraph state machine.

perceive -> decide -> act -> perceive ... until the goal is met, the budget runs
out, or the loop needs a human.

Why a graph rather than a while loop, given that the shape is a cycle: the
interesting states are not the happy path. Escalation and stuck-detection are
edges, not tangled conditionals. Making the states explicit also means the
transcript of a run reads as a sequence of named states, which is what someone
debugging a bad recording actually wants.

Handoff is in-process and blocking. The graph is compiled with no checkpointer
and run with a single ``invoke``. If an operator is attached, the escalate node
waits on that handoff and, on resume, continues the same invoke from perceive.
If nobody is on call, the node writes an intervention request and the invoke
ends. There is no saved graph checkpoint to resume later.

The state held by the graph is plain data on purpose. Live browser handles and
observations live in a context object beside it, so the graph state stays small
and loggable.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, TypedDict

from langgraph.graph import END, StateGraph

from ..drivers.base import IndexedElement, Observation, ResolvedElement
from ..errors import AmbiguousTargetError, CapabilityError, RiskBlocked, TargetResolutionError
from ..evidence.logger import RunLogger
from ..schema.artifact import ActionType, Artifact, Assertion, BusinessOutcome, Strategy, Target
from ..schema.control import InterventionRequest
from ..safety.risk import RiskPolicy
from . import prompts
from .llm import Decision, LLMClient, LLMError
from .recorder import Recorder, TraceEntry, candidates_for, describe, fingerprint_for

#: How many times the model may take the same action on the same screen before the
#: loop admits it is stuck.
#:
#: The obvious rule -- count unchanged screens -- is wrong, and the fixture caught it:
#: reading three fields off one page changes nothing on that page three times in a
#: row, and a flow that extracts several outputs would be declared stuck for doing
#: exactly what it was asked to do. What actually indicates a loop is the same
#: decision on the same screen, so that is what is counted.
NO_PROGRESS_LIMIT = 3

#: One repeat is a retry. Two is a pattern worth pointing out before giving up on it.
NO_PROGRESS_WARN = 2

#: How many malformed or unusable model replies to tolerate before giving up. The
#: model is told what it got wrong and asked again; if it cannot recover, the
#: problem is not transient.
BAD_REPLY_LIMIT = 3

DiscoveryStatus = Literal["running", "recorded", "gave_up", "budget_exhausted", "escalated", "failed"]


class DiscoveryState(TypedDict, total=False):
    goal: str
    step: int
    budget: int
    status: DiscoveryStatus
    note: str
    history: list[dict[str, Any]]
    state_hashes: list[str]
    signatures: list[str]
    no_progress: int
    bad_replies: int
    outcome_code: str | None
    final_expectation: str
    reason: str


@dataclass
class DiscoveryContext:
    """Everything live: the browser, the model, the recorder, the log.

    Deliberately not in the graph state. A browser handle cannot be serialised,
    and this loop does not persist graph checkpoints -- handoff blocks in-process.
    """

    driver: Any
    llm: LLMClient
    recorder: Recorder
    logger: RunLogger
    params: dict[str, Any] = field(default_factory=dict)
    escalator: Any | None = None
    policy: RiskPolicy | None = None
    screenshots: bool = True

    observation: Observation | None = None
    decision: Decision | None = None
    interventions: list[str] = field(default_factory=list)


def build_graph(ctx: DiscoveryContext):
    """Compile the loop. The nodes close over ``ctx``; the state stays serialisable."""

    # -- nodes -------------------------------------------------------------

    def perceive(state: DiscoveryState) -> DiscoveryState:
        ctx.driver.invalidate_perception()
        observation = ctx.driver.perceive(
            screenshot=ctx.screenshots, label=f"step-{state['step']:02d}"
        )
        ctx.observation = observation

        hashes = list(state.get("state_hashes", [])) + [observation.state_hash()]
        ctx.logger.event(
            "perceive",
            step=state["step"],
            location=observation.location,
            elements=len(observation.elements),
            state_hash=hashes[-1],
        )
        return {**state, "state_hashes": hashes}

    def decide(state: DiscoveryState) -> DiscoveryState:
        assert ctx.observation is not None
        note = state.get("note", "")
        if state.get("no_progress", 0) >= NO_PROGRESS_WARN:
            note = prompts.NO_PROGRESS_NOTE.format(count=state["no_progress"] + 1)

        user = prompts.render_turn(
            goal=state["goal"],
            observation=ctx.observation,
            history=state.get("history", []),
            step_number=state["step"],
            budget=state["budget"],
            params=ctx.params,
            note=note,
        )
        ctx.logger.append_jsonl(
            "llm_transcript.jsonl",
            {"step": state["step"], "role": "user", "content": user},
        )

        try:
            decision = ctx.llm.decide(prompts.SYSTEM, user)
        except LLMError as exc:
            ctx.logger.event("llm_error", step=state["step"], error=str(exc))
            return {
                **state,
                "bad_replies": state.get("bad_replies", 0) + 1,
                "note": f"Your previous reply could not be read: {exc}",
            }

        ctx.decision = decision
        ctx.logger.append_jsonl(
            "llm_transcript.jsonl",
            {"step": state["step"], "role": "assistant", "content": decision.model_dump(mode="json")},
        )
        signatures = list(state.get("signatures", [])) + [
            f"{ctx.observation.state_hash()}|{decision.describe()}"
        ]
        repeats = _trailing_repeats(signatures)
        ctx.logger.event(
            "decide",
            step=state["step"],
            action=decision.action,
            element=decision.element_index,
            param=decision.param_name,
            confidence=decision.confidence,
            thought=decision.thought,
            repeats=repeats or None,
        )
        return {**state, "note": "", "bad_replies": 0, "signatures": signatures, "no_progress": repeats}

    def act(state: DiscoveryState) -> DiscoveryState:
        assert ctx.observation is not None and ctx.decision is not None
        decision, before = ctx.decision, ctx.observation
        started = time.monotonic()

        element = _element_for(decision, before)
        if decision.needs_element and element is None:
            valid = ", ".join(str(e.index) for e in before.elements[:40])
            return {
                **state,
                "bad_replies": state.get("bad_replies", 0) + 1,
                "note": prompts.BAD_INDEX_NOTE.format(index=decision.element_index, valid=valid),
            }

        try:
            target, resolved, verified = _reach(ctx, element, before)
            read_value = _perform(ctx, decision, resolved, element)
        except RiskBlocked as exc:
            ctx.logger.event("risk_blocked", step=state["step"], detail=str(exc))
            return {**state, "status": "escalated", "reason": str(exc)}
        except CapabilityError as exc:
            ctx.logger.event("act_failed", step=state["step"], error=str(exc))
            return {
                **state,
                "bad_replies": state.get("bad_replies", 0) + 1,
                "note": prompts.FAILED_ACTION_NOTE.format(error=exc),
            }

        after = ctx.driver.perceive()
        ctx.observation = after

        ctx.recorder.record(
            TraceEntry(
                action=ActionType(decision.action),
                before=before,
                after=after,
                element=element,
                target=target,
                ladder_verified=verified,
                value=_bound_value(decision, element),
                param_name=decision.param_name,
                expected_after=decision.expected_after,
                thought=decision.thought,
                url=decision.value if decision.action == "navigate" else None,
                read_value=read_value,
            )
        )

        history = list(state.get("history", []))
        history.append(
            {
                "index": state["step"],
                "action": decision.action,
                "target_description": describe(element) if element else decision.value,
                "value": _loggable_value(ctx, decision),
                "result": f"now at {after.location.rsplit('/', 1)[-1]}",
            }
        )
        ctx.logger.event(
            "act",
            step=state["step"],
            action=decision.action,
            target=describe(element) if element else decision.value,
            value=_loggable_value(ctx, decision),
            ladder_verified=verified,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return {**state, "step": state["step"] + 1, "history": history, "note": ""}

    def escalate(state: DiscoveryState) -> DiscoveryState:
        """Stop, describe the situation, and hand over the session that is already open.

        Blocks here if an operator is attached. With nobody on call the invoke ends
        after the intervention request is written -- it does not save a checkpoint.
        """
        assert ctx.observation is not None
        reason = state.get("reason") or "the loop could not make progress"
        shot = ctx.observation.screenshot or _try_snapshot(ctx, "escalation")
        request = InterventionRequest(
            run_id=ctx.recorder.run_id,
            capability_id="(discovery)",
            goal=state["goal"],
            step_index=state["step"],
            step_description=(ctx.decision.describe() if ctx.decision else "no decision"),
            reason=_intervention_reason(state),
            observed_state=ctx.observation.location,
            screenshot=shot,
            session_ref=ctx.driver.session_ref(),
            suggested_action=reason,
        )
        path = ctx.logger.write_json("intervention_request.json", request.model_dump(mode="json"))
        ctx.interventions.append(str(path))
        ctx.logger.event("escalation", step=state["step"], reason=request.reason, detail=reason)

        if ctx.escalator is None:
            return {**state, "status": "escalated"}

        outcome = ctx.escalator.escalate(request, ctx.driver)
        ctx.logger.event(
            "escalation_result", resumed=outcome.resumed, note=outcome.note, step=state["step"]
        )
        if not outcome.resumed:
            return {**state, "status": "escalated"}
        # The human moved the session on. Perception is stale by definition.
        ctx.driver.invalidate_perception()
        return {
            **state,
            "status": "running",
            "note": f"A human took over and did this: {outcome.note}. Continue from the screen below.",
            "no_progress": 0,
            "bad_replies": 0,
            "state_hashes": [],
            "signatures": [],
        }

    def finish(state: DiscoveryState) -> DiscoveryState:
        decision = ctx.decision
        if state.get("status") not in (None, "running"):
            status = state["status"]
        elif decision is not None and decision.action == "done":
            status = "recorded"
        elif state["step"] >= state["budget"]:
            status = "budget_exhausted"
        else:
            status = "gave_up"

        ctx.logger.event(
            "discovery_end",
            status=status,
            steps=state["step"],
            outcome_code=decision.outcome_code if decision else None,
        )
        return {
            **state,
            "status": status,
            "outcome_code": decision.outcome_code if decision else None,
            "final_expectation": decision.expected_after if decision else "",
        }

    # -- edges -------------------------------------------------------------

    def after_decide(state: DiscoveryState) -> str:
        if state.get("bad_replies", 0) >= BAD_REPLY_LIMIT:
            return "escalate"
        if state.get("bad_replies", 0) > 0:
            return "decide"  # the model was told what was wrong; ask again
        decision = ctx.decision
        if decision is None:
            return "escalate"
        if decision.is_terminal:
            return "finish"
        if state.get("no_progress", 0) >= NO_PROGRESS_LIMIT:
            # It has already been warned once and repeated itself anyway.
            return "escalate"
        return "act"

    def after_act(state: DiscoveryState) -> str:
        if state.get("status") == "escalated":
            return "escalate"
        if state.get("bad_replies", 0) >= BAD_REPLY_LIMIT:
            return "escalate"
        if state.get("bad_replies", 0) > 0:
            return "perceive"
        if state["step"] >= state["budget"]:
            return "finish"
        if _two_cycle(state.get("state_hashes", [])):
            return "escalate"
        return "perceive"

    def after_escalate(state: DiscoveryState) -> str:
        return "perceive" if state.get("status") == "running" else "finish"

    builder = StateGraph(DiscoveryState)
    builder.add_node("perceive", perceive)
    builder.add_node("decide", decide)
    builder.add_node("act", act)
    builder.add_node("escalate", escalate)
    builder.add_node("finish", finish)

    builder.set_entry_point("perceive")
    builder.add_edge("perceive", "decide")
    builder.add_conditional_edges(
        "decide", after_decide, {"act": "act", "decide": "decide", "finish": "finish", "escalate": "escalate"}
    )
    builder.add_conditional_edges(
        "act", after_act, {"perceive": "perceive", "finish": "finish", "escalate": "escalate"}
    )
    builder.add_conditional_edges("escalate", after_escalate, {"perceive": "perceive", "finish": "finish"})
    builder.add_edge("finish", END)
    return builder.compile()


# --------------------------------------------------------------------------
# Node helpers
# --------------------------------------------------------------------------


def _trailing_repeats(hashes: list[str]) -> int:
    if not hashes:
        return 0
    count, last = 0, hashes[-1]
    for value in reversed(hashes):
        if value != last:
            break
        count += 1
    return count - 1


def _two_cycle(hashes: list[str], pairs: int = 3) -> bool:
    """True when the last screens are A, B, A, B, A, B.

    The consecutive-repeat detector misses this: each action is new, each screen
    is different from the last, and the run still goes nowhere. That is exactly
    the loop this live ParaBank run died in -- overview, find-transactions, repeat
    until the budget expired -- after the model had already noticed the account
    was not on the page.
    """
    if len(hashes) < pairs * 2:
        return False
    recent = hashes[-pairs * 2 :]
    a, b = recent[0], recent[1]
    if a == b:
        return False
    return all(recent[i] == (a if i % 2 == 0 else b) for i in range(len(recent)))


def _element_for(decision: Decision, observation: Observation) -> IndexedElement | None:
    if decision.element_index is None:
        return None
    try:
        return observation.by_index(decision.element_index)
    except KeyError:
        return None


def _reach(
    ctx: DiscoveryContext, element: IndexedElement | None, observation: Observation
) -> tuple[Target | None, ResolvedElement | None, bool]:
    """Locate the chosen element *through the ladder that is about to be recorded*.

    This is the difference between recording hopefully and recording something
    known to work. Discovery could act directly on the handle it already has --
    it is right there on the perceived element -- but then the first time anyone
    found out whether the recorded description actually locates anything would be
    in production. So the ladder is built first and exercised immediately.

    If it does not resolve, the run continues on the raw handle and the artifact
    records the ladder as unverified rather than silently claiming it works.
    """
    if element is None:
        return None, None, False

    target = Target(
        description=describe(element),
        candidates=candidates_for(element, observation, ctx.recorder.params),
        fingerprint=fingerprint_for(element, ctx.recorder.redactor),
    )
    try:
        resolved = ctx.driver.resolve(target)
        return target, resolved, True
    except (TargetResolutionError, AmbiguousTargetError) as exc:
        ctx.logger.event("ladder_unverified", target=target.description, reason=str(exc))
        return (
            None,
            ResolvedElement(
                target_description=describe(element),
                matched_rung=Strategy.ROLE_NAME,
                _handle=element.handle,
            ),
            False,
        )


def _perform(
    ctx: DiscoveryContext, decision: Decision, resolved: ResolvedElement | None, element: IndexedElement | None
) -> str | None:
    action = decision.action
    if action == "navigate":
        ctx.driver.navigate(decision.value or "")
        return None
    assert resolved is not None
    if action == "read":
        return ctx.driver.read(resolved)
    ctx.driver.act(resolved, ActionType(action), decision.value)
    return None


def _bound_value(decision: Decision, element: IndexedElement | None) -> str | None:
    """What the parameter, if any, is actually bound to.

    For a type or select the value is the text. For a click, there is no typed
    value -- the parameter is the element's own name, as when the thing being
    clicked is the account number in a list of accounts. Recording that binding is
    what lets the recorder turn the target's name into ``{{account_id}}``.
    """
    if decision.value is not None:
        return decision.value
    if decision.param_name and element is not None and decision.action in ("click", "select"):
        return element.name or element.label or None
    return None


def _loggable_value(ctx: DiscoveryContext, decision: Decision) -> str | None:
    """Never log a value that is about to be recorded as a sensitive parameter."""
    if decision.param_name and ctx.recorder.redactor is not None:
        from .recorder import _is_sensitive

        if _is_sensitive(decision.param_name, None):
            return f"[REDACTED:{decision.param_name}]"
    return decision.value


def _intervention_reason(state: DiscoveryState) -> str:
    if state.get("reason", "").startswith("risky action blocked"):
        return "risky_action"
    if state.get("no_progress", 0) >= NO_PROGRESS_LIMIT:
        return "stuck"
    if _two_cycle(state.get("state_hashes", [])):
        return "stuck"
    if state.get("bad_replies", 0) >= BAD_REPLY_LIMIT:
        return "stuck"
    return "unrecoverable"


def _try_snapshot(ctx: DiscoveryContext, label: str):
    try:
        return ctx.driver.snapshot(label)
    except Exception:
        return None


def outcome_from(state: DiscoveryState, observation: Observation | None) -> BusinessOutcome | None:
    """Record the application's own answer as a recognisable outcome.

    When the model gives up because the bank said "no such account", that sentence
    is the most valuable thing the run produced: next time, replay can recognise it
    without a model and report it as a result rather than a failure.
    """
    code = state.get("outcome_code")
    if not code or observation is None:
        return None
    from .recorder import _phrases

    text = " ".join((observation.text or "").split())
    for phrase in _phrases(state.get("final_expectation", "")):
        if len(phrase) >= 6 and phrase.lower() in text.lower():
            return BusinessOutcome(
                code=code,
                description=state.get("final_expectation") or f"The application reported {code}.",
                detect=[Assertion(kind="text_present", value=phrase)],
            )
    return None
