"""Discovery: a model explores a live application once, and a capability comes out.

The output of this package is not a completed task. It is an artifact -- a reviewable,
versioned description of how the task is done -- which is the thing that gets reused.
The task being completed along the way is a side effect.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import urlsplit

from ..schema.artifact import Artifact
from .llm import (
    AnthropicClient,
    Decision,
    GroqClient,
    LLMClient,
    LLMError,
    OpenAIClient,
    ScriptedLLM,
    available_providers,
    build_client,
    parse_decision,
)
from .recorder import Recorder, TraceEntry, candidates_for, derive_assertion, describe

__all__ = [
    "AnthropicClient",
    "Decision",
    "DiscoveryResult",
    "GroqClient",
    "LLMClient",
    "LLMError",
    "OpenAIClient",
    "Recorder",
    "ScriptedLLM",
    "TraceEntry",
    "available_providers",
    "build_client",
    "candidates_for",
    "derive_assertion",
    "describe",
    "discover",
    "parse_decision",
]

DEFAULT_BUDGET = 70


@dataclass
class DiscoveryResult:
    status: Literal["recorded", "gave_up", "budget_exhausted", "escalated", "failed"]
    run_id: str
    goal: str
    steps_taken: int
    evidence_dir: str
    artifact: Artifact | None = None
    artifact_path: str | None = None
    outcome_code: str | None = None
    interventions: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "recorded"

    def summary_line(self) -> str:
        bits = [self.status.upper(), f"{self.steps_taken} steps"]
        if self.artifact is not None:
            bits.append(f"{self.artifact.capability_id} v{self.artifact.version}")
        if self.outcome_code:
            bits.append(f"outcome={self.outcome_code}")
        if self.error:
            bits.append(self.error)
        return " | ".join(bits)


def suggest_capability_id(goal: str, entry_url: str) -> str:
    """A dotted slug from the application and the goal, e.g. ``parabank.open_account``.

    Only a default. A capability id is an API name that other systems will call, so
    it deserves to be chosen deliberately -- the CLI takes one explicitly.
    """
    path = [p for p in urlsplit(entry_url).path.split("/") if p]
    app = _slug(path[0]) if path else _slug(urlsplit(entry_url).hostname or "app")
    words = [w for w in re.findall(r"[a-z]+", goal.lower()) if w not in _STOPWORDS][:4]
    return f"{app}.{'_'.join(words) or 'capability'}"


_STOPWORDS = {"the", "a", "an", "of", "for", "to", "in", "on", "and", "with", "my", "its", "is"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_") or "app"


def discover(
    goal: str,
    entry_url: str,
    *,
    llm: LLMClient | None = None,
    params: dict[str, Any] | None = None,
    capability_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    budget: int = DEFAULT_BUDGET,
    mode: str = "attended",
    headless: bool = True,
    base_url: str | None = None,
    evidence_root: str | Path = "evidence",
    artifacts_dir: str | Path = "artifacts",
    save: bool = True,
    safety: bool = True,
    escalator: Any | None = None,
    extra_gates: Iterable[Any] = (),
    screenshots: bool = True,
    trace: bool = True,
    echo: bool = False,
    run_id: str | None = None,
    allowlist_path: str | Path | None = None,
    risk_policy_path: str | Path | None = None,
) -> DiscoveryResult:
    """Explore once, under the same guardrails replay runs under, and record what worked."""
    from ..drivers.web_playwright import WebPlaywrightDriver
    from ..evidence.capture import EvidenceCapture
    from ..evidence.logger import RunLogger, new_run_id
    from ..safety import Allowlist, BlockLog, Redactor, RiskGate, RiskPolicy
    from ..store import next_version, save_artifact
    from .graph import DiscoveryContext, build_graph, outcome_from

    params = params or {}
    run_id = run_id or new_run_id()
    run_dir = Path(evidence_root) / f"discovery-{run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)

    if base_url:
        entry_url = _rebase(entry_url, base_url)

    allowlist = None
    if safety:
        allowlist = Allowlist.load(allowlist_path) if allowlist_path else Allowlist.load()
        allowlist = allowlist.widen(entry_url, "entry point supplied for this discovery run")
    redactor = Redactor.load() if safety else Redactor.disabled()
    for key, value in params.items():
        if re.search(r"pass(word|wd)?|secret|token|pin", key, re.IGNORECASE):
            redactor.register_secret(value, key)

    capture = EvidenceCapture(run_dir, redactor=redactor)
    logger = RunLogger(run_dir, redactor=redactor, echo=echo)
    policy = (
        RiskPolicy.load(risk_policy_path) if risk_policy_path else RiskPolicy.load()
    )

    gates = list(extra_gates)
    if escalator is not None:
        from ..escalation import gates_for

        gates.extend(gates_for(escalator))
        if getattr(escalator, "logger", None) is None:
            escalator.logger = logger

    if safety:
        assert allowlist is not None
        gates.append(allowlist)
        gates.append(
            RiskGate(
                policy,
                mode=mode,
                on_decision=lambda req, dec: logger.event(
                    "risk", action=req.action.value, target=req.target_description,
                    level=dec.level.value, rule=dec.rule_id,
                ),
            )
        )

    if llm is None:
        llm = build_client()

    logger.event(
        "discovery_start",
        goal=goal,
        entry_url=entry_url,
        run_id=run_id,
        model=llm.name,
        budget=budget,
        mode=mode,
        params=params,
        policy={"allowlist": allowlist.describe() if allowlist else "disabled", "risk_mode": mode},
    )

    driver = WebPlaywrightDriver(headless=headless, capture=capture, gates=gates, trace=trace).start()
    blocks = BlockLog()
    if allowlist is not None:
        driver.add_route_guard(
            blocks.guard_for(
                allowlist,
                on_block=lambda url, reason, kind: logger.event("blocked", url=url, reason=reason),
            )
        )

    recorder = Recorder(
        goal=goal, run_id=run_id, params=params, policy=policy,
        redactor=redactor, model_name=llm.name,
    )
    ctx = DiscoveryContext(
        driver=driver, llm=llm, recorder=recorder, logger=logger,
        params=params, escalator=escalator, policy=policy, screenshots=screenshots,
    )

    status: str = "failed"
    error: str | None = None
    final: dict[str, Any] = {}
    try:
        driver.navigate(entry_url)
        graph = build_graph(ctx)
        final = graph.invoke(
            {
                "goal": goal, "step": 0, "budget": budget, "status": "running",
                "note": "", "history": [], "state_hashes": [], "signatures": [],
                "no_progress": 0, "bad_replies": 0,
            },
            # Each turn is three nodes, plus room for retries and a handoff. Without
            # this LangGraph's default of 25 would cut a normal run off mid-flow.
            config={"recursion_limit": budget * 6 + 30},
        )
        status = final.get("status", "failed")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.event("discovery_failed", error=error)
    finally:
        driver.close()

    artifact: Artifact | None = None
    artifact_path: str | None = None
    if status == "recorded" and recorder.entries:
        try:
            capability_id = capability_id or suggest_capability_id(goal, entry_url)
            artifact = recorder.build(
                capability_id=capability_id,
                name=name or goal[:80],
                description=description or f"Discovered from the goal: {goal}",
                entry_url=entry_url,
                final_expectation=final.get("final_expectation", ""),
                outcome=outcome_from(final, ctx.observation),
                version=next_version(artifacts_dir, capability_id) if save else 1,
            )
            if save:
                artifact_path = str(save_artifact(artifact, artifacts_dir, redactor=redactor))
            logger.write_json("artifact.json", artifact.model_dump(mode="json", exclude_none=True))
            logger.event("artifact_recorded", capability_id=artifact.capability_id, version=artifact.version,
                         steps=len(artifact.steps), params=[p.name for p in artifact.params])
        except Exception as exc:
            status, error = "failed", f"recording failed: {type(exc).__name__}: {exc}"
            logger.event("recording_failed", error=error)

    result = DiscoveryResult(
        status=status,  # type: ignore[arg-type]
        run_id=run_id,
        goal=goal,
        steps_taken=final.get("step", len(recorder.entries)),
        evidence_dir=str(run_dir),
        artifact=artifact,
        artifact_path=artifact_path,
        outcome_code=final.get("outcome_code"),
        interventions=ctx.interventions,
        error=error,
    )
    logger.write_json(
        "result.json",
        {
            "status": result.status, "run_id": run_id, "goal": goal,
            "steps_taken": result.steps_taken, "artifact_path": artifact_path,
            "outcome_code": result.outcome_code, "error": error,
            "blocked_requests": len(blocks.blocked),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    logger.close()
    return result


def _rebase(url: str, base_url: str) -> str:
    from urllib.parse import urlunsplit

    src, dst = urlsplit(url), urlsplit(base_url)
    return urlunsplit((dst.scheme or src.scheme, dst.netloc or src.netloc, src.path, src.query, src.fragment))
