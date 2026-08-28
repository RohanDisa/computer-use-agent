"""Assemble the meridian guardrail stack for one replay run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...safety import Allowlist, RiskPolicy
from .inject import build_injector
from .role import RoleGate, role_of

ADAPTER_DIR = Path(__file__).resolve().parent
ALLOWLIST_PATH = ADAPTER_DIR / "allowlist.yaml"
RISK_POLICY_PATH = ADAPTER_DIR / "risk_policy.yaml"


def meridian_replay_kwargs(
    params: dict[str, Any] | None = None,
    *,
    mode: str = "attended",
    query_inject: str | None = None,
    faults: tuple[str, ...] = (),
    inject_at: int | None = None,
    log=None,
) -> dict[str, Any]:
    """Keyword arguments for ``replay()`` that pin this target's policies on.

    The wrapper (MCP, chatbot) cannot bypass these: they are installed on the
    driver the same way the ParaBank policies are.
    """
    params = params or {}
    role = role_of(params)
    return {
        "allowlist": Allowlist.load(ALLOWLIST_PATH),
        "risk_policy": RiskPolicy.load(RISK_POLICY_PATH),
        "extra_gates": [RoleGate.load(role, RISK_POLICY_PATH)],
        "injector": build_injector(
            query_kind=query_inject or params.get("inject"),
            faults=faults,
            inject_at=inject_at,
            log=log,
        ),
        "mode": mode,
    }
