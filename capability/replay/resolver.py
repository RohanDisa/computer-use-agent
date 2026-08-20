"""The candidate ladder: recorded intent to exactly one live element.

The policy lives here, once, rather than in each driver. A driver supplies a single
primitive -- given one candidate, return every element that matches it -- and this
module decides what to do with the answer:

* Rungs are tried most-portable first, which is the order the schema already
  guarantees.
* Exactly one match is required. Zero means this rung no longer describes anything.
  Two or more means the recorded intent no longer identifies one thing, which in a
  banking flow is precisely when guessing is unacceptable, so an ambiguous rung is
  disqualified rather than resolved by taking the first hit.
* Succeeding on a lower rung is a success *and* a drift warning. The run continues;
  the report says the artifact is now leaning on a less portable strategy than the
  one it was recorded with, which is the early signal that it needs re-recording.
* Exhausting the ladder raises. It never falls back to coordinates and never
  approximates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..errors import AmbiguousTargetError, TargetResolutionError
from ..schema.artifact import Fingerprint, Strategy, Target, TargetCandidate
from ..schema.results import DriftWarning


class LadderFinder(Protocol):
    """The slice of a driver that the ladder needs."""

    def find_candidates(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]: ...

    def inspect_handle(self, handle: Any) -> Fingerprint: ...


@dataclass
class Resolution:
    handle: Any
    matched_rung: Strategy
    candidate_index: int
    attempts: list[str] = field(default_factory=list)
    drift: list[DriftWarning] = field(default_factory=list)
    observed: str = ""
    resolution_ms: int = 0


def _describe_attempt(candidate: TargetCandidate, count: int, note: str = "") -> str:
    bits = [candidate.strategy.value]
    if candidate.role or candidate.name:
        bits.append(f"role={candidate.role!r} name={candidate.name!r} ({candidate.name_match})")
    if candidate.label:
        bits.append(f"label={candidate.label!r}")
    if candidate.within:
        bits.append(f"within={candidate.within!r}")
    if candidate.anchor:
        bits.append(f"anchor={candidate.anchor.model_dump(exclude_none=True)}")
    if candidate.nth is not None:
        bits.append(f"nth={candidate.nth}")
    if candidate.raw:
        bits.append(f"raw={candidate.raw!r}")
    tail = f"{count} match(es)" + (f" -- {note}" if note else "")
    return f"{' '.join(bits)}: {tail}"


def compare_fingerprint(recorded: Fingerprint, observed: Fingerprint) -> str | None:
    """Difference between record-time and replay-time element identity, if any.

    Only role and name are compared, and deliberately so:

    * ``tag`` is excluded because it is both web-specific and a distinction without
      a difference. Swapping ``<input type="submit">`` for ``<button>`` changes the
      tag and changes nothing a user or a capability cares about; ``role`` already
      says both are a button. A desktop driver has no tag at all.
    * ``attrs`` is excluded because it is redacted on the way to disk, so the
      recorded copy is not comparable to a live one.
    * ``text_hash`` is excluded because page text changes constantly.

    What is left is the pair that actually identifies the element to a person, which
    is the level drift should be reported at.
    """
    diffs = []
    if recorded.role != observed.role:
        diffs.append(f"role {recorded.role!r} -> {observed.role!r}")
    if (recorded.name or "") != (observed.name or ""):
        diffs.append(f"name {recorded.name!r} -> {observed.name!r}")
    return "; ".join(diffs) or None


def resolve_via_ladder(
    finder: LadderFinder,
    target: Target,
    params: dict[str, Any] | None = None,
    *,
    step_id: str | None = None,
    step_index: int | None = None,
) -> Resolution:
    params = params or {}
    started = time.monotonic()
    attempts: list[str] = []
    ambiguity: tuple[Strategy, int] | None = None

    for position, candidate in enumerate(target.candidates):
        try:
            matches = finder.find_candidates(candidate, params)
        except NotImplementedError as exc:
            attempts.append(_describe_attempt(candidate, 0, f"unsupported on this surface ({exc})"))
            continue
        except Exception as exc:  # a malformed rung must not abort the ladder
            attempts.append(_describe_attempt(candidate, 0, f"error: {type(exc).__name__}: {exc}"))
            continue

        count = len(matches)
        if count == 1:
            attempts.append(_describe_attempt(candidate, 1))
            handle = matches[0]
            elapsed = int((time.monotonic() - started) * 1000)

            drift: list[DriftWarning] = []
            if position > 0:
                first = target.candidates[0].strategy.value
                drift.append(
                    DriftWarning(
                        kind="rung_fallthrough",
                        step_id=step_id,
                        step_index=step_index,
                        detail=(
                            f"{target.description!r} resolved on rung "
                            f"{candidate.strategy.value!r} after {position} higher rung(s) "
                            f"failed. Recorded preference was {first!r}."
                        ),
                        expected=first,
                        observed=candidate.strategy.value,
                        matched_rung=candidate.strategy,
                    )
                )

            observed_fp: Fingerprint | None = None
            try:
                observed_fp = finder.inspect_handle(handle)
            except Exception:  # inspection is diagnostics, never load-bearing
                observed_fp = None
            if observed_fp is not None:
                diff = compare_fingerprint(target.fingerprint, observed_fp)
                if diff:
                    drift.append(
                        DriftWarning(
                            kind="fingerprint_mismatch",
                            step_id=step_id,
                            step_index=step_index,
                            detail=f"{target.description!r} changed since recording: {diff}",
                            expected=f"{target.fingerprint.role}/{target.fingerprint.name}",
                            observed=f"{observed_fp.role}/{observed_fp.name}",
                            matched_rung=candidate.strategy,
                        )
                    )

            return Resolution(
                handle=handle,
                matched_rung=candidate.strategy,
                candidate_index=position,
                attempts=attempts,
                drift=drift,
                observed=f"{observed_fp.role}/{observed_fp.name}" if observed_fp else "",
                resolution_ms=elapsed,
            )

        if count == 0:
            attempts.append(_describe_attempt(candidate, 0))
        else:
            attempts.append(_describe_attempt(candidate, count, "ambiguous, rung disqualified"))
            if ambiguity is None:
                ambiguity = (candidate.strategy, count)

    if ambiguity is not None:
        strategy, count = ambiguity
        raise AmbiguousTargetError(target, strategy, count, attempts)
    raise TargetResolutionError(target, attempts)
