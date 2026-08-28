"""Run store: JSON on disk, reusing the evidence directories the core already writes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..schema.results import ReplayResult

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STORE = REPO_ROOT / "artifacts" / "meridian" / "runs.json"
EVIDENCE_ROOT = REPO_ROOT / "evidence"


def _path(store: str | Path | None = None) -> Path:
    return Path(store or DEFAULT_STORE)


def load_runs(store: str | Path | None = None) -> list[dict[str, Any]]:
    path = _path(store)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def record_run(result: ReplayResult, store: str | Path | None = None) -> Path:
    """Append a summary. The full result already lives under evidence_dir."""
    path = _path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = load_runs(path)
    payload = result.model_dump(mode="json", exclude={"step_records"})
    rows.append(payload)
    path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return path


def get_run(run_id: str, store: str | Path | None = None) -> dict[str, Any] | None:
    for row in load_runs(store):
        if row.get("run_id") == run_id:
            return row
    return None


def evidence_dirs(root: str | Path | None = None) -> list[Path]:
    base = Path(root or EVIDENCE_ROOT)
    if not base.exists():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
