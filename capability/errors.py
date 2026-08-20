"""Exception hierarchy.

Deliberately narrow. Most abnormal conditions in this system are *values* -- a
business outcome, a drift warning, a failure detail on a ReplayResult -- not
exceptions. Exceptions are reserved for conditions where continuing would produce
a meaningless or unsafe result.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .schema.artifact import Strategy, Target


class CapabilityError(Exception):
    """Base for everything this package raises."""


# -- artifact loading -------------------------------------------------------


class SchemaVersionError(CapabilityError):
    """An artifact declares a schema version this build does not understand.

    Best-effort parsing of an unknown version is how you get a capability that
    looks like it loaded and then silently skips the field that made it safe.
    """

    def __init__(self, found: object, supported: str) -> None:
        self.found = found
        self.supported = supported
        super().__init__(
            f"artifact declares schema_version {found!r}; this build supports only "
            f"{supported!r}. Refusing to parse."
        )


class ArtifactValidationError(CapabilityError):
    """The artifact did not satisfy the schema."""


class ParamValidationError(CapabilityError):
    """Supplied params did not satisfy the artifact's ParamSpecs.

    Raised before the browser is opened. There is no reason to spend a session
    discovering that a required argument was missing.
    """

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        joined = "\n  - ".join(problems)
        super().__init__(f"parameter validation failed:\n  - {joined}")


# -- resolution -------------------------------------------------------------


class TargetResolutionError(CapabilityError):
    """No rung of the candidate ladder produced a match."""

    def __init__(self, target: "Target", attempts: list[str]) -> None:
        self.target = target
        self.attempts = attempts
        joined = "\n  - ".join(attempts) if attempts else "(no candidates tried)"
        super().__init__(
            f"could not resolve {target.description!r}. Ladder attempts:\n  - {joined}"
        )


class AmbiguousTargetError(TargetResolutionError):
    """A rung matched more than one element.

    Never resolved by taking the first match. Two matching elements means the
    recorded intent no longer identifies one thing, and guessing which one to click
    in a banking flow is exactly the class of mistake this system must not make.
    """

    def __init__(self, target: "Target", strategy: "Strategy", count: int, attempts: list[str]) -> None:
        self.strategy = strategy
        self.count = count
        super().__init__(target, attempts + [f"{strategy.value}: {count} matches (ambiguous)"])


# -- safety -----------------------------------------------------------------


class AllowlistDenied(CapabilityError):
    """The allowlist refused. Fail closed: this is the default answer, not an anomaly."""

    def __init__(self, what: str, reason: str) -> None:
        self.what = what
        self.reason = reason
        super().__init__(f"allowlist denied {what}: {reason}")


class RiskBlocked(CapabilityError):
    """A risky action was attempted in a mode that does not permit it."""

    def __init__(self, action: str, description: str, reason: str) -> None:
        self.action = action
        self.description = description
        self.reason = reason
        super().__init__(f"risky action blocked ({action} on {description!r}): {reason}")


# -- control transfer -------------------------------------------------------


class ControlTransferError(CapabilityError):
    """An illegal control-state transition was requested."""


class NotHoldingControl(CapabilityError):
    """The driver was asked to act while a human held the session."""

    def __init__(self, state: str, holder: str) -> None:
        self.state = state
        self.holder = holder
        super().__init__(
            f"automation attempted to act while control state is {state} "
            f"(holder: {holder}). Refused."
        )


# -- replay -----------------------------------------------------------------


class CheckpointFailed(CapabilityError):
    def __init__(self, description: str, expected: str, observed: str) -> None:
        self.description = description
        self.expected = expected
        self.observed = observed
        super().__init__(f"checkpoint {description!r} failed: expected {expected}, observed {observed}")


class EscalationRequired(CapabilityError):
    """Signals the engine to hand off. Carries the reason for the intervention request."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"escalation required ({reason}): {detail}")


class DriverError(CapabilityError):
    """The surface driver could not carry out a mechanically valid request."""
