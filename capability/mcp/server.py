"""MCP server: one tool per recorded capability, plus list_capabilities.

Invoking a tool runs the existing deterministic replay and returns ReplayResult.
This process never opens a browser of its own and never bypasses the guarded driver.

Stdio JSON-RPC (MCP) for agents. The dashboard uses the HTTP read path instead.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from ..adapters.meridian import ARTIFACTS_DIR
from ..store import latest_by_id
from .invoke import invoke, result_as_tool_content
from .tools import catalog, tool_name


PROTOCOL_VERSION = "2024-11-05"


def _tools() -> list[dict[str, Any]]:
    artifacts = list(latest_by_id(ARTIFACTS_DIR).values())
    tools = [
        {
            "name": "list_capabilities",
            "description": (
                "Catalog of recorded MERIDIAN CORE capabilities. Returns id, version, "
                "description, typed params/outputs, risk summary, and required role."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        }
    ]
    for item in catalog(artifacts):
        tools.append(
            {
                "name": item["name"],
                "description": item["description"],
                "inputSchema": item["inputSchema"],
            }
        )
    return tools


def _call_tool(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    if name == "list_capabilities":
        artifacts = list(latest_by_id(ARTIFACTS_DIR).values())
        return {"capabilities": catalog(artifacts)}
    result = invoke(name, arguments)
    return result_as_tool_content(result)


def _respond(msg_id: object, result: object) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: object, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        return _respond(
            msg_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "meridian-core", "version": "1.0"},
            },
        )
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return _respond(msg_id, {"tools": _tools()})
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            payload = _call_tool(name, arguments)
        except KeyError as exc:
            return _error(msg_id, -32601, str(exc))
        except Exception as exc:  # structured result, not a crash of the server
            return _respond(
                msg_id,
                {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            )
        text = json.dumps(payload, indent=2)
        return _respond(
            msg_id,
            {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": False},
        )
    if method == "ping":
        return _respond(msg_id, {})
    if msg_id is None:
        return None
    return _error(msg_id, -32601, f"method not found: {method}")


def serve_stdio() -> None:
    """MCP over stdin/stdout. One JSON object per line."""
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            continue
        reply = handle(message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


def main() -> None:
    from ..cli import _load_env

    _load_env()
    serve_stdio()


if __name__ == "__main__":
    main()
