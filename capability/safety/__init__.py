"""Guardrails, enforced where they cannot be routed around.

All three policies are declared in ``config/*.yaml`` rather than in code, so that
what the automation is permitted to do is reviewable by someone who does not read
Python -- which, in the environments this is aimed at, is the person whose approval
actually matters.
"""

from .allowlist import Allowlist, BlockLog, Decision, Origin
from .redaction import Redactor
from .risk import RiskDecision, RiskGate, RiskPolicy, RiskRule

__all__ = [
    "Allowlist",
    "BlockLog",
    "Decision",
    "Origin",
    "Redactor",
    "RiskDecision",
    "RiskGate",
    "RiskPolicy",
    "RiskRule",
]


def default_stack(*, mode: str = "attended", base_url: str | None = None, reason: str = ""):
    """The three policies loaded from ``config/``, ready to install on a driver."""
    allowlist = Allowlist.load()
    if base_url:
        allowlist = allowlist.widen(base_url, reason or "origin supplied on the command line")
    return allowlist, RiskPolicy.load(), Redactor.load()
