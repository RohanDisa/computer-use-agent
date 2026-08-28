"""Artifact params -> MCP tool input schema. No UI, no selectors, no token."""

from __future__ import annotations

from typing import Any

from ..schema.artifact import Artifact, ParamSpec

_JSON_TYPES = {
    "string": "string",
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
    "date": "string",
}


def tool_name(capability_id: str) -> str:
    return capability_id.replace(".", "_")


def param_schema(spec: ParamSpec) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": _JSON_TYPES.get(spec.type, "string")}
    if spec.description:
        schema["description"] = spec.description
    if spec.pattern:
        schema["pattern"] = spec.pattern
    if spec.type == "date":
        schema["format"] = "date"
    if spec.default is not None and spec.default != "":
        schema["default"] = spec.default
    return schema


def input_schema(artifact: Artifact) -> dict[str, Any]:
    properties = {p.name: param_schema(p) for p in artifact.params}
    properties["mode"] = {
        "type": "string",
        "enum": ["attended", "unattended"],
        "default": "attended",
        "description": "attended = a human is watching; unattended = escalate on risky steps.",
    }
    required = [p.name for p in artifact.params if p.required and p.default is None]
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def output_summary(artifact: Artifact) -> list[dict[str, str]]:
    return [{"name": o.name, "type": o.type, "description": o.description} for o in artifact.outputs]


def risk_summary(artifact: Artifact) -> dict[str, Any]:
    risky = [s.id for s in artifact.steps if s.risk.value == "risky"]
    return {
        "has_risky_steps": bool(risky),
        "risky_step_ids": risky,
        "required_role": "supervisor" if "hold" in artifact.capability_id else "teller",
    }


def tool_descriptor(artifact: Artifact) -> dict[str, Any]:
    return {
        "name": tool_name(artifact.capability_id),
        "capability_id": artifact.capability_id,
        "version": artifact.version,
        "description": artifact.description,
        "inputSchema": input_schema(artifact),
        "outputs": output_summary(artifact),
        "risk": risk_summary(artifact),
    }


def catalog(artifacts: list[Artifact]) -> list[dict[str, Any]]:
    return [tool_descriptor(a) for a in artifacts]
