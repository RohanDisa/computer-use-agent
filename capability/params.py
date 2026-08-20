"""Parameter binding and coercion, run before the session is opened.

Every problem is collected and reported at once. A caller who got three arguments
wrong should learn all three from one run, not one per attempt.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from .errors import ParamValidationError
from .schema.artifact import Artifact, ParamSpec

_TRUE = {"true", "yes", "1", "on"}
_FALSE = {"false", "no", "0", "off"}


def _coerce(spec: ParamSpec, raw: Any) -> Any:
    t = spec.type
    if t == "string":
        if isinstance(raw, bool):
            raise ValueError("expected a string, got a boolean")
        return str(raw)
    if t == "integer":
        if isinstance(raw, bool):
            raise ValueError("expected an integer, got a boolean")
        if isinstance(raw, int):
            return raw
        s = str(raw).strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ValueError(f"{raw!r} is not an integer")
        return int(s)
    if t == "number":
        if isinstance(raw, bool):
            raise ValueError("expected a number, got a boolean")
        if isinstance(raw, (int, float)):
            return float(raw)
        try:
            return float(str(raw).strip().replace(",", ""))
        except ValueError:
            raise ValueError(f"{raw!r} is not a number") from None
    if t == "boolean":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in _TRUE:
            return True
        if s in _FALSE:
            return False
        raise ValueError(f"{raw!r} is not a boolean")
    if t == "date":
        if isinstance(raw, datetime):
            return raw.date().isoformat()
        if isinstance(raw, date):
            return raw.isoformat()
        s = str(raw).strip()
        try:
            return date.fromisoformat(s).isoformat()
        except ValueError:
            raise ValueError(f"{raw!r} is not an ISO date (YYYY-MM-DD)") from None
    raise ValueError(f"unsupported param type {t!r}")


def bind_params(artifact: Artifact, supplied: dict[str, Any] | None) -> dict[str, Any]:
    """Validate, coerce and default the caller's arguments against the artifact.

    Returns the bound values used for ``{{param}}`` substitution throughout the run.
    """
    supplied = dict(supplied or {})
    problems: list[str] = []
    bound: dict[str, Any] = {}

    declared = {p.name for p in artifact.params}
    for extra in sorted(set(supplied) - declared):
        problems.append(
            f"{extra!r}: not a parameter of {artifact.capability_id}. "
            f"Declared: {sorted(declared) or '(none)'}"
        )

    for spec in artifact.params:
        if spec.name not in supplied or supplied[spec.name] is None:
            if spec.default is not None:
                bound[spec.name] = spec.default
            elif spec.required:
                problems.append(f"{spec.name!r}: required ({spec.description})")
            continue

        try:
            value = _coerce(spec, supplied[spec.name])
        except ValueError as exc:
            problems.append(f"{spec.name!r}: {exc}")
            continue

        if spec.pattern is not None and not re.fullmatch(spec.pattern, str(value)):
            shown = "[redacted]" if spec.sensitive else repr(str(value))
            problems.append(f"{spec.name!r}: {shown} does not match /{spec.pattern}/")
            continue

        bound[spec.name] = value

    if problems:
        raise ParamValidationError(problems)
    return bound


def describe_params(artifact: Artifact) -> str:
    """Human-readable signature, used by the CLI and the capability catalog."""
    if not artifact.params:
        return "  (no parameters)"
    lines = []
    for p in artifact.params:
        flags = []
        if not p.required:
            flags.append("optional")
        if p.sensitive:
            flags.append("sensitive")
        if p.pattern:
            flags.append(f"/{p.pattern}/")
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        lines.append(f"  {p.name}: {p.type}{suffix}\n      {p.description}")
    return "\n".join(lines)
