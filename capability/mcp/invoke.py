"""Tool call -> replay run -> ReplayResult. No business logic, no browser of its own."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.meridian import ARTIFACTS_DIR, meridian_replay_kwargs
from ..replay.engine import replay
from ..schema.results import ReplayResult
from ..store import latest_by_id
from .runs import record_run
from .tools import tool_name

WRAPPER_KEYS = frozenset({"mode", "inject", "headed", "label"})


def load_catalog(directory: str | Path | None = None) -> dict[str, Any]:
    directory = Path(directory or ARTIFACTS_DIR)
    by_id = latest_by_id(directory)
    by_tool = {tool_name(a.capability_id): a for a in by_id.values()}
    return {"by_id": by_id, "by_tool": by_tool}


def invoke(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    artifacts_dir: str | Path | None = None,
    evidence_root: str | Path = "evidence",
    headed: bool = False,
    safety: bool = True,
    escalator: Any | None = None,
) -> ReplayResult:
    """Run the named capability. ``name`` is a tool name or a capability id."""
    arguments = dict(arguments or {})
    catalog = load_catalog(artifacts_dir)
    artifact = catalog["by_tool"].get(name) or catalog["by_id"].get(name)
    if artifact is None:
        known = sorted(catalog["by_tool"]) or "(none)"
        raise KeyError(f"no capability {name!r}. Known tools: {known}")

    mode = str(arguments.pop("mode", "attended") or "attended")
    query_inject = arguments.pop("inject", None)
    headed = bool(arguments.pop("headed", headed))
    label = arguments.pop("label", None) or artifact.capability_id.split(".")[-1]
    params = {k: v for k, v in arguments.items() if k not in WRAPPER_KEYS}

    kwargs = meridian_replay_kwargs(params, mode=mode, query_inject=query_inject)
    result = replay(
        artifact,
        params,
        evidence_root=evidence_root,
        label=label,
        headless=not headed,
        keep_browser=headed,
        safety=safety,
        screenshot_every_step=False,
        escalator=escalator,
        **kwargs,
    )
    record_run(result)
    return result


def result_as_tool_content(result: ReplayResult) -> dict[str, Any]:
    """Structured tool result. A business outcome is a result, not a thrown error."""
    return {
        "status": result.status.value,
        "ok": result.ok,
        "capability_id": result.capability_id,
        "version": result.version,
        "run_id": result.run_id,
        "outputs": result.outputs,
        "outcome": result.outcome.model_dump(mode="json") if result.outcome else None,
        "failure": result.failure.model_dump(mode="json") if result.failure else None,
        "evidence_dir": result.evidence_dir,
        "intervention_ref": result.intervention_ref,
        "duration_ms": result.duration_ms,
        "steps_executed": result.steps_executed,
        "steps_total": result.steps_total,
        "summary": result.summary_line(),
    }
