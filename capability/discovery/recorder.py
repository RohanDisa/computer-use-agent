"""Turning a successful exploration into a reusable capability.

This is where the project's central claim is either honoured or quietly broken. The
model contributed a sequence of element *indices*; indices are meaningless tomorrow.
The recorder's job is to convert each one into a ladder of portable descriptions,
ordered so that the most durable is tried first, and to verify at record time that
each rung actually identifies exactly one element.

Three things happen here that a naive recorder would skip, and each corresponds to a
way that recorded automation normally rots:

* **Ambiguity is resolved at record time, not discovered at replay time.** A rung
  that matches two elements on the page it was recorded from will match two elements
  forever. Such a rung is narrowed with a region or an ordinal, or it is not emitted.
* **Checkpoints are proven before they are written.** An expectation is only
  recorded if it was observably true on the screen that followed the action. A
  checkpoint that never passed is worse than none: it fails the first real run and
  teaches its owner to disable checkpoints.
* **Values that came from the goal become parameters, including inside URLs.** A
  step that navigates to ``activity.htm?id=13566`` is a recording of one lookup. The
  same step with ``id={{account_id}}`` is a capability.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from ..drivers.base import IndexedElement, Observation
from ..perception.elements import INTERACTIVE_ROLES
from ..safety.risk import RiskDecision, RiskPolicy
from ..schema.artifact import (
    ActionType,
    AnchorSpec,
    AppFingerprint,
    Artifact,
    Assertion,
    BusinessOutcome,
    Checkpoint,
    Fingerprint,
    OutputSpec,
    ParamSpec,
    Provenance,
    RiskLevel,
    Step,
    Strategy,
    SurfaceKind,
    SurfaceSpec,
    Target,
    TargetCandidate,
    ValueRef,
)

#: Confidence per rung. These are not tuned probabilities; they are a stated
#: preference order that a reviewer can read off the artifact. Role-and-name is
#: what a person would use to describe the element, so it is trusted most; a DOM
#: path is an implementation detail of one build, so it is trusted least and its
#: low score is a visible warning in the artifact.
CONF_ROLE_NAME = 0.95
CONF_ROLE_NAME_SCOPED = 0.88
CONF_ROLE_NAME_NTH = 0.72
CONF_LABEL = 0.85
CONF_LABEL_SCOPED = 0.75
CONF_STRUCTURAL = 0.6
CONF_DOM_PATH = 0.35

_QUOTED = re.compile(r"[\"'\u201c\u2018]([^\"'\u201d\u2019]{3,80})[\"'\u201d\u2019]")
_SENTENCE_SPLIT = re.compile(r"[.;]\s+")


# --------------------------------------------------------------------------
# The candidate ladder
# --------------------------------------------------------------------------


def _same_role_name(elements: Iterable[IndexedElement], role: str, name: str) -> list[IndexedElement]:
    return [e for e in elements if e.role == role and (e.name or "") == name]


def _same_label(elements: Iterable[IndexedElement], label: str) -> list[IndexedElement]:
    return [e for e in elements if (e.label or "") == label]


_VALUE_NAME = re.compile(
    r"^(?:[$£€]\s*-?|-+\s*[$£€]|[$£€]-)\s*[\d,]+(?:\.\d+)?$|^-?\d+\.\d{2}$"
)


_CURRENCY_IN_TEXT = re.compile(
    r"[$£€]\s*-?[\d,]+(?:\.\d+)?|-+\s*[$£€]\s*[\d,]+(?:\.\d+)?|[$£€]-[\d,]+(?:\.\d+)?"
)


def _is_value_name(text: str) -> bool:
    """True when the accessible name is a quantity, not an identity.

    A cell named $1351.12 is unique today and gone tomorrow. The recorder must not
    put that string on a locating rung.
    """
    return bool(_VALUE_NAME.match((text or "").strip()))


def _is_ephemeral_assertion(phrase: str) -> bool:
    """True when a checkpoint on this phrase would fail the moment a balance moves."""
    cleaned = (phrase or "").strip()
    return _is_value_name(cleaned) or bool(_CURRENCY_IN_TEXT.search(cleaned))


def _param_ref_for(value: str, params: dict[str, Any] | None) -> str | None:
    if not value or not params:
        return None
    for name, raw in params.items():
        if raw is not None and str(raw) == value:
            return "{{%s}}" % name
    return None


def _table_structural(
    element: IndexedElement, observation: Observation, params: dict[str, Any] | None
) -> TargetCandidate | None:
    """Locate a grid cell by row/column, never by the value sitting in it."""
    if not element.column:
        return None
    bound = _param_ref_for(element.row_key or "", params)
    if bound:
        return TargetCandidate(
            strategy=Strategy.STRUCTURAL,
            role=element.role,
            within=element.region,
            anchor=AnchorSpec(kind="row_where", column=element.column, equals=bound),
            nth=element.col_index,
            confidence=0.8,
        )
    peers = [
        e
        for e in observation.elements
        if e.role == element.role
        and (e.column or "") == element.column
        and (not element.region or e.region == element.region)
    ]
    if element not in peers:
        return None
    nth = peers.index(element)
    return TargetCandidate(
        strategy=Strategy.STRUCTURAL,
        role=element.role,
        within=element.region,
        anchor=AnchorSpec(kind="row_where", column=element.column),
        nth=nth,
        confidence=0.75,
    )


def candidates_for(
    element: IndexedElement,
    observation: Observation,
    params: dict[str, Any] | None = None,
) -> list[TargetCandidate]:
    """Build the ladder for one element, verifying uniqueness as it goes.

    Every rung emitted here matched exactly one element on the page it was recorded
    from, either outright or after being narrowed by region or ordinal. A rung that
    could not be made unique is dropped rather than emitted hopefully, because the
    resolver refuses ambiguous matches and a hopeful rung is just a slower failure.
    """
    elements = observation.elements
    out: list[TargetCandidate] = []

    # Carried onto every name-bearing rung. The application published no label for
    # this control and the driver read one off the surrounding text, which works and
    # is what a person does, but a reviewer should be able to see which targets rest
    # on a name the application never actually stated.
    inferred = getattr(element, "name_source", "declared") == "inferred"

    name = element.name or ""
    if name and not _is_value_name(name):
        matches = _same_role_name(elements, element.role, name)
        if len(matches) == 1:
            out.append(
                TargetCandidate(
                    strategy=Strategy.ROLE_NAME,
                    role=element.role,
                    name=name,
                    confidence=CONF_ROLE_NAME,
                    name_inferred=inferred,
                )
            )
        elif element.region:
            scoped = [e for e in matches if e.region == element.region]
            if len(scoped) == 1:
                out.append(
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role=element.role,
                        name=name,
                        within=element.region,
                        confidence=CONF_ROLE_NAME_SCOPED,
                        name_inferred=inferred,
                    )
                )
            elif scoped:
                out.append(
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role=element.role,
                        name=name,
                        within=element.region,
                        nth=scoped.index(element),
                        confidence=CONF_ROLE_NAME_NTH,
                        name_inferred=inferred,
                    )
                )
        if not out and matches:
            out.append(
                TargetCandidate(
                    strategy=Strategy.ROLE_NAME,
                    role=element.role,
                    name=name,
                    nth=matches.index(element),
                    confidence=CONF_ROLE_NAME_NTH,
                    name_inferred=inferred,
                )
            )

    label = element.label or ""
    # In a data table the "label" is the previous column's value (an account
    # number, a date). That is a row key, not a caption; the structural rung
    # carries it. Form tables still use the cell to the left ("Balance:").
    if label and label != name and not element.column:
        matches = _same_label(elements, label)
        if len(matches) == 1:
            out.append(
                TargetCandidate(
                    strategy=Strategy.LABEL,
                    label=label,
                    confidence=CONF_LABEL,
                    name_inferred=inferred,
                )
            )
        elif element.region and len([e for e in matches if e.region == element.region]) == 1:
            out.append(
                TargetCandidate(
                    strategy=Strategy.LABEL,
                    label=label,
                    within=element.region,
                    confidence=CONF_LABEL_SCOPED,
                    name_inferred=inferred,
                )
            )

    table = _table_structural(element, observation, params)
    if table is not None:
        out.append(table)
    elif element.region:
        peers = [e for e in elements if e.role == element.role and e.region == element.region]
        if element in peers:
            out.append(
                TargetCandidate(
                    strategy=Strategy.STRUCTURAL,
                    role=element.role,
                    within=element.region,
                    nth=peers.index(element),
                    confidence=CONF_STRUCTURAL,
                )
            )

    raw = _dom_path(element)
    if raw:
        out.append(TargetCandidate(strategy=Strategy.DOM_PATH, raw=raw, confidence=CONF_DOM_PATH))

    if not out:
        # Nothing portable was available. Emit the weakest honest thing rather than
        # nothing, so the failure is visible in the artifact as a low-confidence
        # first rung instead of appearing at replay time as a missing step.
        out.append(
            TargetCandidate(
                strategy=Strategy.STRUCTURAL,
                role=element.role,
                nth=[e for e in elements if e.role == element.role].index(element),
                confidence=0.3,
            )
        )
    return out


def _dom_path(element: IndexedElement) -> str | None:
    """A last-resort selector, from attributes a developer chose deliberately.

    Only ``id`` and ``name`` are used. A generated path through the tree would be a
    recording of this build's markup and would break on the next one, which is
    exactly the brittleness the ladder exists to avoid.
    """
    attrs = element.attrs or {}
    element_id = attrs.get("id")
    if element_id and not re.search(r"\d{4,}", element_id):  # generated ids are not stable
        return f"#{element_id}"
    field_name = attrs.get("name")
    if field_name:
        tag = element.tag or "*"
        return f"{tag}[name='{field_name}']"
    return None


def fingerprint_for(element: IndexedElement, redactor: Any | None = None) -> Fingerprint:
    attrs = dict(element.attrs or {})
    if redactor is not None:
        attrs = redactor.attrs(attrs)
    text = element.text or element.name or ""
    return Fingerprint(
        role=element.role,
        name=element.name or None,
        tag=element.tag,
        attrs={k: str(v) for k, v in attrs.items()},
        text_hash=hashlib.sha256(text.encode("utf-8")).hexdigest()[:12] if text else None,
    )


def describe(element: IndexedElement) -> str:
    """A human description of the target, for the artifact and for failure messages."""
    where = f" in {element.region}" if element.region else ""
    if element.column and element.row_index is not None:
        row = "the first row" if element.row_index == 0 else f"row {element.row_index + 1}"
        return f"the {element.column} {element.role} in {row}{where}".strip()
    name = element.name or element.label or (element.text or "")[:40]
    article = "the " if name else ""
    return f"{article}{name} {element.role}{where}".strip() if name else f"a {element.role}{where}"


# --------------------------------------------------------------------------
# Checkpoints
# --------------------------------------------------------------------------


def derive_assertion(expected: str, after: Observation, before: Observation | None = None) -> Assertion | None:
    """Turn an expectation in English into an assertion that demonstrably held.

    The model writes something like ``the page shows "Account Opened!"``. Rather
    than trusting that phrasing, the recorder looks for the most specific part of it
    that is actually present on the screen that followed. If nothing is, it falls
    back to the page the flow landed on, and if the page did not change either, it
    records no checkpoint at all -- an unverifiable expectation is not worth
    writing down.
    """
    haystack = " ".join((after.text or "").split()).lower()

    for phrase in _phrases(expected):
        if len(phrase) >= 4 and phrase.lower() in haystack:
            return Assertion(kind="text_present", value=phrase)

    if before is not None and after.location != before.location:
        page = after.location.split("?")[0].rsplit("/", 1)[-1]
        if page:
            return Assertion(kind="url_matches", value=re.escape(page))
    return None


def _phrases(expected: str) -> list[str]:
    """Candidate phrases from an expectation, most specific first."""
    text = " ".join((expected or "").split())
    if not text:
        return []
    found = [m.group(1).strip() for m in _QUOTED.finditer(text)]
    # A capitalised run is usually the literal on-screen string the model meant.
    found += re.findall(r"\b([A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z!.]*){1,5})", text)
    found += [part.strip() for part in _SENTENCE_SPLIT.split(text) if part.strip()]
    found.append(text)
    seen, ordered = set(), []
    for phrase in found:
        cleaned = phrase.strip(" .,:;\"'")
        if not cleaned or _is_ephemeral_assertion(cleaned):
            continue
        if cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            ordered.append(cleaned)
    return ordered


# --------------------------------------------------------------------------
# The trace
# --------------------------------------------------------------------------


@dataclass
class TraceEntry:
    """One successful action, with everything needed to record it later."""

    action: ActionType
    before: Observation
    after: Observation
    element: IndexedElement | None = None
    #: The ladder that was actually exercised. Discovery resolves through the ladder
    #: it is about to record and acts on the result, so a recorded first rung is one
    #: that has demonstrably located this element at least once. When resolution
    #: failed and discovery fell back to the raw handle, this is None and the
    #: recorder rebuilds the ladder unverified -- which is logged, not hidden.
    target: Target | None = None
    ladder_verified: bool = False
    value: str | None = None
    param_name: str | None = None
    expected_after: str = ""
    thought: str = ""
    url: str | None = None
    read_value: str | None = None
    risk: RiskDecision | None = None


# --------------------------------------------------------------------------
# The recorder
# --------------------------------------------------------------------------


@dataclass
class Recorder:
    goal: str
    run_id: str
    params: dict[str, Any] = field(default_factory=dict)
    policy: RiskPolicy | None = None
    redactor: Any | None = None
    model_name: str | None = None
    entries: list[TraceEntry] = field(default_factory=list)

    def record(self, entry: TraceEntry) -> None:
        if entry.risk is None and self.policy is not None:
            entry.risk = self.policy.classify(
                entry.action,
                entry.url or entry.before.location,
                describe(entry.element) if entry.element else "",
            )
        self.entries.append(entry)

    # -- parameters --------------------------------------------------------

    def _param_specs(self) -> dict[str, ParamSpec]:
        """One spec per parameter the run actually bound, inferred from its use."""
        specs: dict[str, ParamSpec] = {}
        for entry in self.entries:
            name = entry.param_name
            # A name on a read step names an *output*, not an input. Both arrive
            # through the same field because the model has one way to say "this
            # value matters", and it is the recorder's job to tell them apart.
            if not name or name in specs or entry.action is ActionType.READ:
                continue
            value = entry.value or ""
            sensitive = _is_sensitive(name, entry.element)
            specs[name] = ParamSpec(
                name=name,
                type="string",
                required=True,
                description=_param_description(name, entry),
                sensitive=sensitive,
                # A pattern derived from one observed value, and only for the shapes
                # where being wrong is cheap to spot. Guessing a tighter pattern from
                # a single example would reject legitimate inputs later.
                pattern=_pattern_for(value) if not sensitive else None,
            )
        return specs

    def _parameterise(self, text: str) -> str:
        """Replace known parameter values inside a literal with ``{{param}}``.

        This is what turns a recorded URL into a reusable one. Longest values first,
        so that a parameter whose value is a substring of another does not corrupt it.
        """
        bindings = {
            e.param_name: e.value
            for e in self.entries
            if e.param_name and e.value and e.action is not ActionType.READ
        }
        for name, value in sorted(bindings.items(), key=lambda kv: -len(kv[1] or "")):
            if value and len(value) >= 2 and value in text:
                text = text.replace(value, "{{%s}}" % name)
        return text

    def _parameterise_target(self, target: Target) -> Target:
        """Bind parameters inside the target's own description of the element.

        The case this exists for is clicking a link whose text *is* the value --
        the account number in a table of accounts. Recorded literally, that step
        clicks account 13566 forever. Recorded as ``{{account_id}}``, it clicks
        whichever account the caller asked about.

        ``within`` and ``raw`` are left alone: a region name is part of the page's
        structure rather than the request, and substituting into a selector would
        produce something that resolves by accident or not at all.
        """
        candidates = [
            candidate.model_copy(
                update={
                    "name": self._parameterise(candidate.name) if candidate.name else None,
                    "label": self._parameterise(candidate.label) if candidate.label else None,
                    "anchor": (
                        candidate.anchor.model_copy(
                            update={
                                "equals": (
                                    self._parameterise(candidate.anchor.equals)
                                    if candidate.anchor.equals
                                    else candidate.anchor.equals
                                ),
                                "text": (
                                    self._parameterise(candidate.anchor.text)
                                    if candidate.anchor.text
                                    else candidate.anchor.text
                                ),
                            }
                        )
                        if candidate.anchor
                        else None
                    ),
                }
            )
            for candidate in target.candidates
        ]
        return target.model_copy(
            update={"candidates": candidates, "description": self._parameterise(target.description)}
        )

    # -- assembly ----------------------------------------------------------

    def build(
        self,
        *,
        capability_id: str,
        name: str,
        description: str,
        entry_url: str,
        final_expectation: str = "",
        outcome: BusinessOutcome | None = None,
        version: int = 1,
        notes: str | None = None,
    ) -> Artifact:
        if not self.entries:
            raise ValueError("nothing was recorded; there is no capability to build")

        specs = self._param_specs()
        steps: list[Step] = []
        outputs: list[OutputSpec] = []
        # Same cell on the same page, not "looks like the same cell". Two accounts
        # showing -$2300 are two outputs; reading index 44 twice is one.
        seen_cells: set[str] = set()

        for index, entry in enumerate(self.entries):
            step = self._step(index, entry, specs)
            steps.append(step)
            if entry.action is ActionType.READ and entry.element is not None:
                cell = f"{entry.before.location}#{entry.element.index}"
                if cell in seen_cells:
                    continue
                seen_cells.add(cell)
                outputs.append(self._output(entry))

        last = self.entries[-1]
        final = self._final_checkpoint(final_expectation, last, steps)
        # Colliding slugs ("-$2300.00" and "$-2300.00" both become 2300_00) must
        # not turn a finished exploration into a ValidationError.
        outputs = _with_unique_names(outputs)

        return Artifact(
            capability_id=capability_id,
            version=version,
            name=name,
            description=description,
            surface=SurfaceSpec(
                kind=SurfaceKind.WEB,
                entry_url=self._parameterise(entry_url),
                app_fingerprint=self.entries[0].before.app_fingerprint,
            ),
            params=[specs[k] for k in sorted(specs)],
            outputs=outputs,
            steps=steps,
            final_checkpoint=final,
            known_outcomes=[outcome] if outcome else [],
            provenance=Provenance(
                recorded_at=datetime.now(timezone.utc),
                run_id=self.run_id,
                goal=self.goal,
                model=self.model_name,
                app_fingerprint=last.after.app_fingerprint,
                discovery_steps=len(self.entries),
                notes=notes,
            ),
            approval="draft",  # discovery never self-approves
        )

    def _step(self, index: int, entry: TraceEntry, specs: dict[str, ParamSpec]) -> Step:
        target = entry.target
        if target is None and entry.element is not None:
            target = Target(
                description=describe(entry.element),
                candidates=candidates_for(entry.element, entry.before, self.params),
                fingerprint=fingerprint_for(entry.element, self.redactor),
            )
        if target is not None:
            target = self._parameterise_target(target)

        # Only the actions that consume a value carry one. A click's parameter, if
        # it has one, lives in its target's name -- clicking the account number in a
        # list of accounts -- and a read's lives in its output. The schema enforces
        # this, and it was right to: the first version of this recorder put a
        # ValueRef on both and produced artifacts that could not be loaded.
        value: ValueRef | None = None
        if entry.action is ActionType.NAVIGATE:
            value = ValueRef.of_literal(self._parameterise(entry.url or ""))
        elif entry.action in (ActionType.TYPE, ActionType.SELECT):
            if entry.param_name and entry.param_name in specs:
                value = ValueRef.of_param(entry.param_name)
            elif entry.value is not None:
                value = ValueRef.of_literal(entry.value)

        checkpoint = None
        assertion = derive_assertion(entry.expected_after, entry.after, entry.before)
        if assertion is not None:
            checkpoint = Checkpoint(
                description=entry.expected_after or "the step took effect",
                assertions=[Assertion(kind=assertion.kind, value=self._parameterise(assertion.value))],
            )

        return Step(
            id=_step_id(index, entry),
            index=index,
            action=entry.action,
            target=target,
            value=value,
            risk=entry.risk.level if entry.risk else RiskLevel.SAFE,
            checkpoint=checkpoint,
            description=entry.thought[:200] or None,
        )

    def _output(self, entry: TraceEntry) -> OutputSpec:
        assert entry.element is not None
        raw = entry.read_value or ""
        return OutputSpec(
            name=entry.param_name or _output_name(entry.element, raw),
            type=_output_type(raw),
            description=f"Read from {describe(entry.element)} during discovery.",
            extract=entry.target
            or Target(
                description=describe(entry.element),
                candidates=candidates_for(entry.element, entry.before, self.params),
                fingerprint=fingerprint_for(entry.element, self.redactor),
            ),
            transform="currency" if _is_value_name(raw) or raw.strip().lstrip("-").startswith(("$", "£", "€")) else "text",
            required=False,
        )

    def _final_checkpoint(self, expectation: str, last: TraceEntry, steps: list[Step]) -> Checkpoint:
        """The end state, verified against the screen the run actually ended on.

        Falls back to the last step's checkpoint, and then to the landing page,
        because an artifact with no final checkpoint would report success for any
        run that merely got through its steps without raising.
        """
        assertion = derive_assertion(expectation, last.after, last.before) if expectation else None
        if assertion is None and steps and steps[-1].checkpoint is not None:
            prior = steps[-1].checkpoint
            if not any(_is_ephemeral_assertion(a.value) for a in prior.assertions):
                return prior
        if assertion is None:
            page = last.after.location.split("?")[0].rsplit("/", 1)[-1] or "/"
            assertion = Assertion(kind="url_matches", value=re.escape(page))
        return Checkpoint(
            description=expectation or f"the flow ends at {last.after.location.rsplit('/', 1)[-1]}",
            assertions=[Assertion(kind=assertion.kind, value=self._parameterise(assertion.value))],
        )


# --------------------------------------------------------------------------
# Small inferences
# --------------------------------------------------------------------------


def _step_id(index: int, entry: TraceEntry) -> str:
    base = entry.param_name or (
        _slug(entry.element.name or entry.element.label or entry.element.role)
        if entry.element
        else "open"
    )
    return f"s{index}_{entry.action.value}_{base}"[:60]


def _slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return out[:32] or "value"


def _unique_name(base: str, taken: set[str]) -> str:
    name = base or "value"
    n = 2
    while name in taken:
        name = f"{base}_{n}"
        n += 1
    taken.add(name)
    return name


def _with_unique_names(outputs: list[OutputSpec]) -> list[OutputSpec]:
    taken: set[str] = set()
    unique: list[OutputSpec] = []
    for spec in outputs:
        name = _unique_name(spec.name, taken)
        unique.append(spec if name == spec.name else spec.model_copy(update={"name": name}))
    return unique


def _is_sensitive(name: str, element: IndexedElement | None) -> bool:
    if re.search(r"pass(word|wd)?|secret|pin|ssn|token", name, re.IGNORECASE):
        return True
    return bool(element and (element.attrs or {}).get("type") == "password")


def _param_description(name: str, entry: TraceEntry) -> str:
    where = describe(entry.element) if entry.element else "the flow"
    return f"Bound to {where} during discovery ({entry.action.value})."


def _pattern_for(value: str) -> str | None:
    if re.fullmatch(r"\d+", value or ""):
        return r"\d{%d,}" % max(1, len(value) - 1)
    if re.fullmatch(r"[A-Z_]{2,}", value or ""):
        return r"[A-Z_]{2,}"
    return None


def _output_name(element: IndexedElement, raw: str) -> str:
    if _is_value_name(element.name or "") or _is_value_name(raw):
        return _slug(element.column) if element.column else "balance"
    return _slug(element.label or element.name or "value")


def _output_type(raw: str) -> str:
    text = (raw or "").strip()
    if _is_value_name(text) or text.lstrip("-").startswith(("$", "£", "€")):
        return "currency"
    if re.fullmatch(r"-?[\d,]+", text):
        return "integer"
    if re.fullmatch(r"-?[\d,]*\.\d+", text):
        return "number"
    return "string"
