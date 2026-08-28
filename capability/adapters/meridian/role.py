"""Operator-role gate. An ActionGate, not a SurfaceDriver method.

Teller Place Hold is refused here, before the click. The exception is the core's
``RiskBlocked``, so the classifier's taxonomy and ordering do not change: it is
already ESCALATE. That is the point of putting role on a gate rather than in the
engine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from ...drivers.base import ActionRequest
from ...errors import RiskBlocked

DEFAULT_CONFIG = Path(__file__).resolve().parent / "risk_policy.yaml"

SUPERVISOR_IDS = frozenset({"super1", "supervisor", "super"})
TELLER_IDS = frozenset({"teller1", "teller"})


def role_of(params: dict | None) -> str:
    """Derive teller vs supervisor from sign-on params.

    ``operator_role`` wins when the caller set it. Otherwise the operator id is
    mapped: ``super1`` is supervisor, everything else is teller (fail closed).
    """
    params = params or {}
    explicit = str(params.get("operator_role") or "").strip().lower()
    if explicit in {"supervisor", "teller"}:
        return explicit
    operator_id = str(params.get("operator_id") or params.get("operator") or "").strip().lower()
    if operator_id in SUPERVISOR_IDS or operator_id.startswith("super"):
        return "supervisor"
    return "teller"


@dataclass(frozen=True)
class RoleRule:
    id: str
    required_role: str
    action: str | None = None
    path: re.Pattern[str] | None = None
    target_matches: re.Pattern[str] | None = None
    reason: str = ""

    def matches(self, action: str, path: str, target: str) -> bool:
        if self.action is not None and self.action != action:
            return False
        if self.path is not None and not self.path.search(path):
            return False
        if self.target_matches is not None and not self.target_matches.search(target):
            return False
        return True


class RoleGate:
    """Blocks an action the current operator role is not allowed to perform."""

    name = "role"

    def __init__(self, role: str, rules: tuple[RoleRule, ...] = ()) -> None:
        self.role = role
        self.rules = rules

    @classmethod
    def load(cls, role: str, path: str | Path = DEFAULT_CONFIG) -> "RoleGate":
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        rules = tuple(
            RoleRule(
                id=str(entry["id"]),
                required_role=str(entry.get("required_role") or "supervisor"),
                action=entry.get("action"),
                path=re.compile(entry["path"]) if entry.get("path") else None,
                target_matches=(
                    re.compile(entry["target_matches"]) if entry.get("target_matches") else None
                ),
                reason=entry.get("reason", ""),
            )
            for entry in data.get("role_gates", [])
        )
        return cls(role, rules)

    def check(self, request: ActionRequest) -> None:
        action = request.action.value if hasattr(request.action, "value") else str(request.action)
        path = urlsplit(request.url or request.location).path or (request.url or request.location)
        target = request.target_description or ""
        for rule in self.rules:
            if not rule.matches(action, path, target):
                continue
            if self.role != rule.required_role:
                raise RiskBlocked(
                    action,
                    target or path,
                    (
                        f"operator role {self.role!r} cannot perform this action: "
                        f"{rule.reason or rule.id}. Supervisor override required."
                    ),
                )
