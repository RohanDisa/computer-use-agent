"""Indexed elements to compact text for the decision model.

Two constraints shape this. It has to be small, because it is sent on every turn of
the discovery loop. And it has to be unambiguous about *indices*, because the model
answers with an index and never with coordinates -- so the mapping from what the
model reads to what the driver acts on must be exact.
"""

from __future__ import annotations

from ..drivers.base import IndexedElement, Observation
from .elements import INTERACTIVE_ROLES

MAX_ELEMENTS = 90


def serialize_element(e: IndexedElement) -> str:
    bits = [f"[{e.index}]", e.role]
    name = e.name or e.label or ""
    if name:
        bits.append(f'"{name}"')
    if e.label and e.label != e.name:
        bits.append(f"label={e.label!r}")
    if e.value:
        bits.append(f"value={e.value!r}")
    if e.text and e.text != name and e.role not in INTERACTIVE_ROLES:
        bits.append(f"text={e.text!r}")
    if e.region:
        bits.append(f"in={e.region!r}")
    if not e.enabled:
        bits.append("DISABLED")
    return " ".join(bits)


def serialize_observation(
    obs: Observation,
    *,
    max_elements: int = MAX_ELEMENTS,
    include_readonly: bool = True,
) -> str:
    """Render an observation as the text block the model sees."""
    elements = obs.elements
    if not include_readonly:
        elements = [e for e in elements if e.role in INTERACTIVE_ROLES]

    lines = [
        f"LOCATION: {obs.location}",
        f"TITLE: {obs.title}",
        "",
        "ELEMENTS (act by index; there are no coordinates):",
    ]

    shown = elements[:max_elements]
    interactive = [e for e in shown if e.role in INTERACTIVE_ROLES]
    readonly = [e for e in shown if e.role not in INTERACTIVE_ROLES]

    for e in interactive:
        lines.append("  " + serialize_element(e))
    if readonly:
        lines.append("")
        lines.append("READ-ONLY CONTENT:")
        for e in readonly:
            lines.append("  " + serialize_element(e))

    if len(elements) > max_elements:
        lines.append(f"  ... {len(elements) - max_elements} further elements omitted")
    return "\n".join(lines)


def serialize_history(history: list[dict[str, object]], limit: int = 12) -> str:
    """Recent actions, so the model can tell progress from repetition."""
    if not history:
        return "(nothing done yet)"
    recent = history[-limit:]
    prefix = "" if len(history) <= limit else f"... {len(history) - limit} earlier steps omitted\n"
    lines = []
    for h in recent:
        action = h.get("action")
        desc = h.get("target_description") or h.get("url") or ""
        value = h.get("value")
        suffix = f" = {value!r}" if value else ""
        result = h.get("result")
        result_txt = f" -> {result}" if result else ""
        lines.append(f"  {h.get('index')}. {action} {desc}{suffix}{result_txt}")
    return prefix + "\n".join(lines)
