"""Which actions are irreversible, and what to do about it.

The distinction the policy encodes is not "important" versus "unimportant". It is
whether the automation can undo what it just did. Navigating to the wrong page costs
a page load. Clicking Transfer moves money, and no amount of retrying takes it back.

Two properties matter more than the rule list itself:

* **Unmatched submit-shaped actions default to RISKY.** The failure mode of a risk
  policy is not a rule that is too strict; it is a page nobody wrote a rule for. A
  policy that defaults to safe is a policy that is wrong exactly when it matters.
* **Risk is evaluated twice.** Discovery classifies each step and writes the answer
  into the artifact; replay re-derives it from the live page and blocks on the
  result. The recorded value could be stale, or edited by someone who wanted a step
  to stop asking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from ..drivers.base import ActionRequest
from ..errors import RiskBlocked
from ..schema.artifact import ActionType, RiskLevel

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "risk_policy.yaml"


@dataclass(frozen=True)
class RiskRule:
    id: str
    risk: RiskLevel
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


@dataclass(frozen=True)
class RiskDecision:
    level: RiskLevel
    rule_id: str
    reason: str

    @property
    def risky(self) -> bool:
        return self.level is RiskLevel.RISKY

    def __str__(self) -> str:
        return f"{self.level.value} ({self.rule_id}): {self.reason}"


@dataclass(frozen=True)
class RiskPolicy:
    rules: tuple[RiskRule, ...]
    default: RiskLevel
    default_submit: RiskLevel
    submit_indicators: tuple[str, ...]

    @classmethod
    def load(cls, path: str | Path = DEFAULT_CONFIG) -> "RiskPolicy":
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        rules = tuple(
            RiskRule(
                id=str(entry["id"]),
                risk=RiskLevel(entry.get("risk", "safe")),
                action=entry.get("action"),
                path=re.compile(entry["path"]) if entry.get("path") else None,
                target_matches=re.compile(entry["target_matches"]) if entry.get("target_matches") else None,
                reason=entry.get("reason", ""),
            )
            for entry in data.get("rules", [])
        )
        return cls(
            rules=rules,
            default=RiskLevel(data.get("default", "safe")),
            default_submit=RiskLevel(data.get("default_submit", "risky")),
            submit_indicators=tuple(str(s).lower() for s in data.get("submit_indicators", [])),
        )

    def looks_like_a_submit(self, action: str, target: str) -> bool:
        if action not in ("click", "select"):
            return False
        haystack = target.lower()
        return any(word in haystack for word in self.submit_indicators)

    def classify(
        self, action: ActionType | str, url: str = "", target: str = ""
    ) -> RiskDecision:
        verb = action.value if isinstance(action, ActionType) else str(action)
        path = urlsplit(url).path or url

        for rule in self.rules:
            if rule.matches(verb, path, target):
                return RiskDecision(rule.risk, rule.id, rule.reason or f"matched rule {rule.id}")

        if self.looks_like_a_submit(verb, target):
            return RiskDecision(
                self.default_submit,
                "default_submit",
                f"no rule covers {verb} on {path!r}, and {target!r} reads like a submit. "
                "Unrecognised submits are assumed irreversible.",
            )
        return RiskDecision(self.default, "default", f"no rule covers {verb} on {path!r}")


class RiskGate:
    """Blocks irreversible actions that nobody is watching.

    Installed on the driver rather than checked by the engine, so that discovery --
    which is exploring, and has no recorded risk level to consult -- is subject to
    exactly the same rule as replay.
    """

    name = "risk"

    def __init__(self, policy: RiskPolicy, *, mode: str = "attended", on_decision=None) -> None:
        self.policy = policy
        self.mode = mode
        self.on_decision = on_decision

    def check(self, request: ActionRequest) -> None:
        decision = self.policy.classify(
            request.action, request.url or request.location, request.target_description
        )
        if self.on_decision is not None:
            self.on_decision(request, decision)
        if decision.risky and self.mode == "unattended":
            raise RiskBlocked(
                request.action.value if hasattr(request.action, "value") else str(request.action),
                request.target_description or (request.url or request.location),
                decision.reason,
            )
