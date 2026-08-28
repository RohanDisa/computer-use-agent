"""The capability artifact: a typed, versioned, human-reviewable recording of a UI task.

Nothing in this module may import a browser library or contain a CSS selector, an
XPath, or any other mechanism-specific locator syntax. The artifact stores *intent*
-- what element, described the way a person would describe it -- and the driver
supplies the mechanism. That separation is what lets one artifact target a web app
today and a desktop app tomorrow, and lets one base artifact serve many tenants.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "1.0"

#: ``{{param_name}}`` references inside assertion values, anchors and URLs.
PARAM_REF_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")


class StrictModel(BaseModel):
    """Base for every artifact model.

    ``extra="forbid"`` matters more than it looks: artifacts are hand-editable and a
    silently ignored misspelled key would turn a typo into a wrong-but-valid
    capability.
    """

    model_config = ConfigDict(extra="forbid", use_enum_values=False)


# --------------------------------------------------------------------------
# Targets: the candidate ladder
# --------------------------------------------------------------------------


class Strategy(str, Enum):
    ROLE_NAME = "role_name"      # rung 1: accessibility role + accessible name
    LABEL = "label"              # rung 2: visible label association
    STRUCTURAL = "structural"    # rung 3: within region / relative to anchor / nth
    DOM_PATH = "dom_path"        # rung 4: web only, low confidence, flagged
    COORDINATES = "coordinates"  # rung 5: pixel driver only, never emitted for web


#: Lower is more portable and is tried first.
STRATEGY_RUNG: dict[Strategy, int] = {
    Strategy.ROLE_NAME: 1,
    Strategy.LABEL: 2,
    Strategy.STRUCTURAL: 3,
    Strategy.DOM_PATH: 4,
    Strategy.COORDINATES: 5,
}


def rung(strategy: Strategy) -> int:
    return STRATEGY_RUNG[Strategy(strategy)]


class AnchorSpec(StrictModel):
    """Locates an element relative to something a human would point at.

    The row-where form is the important one: "the Transfer button in the row whose
    Account column equals {{account_id}}" survives reordering, pagination and
    re-styling, where an nth-child selector does not.
    """

    kind: Literal["row_where", "near_text", "after_label", "within_section"]
    column: str | None = None      # row_where: the column header to match on
    equals: str | None = None      # row_where: value that column must equal
    text: str | None = None        # near_text / after_label / within_section


class TargetCandidate(StrictModel):
    strategy: Strategy
    role: str | None = None
    name: str | None = None
    name_match: Literal["exact", "contains", "regex"] = "exact"
    label: str | None = None
    within: str | None = None          # landmark, frame, or named region
    anchor: AnchorSpec | None = None
    nth: int | None = None
    raw: str | None = None             # dom path, automation id
    confidence: float = Field(ge=0.0, le=1.0)
    name_inferred: bool = Field(
        default=False,
        description=(
            "The name was read off nearby text at record time because the application "
            "declared none. It is what a person reads, not what the accessibility layer "
            "publishes, so it is more likely to move when the page is restyled. Advisory "
            "only -- matching behaviour is unchanged."
        ),
    )

    @model_validator(mode="after")
    def _requires_enough_to_locate(self) -> TargetCandidate:
        s = self.strategy
        if s is Strategy.ROLE_NAME and not (self.role and self.name):
            raise ValueError("role_name candidate requires both role and name")
        if s is Strategy.LABEL and not self.label:
            raise ValueError("label candidate requires label")
        if s is Strategy.STRUCTURAL and not (self.anchor or self.within or self.nth is not None):
            raise ValueError("structural candidate requires anchor, within, or nth")
        if s in (Strategy.DOM_PATH, Strategy.COORDINATES) and not self.raw:
            raise ValueError(f"{s.value} candidate requires raw")
        return self


class Fingerprint(StrictModel):
    """Record-time snapshot of the element. Drift detection ONLY, never used to locate.

    Kept deliberately separate from the candidates so there is no way for a
    reviewer -- or a future implementer -- to mistake it for a locator. If the
    element that resolves at replay time no longer matches this, the run still
    proceeds but the difference is reported.
    """

    role: str
    name: str | None = None
    tag: str | None = None
    attrs: dict[str, str] = Field(default_factory=dict)  # redacted before write
    text_hash: str | None = None


class Target(StrictModel):
    description: str
    candidates: list[TargetCandidate] = Field(min_length=1)
    fingerprint: Fingerprint

    @field_validator("candidates")
    @classmethod
    def _sorted_by_rung(cls, v: list[TargetCandidate]) -> list[TargetCandidate]:
        rungs = [rung(c.strategy) for c in v]
        if rungs != sorted(rungs):
            raise ValueError(
                f"candidates must be ordered by rung, got {[r for r in rungs]}"
            )
        return v

    def param_refs(self) -> set[str]:
        refs: set[str] = set()
        for c in self.candidates:
            for text in (c.name, c.label, c.within, c.raw):
                if text:
                    refs |= set(PARAM_REF_RE.findall(text))
            if c.anchor:
                for text in (c.anchor.equals, c.anchor.text):
                    if text:
                        refs |= set(PARAM_REF_RE.findall(text))
        return refs


# --------------------------------------------------------------------------
# Params, values, outputs, assertions
# --------------------------------------------------------------------------


ParamType = Literal["string", "integer", "number", "boolean", "date"]


class ParamSpec(StrictModel):
    name: str
    type: ParamType
    required: bool = True
    description: str
    sensitive: bool = False
    pattern: str | None = None
    default: Any | None = None

    @field_validator("name")
    @classmethod
    def _identifier(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError(f"param name {v!r} is not a valid identifier")
        return v

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regex: {exc}") from exc
        return v


class ValueRef(StrictModel):
    """What gets typed or selected: a literal, a caller param, or a mid-run read.

    Discovery is expected to emit ``param`` for anything that came from the goal.
    ``literal`` is for values that are genuinely fixed properties of the flow, such
    as a menu label. ``context`` is a value produced by an earlier ``read`` step in
    the same run (the per-transaction token pattern): the artifact stores how to
    read it, never the value. See CORE-CHANGE NOTE 1.
    """

    kind: Literal["literal", "param", "context"]
    literal: str | None = None
    param: str | None = None
    context: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> ValueRef:
        if self.kind == "literal":
            if self.literal is None or self.param is not None or self.context is not None:
                raise ValueError("literal ValueRef requires literal and forbids param and context")
        elif self.kind == "param":
            if self.param is None or self.literal is not None or self.context is not None:
                raise ValueError("param ValueRef requires param and forbids literal and context")
        else:
            if self.context is None or self.literal is not None or self.param is not None:
                raise ValueError("context ValueRef requires context and forbids literal and param")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.context):
                raise ValueError(f"context key {self.context!r} is not a valid identifier")
        return self

    @classmethod
    def of_literal(cls, value: str) -> ValueRef:
        return cls(kind="literal", literal=value)

    @classmethod
    def of_param(cls, name: str) -> ValueRef:
        return cls(kind="param", param=name)

    @classmethod
    def of_context(cls, name: str) -> ValueRef:
        return cls(kind="context", context=name)


class Assertion(StrictModel):
    """A post-condition, stated in terms of what a person would check.

    ``value`` may contain ``{{param}}`` references and is interpreted per kind:

    ==================  ===================================================
    kind                value
    ==================  ===================================================
    ``url_matches``     regex searched against the current location
    ``text_present``    substring searched case-insensitively in visible text
    ``text_absent``     as above, must not be found
    ``element_visible`` ``role=name`` if it contains ``=``, else an
                        accessible name matched across any role
    ==================  ===================================================

    Note that no form of this references a selector: a driver on another surface
    answers the same four questions its own way.
    """

    kind: Literal["url_matches", "element_visible", "text_present", "text_absent"]
    value: str

    def param_refs(self) -> set[str]:
        return set(PARAM_REF_RE.findall(self.value))


class Checkpoint(StrictModel):
    description: str
    assertions: list[Assertion] = Field(min_length=1)

    def param_refs(self) -> set[str]:
        refs: set[str] = set()
        for a in self.assertions:
            refs |= a.param_refs()
        return refs


OutputType = Literal["string", "integer", "number", "boolean", "date", "currency"]


class OutputSpec(StrictModel):
    name: str
    type: OutputType
    description: str
    extract: Target
    transform: Literal["text", "number", "currency"] = "text"
    required: bool = True
    sensitive: bool = False


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------


class ActionType(str, Enum):
    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    READ = "read"
    WAIT_FOR = "wait_for"


class RiskLevel(str, Enum):
    SAFE = "safe"    # reversible: navigate, read, type into a field
    RISKY = "risky"  # irreversible: submits that move money, delete, final confirm


class RecoverableRule(StrictModel):
    """A known interstitial or transient condition at this step, and what to do.

    Declared per step rather than globally because "a modal is open" means
    different things at different points in a flow.
    """

    id: str
    detect: list[Assertion] = Field(min_length=1)
    remedy: Literal["dismiss", "retry", "reload", "wait"]
    dismiss_target: Target | None = None
    max_attempts: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def _dismiss_needs_target(self) -> RecoverableRule:
        if self.remedy == "dismiss" and self.dismiss_target is None:
            raise ValueError("remedy 'dismiss' requires dismiss_target")
        return self


class Step(StrictModel):
    id: str
    index: int = Field(ge=0)
    action: ActionType
    target: Target | None = None
    value: ValueRef | None = None
    risk: RiskLevel = RiskLevel.SAFE
    checkpoint: Checkpoint | None = None
    recoverables: list[RecoverableRule] = Field(default_factory=list)
    timeout_ms: int = Field(default=10_000, ge=100, le=120_000)
    description: str | None = None

    @model_validator(mode="after")
    def _shape_matches_action(self) -> Step:
        a = self.action
        if a is ActionType.NAVIGATE:
            if self.target is not None:
                raise ValueError("navigate step must not carry a target")
            if self.value is None:
                raise ValueError("navigate step requires a value holding the URL")
        else:
            if self.target is None:
                raise ValueError(f"{a.value} step requires a target")
        if a in (ActionType.TYPE, ActionType.SELECT) and self.value is None:
            raise ValueError(f"{a.value} step requires a value")
        if a in (ActionType.CLICK, ActionType.READ, ActionType.WAIT_FOR) and self.value is not None:
            raise ValueError(f"{a.value} step must not carry a value")
        return self

    def param_refs(self) -> set[str]:
        refs: set[str] = set()
        if self.value and self.value.kind == "param" and self.value.param:
            refs.add(self.value.param)
        if self.value and self.value.kind == "literal" and self.value.literal:
            refs |= set(PARAM_REF_RE.findall(self.value.literal))
        if self.target:
            refs |= self.target.param_refs()
        if self.checkpoint:
            refs |= self.checkpoint.param_refs()
        for rule in self.recoverables:
            for a in rule.detect:
                refs |= a.param_refs()
        return refs

    def context_refs(self) -> set[str]:
        """Run-context keys this step consumes. Filled by a prior ``read`` step's id."""
        if self.value and self.value.kind == "context" and self.value.context:
            return {self.value.context}
        return set()


# --------------------------------------------------------------------------
# Business outcomes
# --------------------------------------------------------------------------


class BusinessOutcome(StrictModel):
    """A legitimate, expected, non-error end state that the caller needs to know about.

    "No such account" is a result, not a crash. Declaring these on the artifact is
    what lets replay distinguish "the application answered, and the answer was no"
    from "the automation broke". Replay checks these before it classifies anything
    as a failure.
    """

    code: str
    description: str
    detect: list[Assertion] = Field(min_length=1)
    terminal: bool = True

    @field_validator("code")
    @classmethod
    def _screaming_snake(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", v):
            raise ValueError(f"outcome code {v!r} must be SCREAMING_SNAKE_CASE")
        return v

    def param_refs(self) -> set[str]:
        refs: set[str] = set()
        for a in self.detect:
            refs |= a.param_refs()
        return refs


# --------------------------------------------------------------------------
# Surface, provenance, artifact
# --------------------------------------------------------------------------


class SurfaceKind(str, Enum):
    WEB = "web"
    DESKTOP = "desktop"


class AppFingerprint(StrictModel):
    """Coarse identity of the application as it looked at record time.

    Compared at replay start to detect that the target was upgraded or rebranded
    underneath a capability. Deliberately coarse -- it should survive content
    changes and catch structural ones.
    """

    app_name: str | None = None
    title: str | None = None
    version_hint: str | None = None
    landmark_names: list[str] = Field(default_factory=list)

    def digest(self) -> str:
        payload = "|".join(
            [
                self.app_name or "",
                self.title or "",
                self.version_hint or "",
                ",".join(sorted(self.landmark_names)),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def similarity(self, other: AppFingerprint) -> float:
        """Jaccard overlap of landmark names, plus title agreement. 1.0 is identical."""
        a, b = set(self.landmark_names), set(other.landmark_names)
        if not a and not b:
            landmark = 1.0
        else:
            landmark = len(a & b) / max(1, len(a | b))
        title = 1.0 if (self.title or "") == (other.title or "") else 0.0
        return round(0.8 * landmark + 0.2 * title, 4)


class SurfaceSpec(StrictModel):
    kind: SurfaceKind
    entry_url: str | None = None  # web only; may contain {{param}}
    app_fingerprint: AppFingerprint = Field(default_factory=AppFingerprint)

    @model_validator(mode="after")
    def _web_needs_entry(self) -> SurfaceSpec:
        if self.kind is SurfaceKind.WEB and not self.entry_url:
            raise ValueError("web surface requires entry_url")
        return self


class Provenance(StrictModel):
    recorded_at: datetime
    run_id: str
    goal: str
    model: str | None = None
    app_fingerprint: AppFingerprint | None = None
    discovery_steps: int | None = None
    notes: str | None = None

    @field_validator("recorded_at")
    @classmethod
    def _tz_aware(cls, v: datetime) -> datetime:
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


class Artifact(StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    capability_id: str
    version: int = Field(ge=1)
    name: str
    description: str

    surface: SurfaceSpec
    base_capability_id: str | None = None
    overrides: dict[str, Any] | None = None

    params: list[ParamSpec] = Field(default_factory=list)
    outputs: list[OutputSpec] = Field(default_factory=list)
    steps: list[Step] = Field(min_length=1)
    final_checkpoint: Checkpoint
    known_outcomes: list[BusinessOutcome] = Field(default_factory=list)

    provenance: Provenance
    approval: Literal["draft", "approved"] = "draft"

    @field_validator("capability_id", "base_capability_id")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        if v is not None and not _SLUG_RE.match(v):
            raise ValueError(
                f"capability id {v!r} must be a lowercase dotted slug, e.g. "
                "'parabank.open_new_account'"
            )
        return v

    @model_validator(mode="after")
    def _internally_consistent(self) -> Artifact:
        ids = [s.id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("step ids must be unique")
        expected = list(range(len(self.steps)))
        if [s.index for s in self.steps] != expected:
            raise ValueError(
                f"step indices must be contiguous from 0, got {[s.index for s in self.steps]}"
            )

        names = [p.name for p in self.params]
        if len(set(names)) != len(names):
            raise ValueError("param names must be unique")
        declared = set(names)

        referenced: set[str] = set()
        for s in self.steps:
            referenced |= s.param_refs()
        referenced |= self.final_checkpoint.param_refs()
        for o in self.outputs:
            referenced |= o.extract.param_refs()
        for oc in self.known_outcomes:
            referenced |= oc.param_refs()
        if self.surface.entry_url:
            referenced |= set(PARAM_REF_RE.findall(self.surface.entry_url))

        missing = referenced - declared
        if missing:
            raise ValueError(f"steps reference undeclared params: {sorted(missing)}")

        # A context key is the id of a read that has already run. Consuming a key
        # that no prior read produced would be a frozen token by another name.
        seen_reads: set[str] = set()
        for step in self.steps:
            if step.action is ActionType.READ:
                seen_reads.add(step.id)
            unknown = step.context_refs() - seen_reads
            if unknown:
                raise ValueError(
                    f"step {step.id!r} references context {sorted(unknown)} which is "
                    "not the id of a prior read step"
                )

        out_names = [o.name for o in self.outputs]
        if len(set(out_names)) != len(out_names):
            raise ValueError("output names must be unique")

        codes = [o.code for o in self.known_outcomes]
        if len(set(codes)) != len(codes):
            raise ValueError("business outcome codes must be unique")

        if self.overrides is not None and self.base_capability_id is None:
            raise ValueError("overrides require base_capability_id")
        return self

    # -- convenience -------------------------------------------------------

    def param(self, name: str) -> ParamSpec | None:
        return next((p for p in self.params if p.name == name), None)

    @property
    def sensitive_params(self) -> list[str]:
        return [p.name for p in self.params if p.sensitive]

    @property
    def filename(self) -> str:
        return f"{self.capability_id}.v{self.version}.json"

    def has_risky_steps(self) -> bool:
        return any(s.risk is RiskLevel.RISKY for s in self.steps)


def render_template(text: str, params: dict[str, Any]) -> str:
    """Substitute ``{{param}}`` references. Unknown refs are left intact on purpose.

    An unresolved reference reaching an assertion should surface as a visible
    mismatch in the failure detail rather than silently becoming an empty string.
    """

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        return str(params[key]) if key in params else m.group(0)

    return PARAM_REF_RE.sub(sub, text)
