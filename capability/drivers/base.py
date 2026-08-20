"""The SurfaceDriver seam. Everything above this line is surface-agnostic.

The whole system is built so that discovery, replay, safety and escalation talk to
this interface and nothing else. A driver takes intent expressed as a ``Target`` --
"the Open New Account button" -- and is solely responsible for turning it into a
mechanism: an accessibility query on the web, a UI Automation pattern on the
desktop, a template match on a pixel-only surface.

Two rules make the seam real rather than decorative:

1. **No driver-native object escapes.** ``ResolvedElement`` wraps the handle
   opaquely. If a caller could reach into it, callers would start depending on
   Playwright semantics and the desktop driver could never be dropped in.
2. **Every action passes through one choke point.** ``SurfaceDriver.guarded``
   is the only path to a mutation, and allowlist, risk policy and control-token
   checks all hang off it, so neither discovery nor replay can route around them.
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol, runtime_checkable

from ..schema.artifact import (
    ActionType,
    AppFingerprint,
    Assertion,
    Fingerprint,
    Strategy,
    Target,
    TargetCandidate,
)
from ..schema.results import DriftWarning, EvidenceRef


# --------------------------------------------------------------------------
# Perception types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class IndexedElement:
    """One interactable or readable thing on the surface, as a person would see it.

    Deliberately describes elements the way the accessibility layer does, because
    that is the only perception model shared by web and desktop. ``handle`` is the
    driver's private business and is excluded from equality and repr so that an
    observation can be compared and logged without dragging a live browser object
    along with it.
    """

    index: int
    role: str
    name: str = ""
    label: str | None = None
    #: Where ``name`` came from. ``declared`` means the surface stated it -- an
    #: aria-label, a <label for>, a UIA LabeledBy. ``inferred`` means the driver read
    #: it off nearby text because the surface declared nothing, which is common on
    #: legacy applications and is the honest thing to admit: a screen reader on that
    #: same control would announce it as unlabelled. Recorded so a reviewer can see
    #: which of an artifact's targets rest on a name nobody actually published.
    name_source: str = "declared"
    value: str | None = None
    region: str | None = None      # containing landmark or named section
    enabled: bool = True
    visible: bool = True
    focused: bool = False
    tag: str | None = None
    #: Data-table position, when the element lives in a grid with headers.
    #: Empty on form layouts (label in the cell to the left, no ``<th>``).
    column: str | None = None
    row_key: str | None = None     # first cell in the row, e.g. the account number
    row_index: int | None = None   # 0-based among data rows
    col_index: int | None = None
    attrs: dict[str, str] = field(default_factory=dict, compare=False)
    text: str | None = None
    handle: Any = field(default=None, compare=False, repr=False)

    @property
    def display_name(self) -> str:
        return self.name or self.label or (self.text or "")[:40] or f"<{self.role}>"

    def identity(self) -> str:
        """Stable string used for observation fingerprints and drift comparison."""
        return f"{self.role}|{self.name}|{self.label or ''}|{self.region or ''}|{self.enabled}"


@dataclass
class Observation:
    """A snapshot of the surface: what is on it, and where 'here' is."""

    location: str
    title: str
    elements: list[IndexedElement] = field(default_factory=list)
    text: str = ""
    app_fingerprint: AppFingerprint = field(default_factory=AppFingerprint)
    screenshot: EvidenceRef | None = None
    captured_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def by_index(self, index: int) -> IndexedElement:
        for e in self.elements:
            if e.index == index:
                return e
        raise KeyError(f"no element with index {index} in this observation")

    def state_hash(self) -> str:
        """Digest of location plus element identities.

        Combined with the model's decision, this is what the no-progress detector
        counts: the same action on the same screen, not an unchanged screen by
        itself (reads do not change the page).
        """
        payload = self.location + "\n" + "\n".join(e.identity() for e in self.elements)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def summary(self) -> str:
        return f"{self.title or '(untitled)'} @ {self.location} ({len(self.elements)} elements)"


@dataclass
class ResolvedElement:
    """A located element, with the rung that found it.

    The handle is intentionally awkward to reach. Callers get the description and
    the rung; only the driver that produced it touches ``_handle``.
    """

    target_description: str
    matched_rung: Strategy
    _handle: Any = field(repr=False)
    observed: str = ""
    resolution_ms: int = 0
    candidate_index: int = 0
    drift: list[DriftWarning] = field(default_factory=list)
    attempts: list[str] = field(default_factory=list)

    def describe(self) -> str:
        return f"{self.target_description} (matched via {self.matched_rung.value})"


@dataclass(frozen=True)
class AssertionResult:
    passed: bool
    observed: str
    expected: str


# --------------------------------------------------------------------------
# The action choke point
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionRequest:
    """Everything a gate needs to decide whether an action may proceed."""

    action: ActionType
    location: str
    target_description: str = ""
    url: str | None = None          # navigate only
    value_preview: str | None = None
    step_id: str | None = None
    step_index: int | None = None


@runtime_checkable
class ActionGate(Protocol):
    """A veto on an action. Raises to deny; returning means permitted.

    Allowlist, risk policy and the control token are all gates. Registering them on
    the driver rather than calling them from the engine is what makes them
    unbypassable: discovery and replay both go through ``guarded``.
    """

    name: str

    def check(self, request: ActionRequest) -> None: ...


class NullGate:
    """Permits everything. Used only where a driver is constructed for perception."""

    name = "null"

    def check(self, request: ActionRequest) -> None:  # noqa: D401
        return None


# --------------------------------------------------------------------------
# The driver
# --------------------------------------------------------------------------


class SurfaceDriver(ABC):
    """Abstract control over one live surface."""

    surface_kind: str = "abstract"

    def __init__(self, gates: Iterable[ActionGate] | None = None) -> None:
        self._gates: list[ActionGate] = list(gates or [])

    # -- gates ------------------------------------------------------------

    def add_gate(self, gate: ActionGate) -> None:
        self._gates.append(gate)

    @property
    def gates(self) -> list[ActionGate]:
        return list(self._gates)

    def guarded(self, request: ActionRequest) -> None:
        """The single choke point. Every mutation and navigation calls this first."""
        for gate in self._gates:
            gate.check(request)

    # -- the interface ----------------------------------------------------

    @abstractmethod
    def perceive(self, *, screenshot: bool = False, label: str = "") -> Observation:
        """Current state as indexed elements plus an optional screenshot."""

    @abstractmethod
    def find_candidates(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        """All elements matching one rung. The ladder in `replay/resolver.py` drives this.

        Returning every match rather than the first is what allows ambiguity to be
        detected instead of silently resolved.
        """

    @abstractmethod
    def inspect_handle(self, handle: Any) -> Fingerprint:
        """Describe a matched handle for drift comparison against the recorded fingerprint."""

    @abstractmethod
    def resolve(
        self,
        target: Target,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        step_id: str | None = None,
        step_index: int | None = None,
    ) -> ResolvedElement:
        """Walk the candidate ladder. Exactly one match, or raise TargetResolutionError.

        The step identifiers are passed through so that drift warnings raised during
        resolution can name the step they belong to without the resolver having to
        know what a step is.
        """

    def last_resolution(self) -> Any | None:
        """Diagnostics from the most recent ``resolve``: rungs tried, drift found.

        Not abstract: a driver that keeps no such record is still a valid driver, it
        just reports less.
        """
        return None

    @abstractmethod
    def act(
        self,
        element: ResolvedElement,
        action: ActionType,
        value: str | None = None,
        *,
        timeout_ms: int | None = None,
        step_id: str | None = None,
        step_index: int | None = None,
    ) -> None:
        """Perform the action. The driver computes physical location at act time."""

    @abstractmethod
    def read(self, element: ResolvedElement) -> str: ...

    @abstractmethod
    def navigate(self, url: str, *, step_id: str | None = None, step_index: int | None = None) -> None: ...

    @abstractmethod
    def current_location(self) -> str: ...

    @abstractmethod
    def snapshot(self, label: str) -> EvidenceRef: ...

    @abstractmethod
    def check_assertion(
        self,
        assertion: Assertion,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> AssertionResult:
        """Evaluate one assertion against the live surface.

        On the driver because 'is this text present' means reading a DOM on the web
        and walking a UIA tree on the desktop, but the engine that asks the question
        should not know which.
        """

    @abstractmethod
    def app_fingerprint(self) -> AppFingerprint: ...

    @abstractmethod
    def session_ref(self) -> str:
        """Identifies the LIVE session, so an operator resumes this one, not a new one."""

    @abstractmethod
    def close(self) -> None: ...

    # -- optional capabilities --------------------------------------------

    def wait_for(self, target: Target, params: dict[str, Any] | None = None, timeout_ms: int = 10_000) -> ResolvedElement:
        """Default: resolution already blocks up to the driver's timeout."""
        return self.resolve(target, params)

    def __enter__(self):  # pragma: no cover - trivial
        return self

    def __exit__(self, *exc) -> None:  # pragma: no cover - trivial
        self.close()
