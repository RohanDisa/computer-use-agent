"""Thin HTTP read path for the dashboard. Invocation is MCP; history is REST."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

from .runs import evidence_dirs, get_run, load_runs
from .tools import catalog
from ..adapters.meridian import ARTIFACTS_DIR
from ..store import latest_by_id


def _json(handler: BaseHTTPRequestHandler, payload: object, status: int = 200) -> None:
    body = json.dumps(payload, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)


def handle_read(handler: BaseHTTPRequestHandler) -> bool:
    """True if this was a read-API path and a response was written."""
    parsed = urlparse(handler.path)
    path = parsed.path.rstrip("/") or "/"

    if path == "/api/capabilities":
        artifacts = list(latest_by_id(ARTIFACTS_DIR).values())
        _json(handler, catalog(artifacts))
        return True

    if path == "/api/runs":
        _json(handler, load_runs())
        return True

    if path.startswith("/api/runs/"):
        run_id = path.split("/api/runs/", 1)[1]
        row = get_run(run_id)
        if row is None:
            _json(handler, {"error": "not found", "run_id": run_id}, status=404)
            return True
        _json(handler, row)
        return True

    if path == "/api/evidence":
        rows = [
            {"name": p.name, "path": str(p), "has_result": (p / "result.json").exists()}
            for p in evidence_dirs()
        ]
        _json(handler, rows)
        return True

    return False
