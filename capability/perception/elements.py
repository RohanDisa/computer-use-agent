"""Raw accessibility descriptors to a clean, indexed element list.

Everything here is surface-agnostic on purpose. A driver's only job is to produce
raw descriptor dicts from whatever tree it has -- the DOM's accessibility
projection on the web, the UIA tree on Windows -- and this module applies the
policy that both surfaces should share: what is worth showing, how to name it, how
to break ties, and what order to present it in.
"""

from __future__ import annotations

from typing import Any, Iterable

from ..drivers.base import IndexedElement

#: Roles worth offering to a decision maker or resolving against. Everything else
#: is structure, and structure is described by `region`, not listed as a target.
INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "button", "link", "textbox", "searchbox", "checkbox", "radio", "combobox",
        "listbox", "option", "menuitem", "tab", "switch", "slider", "spinbutton",
        "file", "submit",
    }
)

#: Roles that carry information rather than affordances. Kept because outputs are
#: read out of them and assertions are made about them.
READABLE_ROLES: frozenset[str] = frozenset(
    {"heading", "cell", "columnheader", "rowheader", "row", "listitem", "paragraph", "text", "alert", "status"}
)

MAX_NAME_LEN = 120
MAX_TEXT_LEN = 200


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean(value: Any, limit: int = MAX_NAME_LEN) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return text[:limit].strip()


def _keep(role: str, name: str, text: str, visible: bool) -> bool:
    if not visible:
        return False
    if role in INTERACTIVE_ROLES:
        return True
    if role in READABLE_ROLES:
        return bool(name or text)
    return False


def build_indexed_elements(
    raw: Iterable[dict[str, Any]],
    *,
    handles: dict[int, Any] | None = None,
    keep_hidden: bool = False,
) -> list[IndexedElement]:
    """Filter, normalise and index raw descriptors.

    ``raw`` entries carry a driver-assigned ``ref`` that survives back into
    ``handles``, so the caller can act on an element by index without the index
    itself ever being part of a stored artifact.
    """
    handles = handles or {}
    out: list[IndexedElement] = []

    for entry in raw:
        role = _clean(entry.get("role"), 40) or "generic"
        name = _clean(entry.get("name"))
        label = _clean(entry.get("label")) or None
        text = _clean(entry.get("text"), MAX_TEXT_LEN)
        visible = bool(entry.get("visible", True))

        if not (keep_hidden or _keep(role, name, text, visible)):
            continue

        # Note the absence of de-duplication. Collapsing two elements that look
        # identical would make the list tidier for the model, but it would also
        # manufacture uniqueness: a target that genuinely matches two things on the
        # page must be visible to the resolver as ambiguous, not silently resolved.
        ref = entry.get("ref")
        out.append(
            IndexedElement(
                index=len(out),
                role=role,
                name=name,
                name_source=(
                    "inferred" if entry.get("name_source") == "inferred" else "declared"
                ),
                label=label,
                value=_clean(entry.get("value")) or None,
                region=_clean(entry.get("region"), 60) or None,
                enabled=bool(entry.get("enabled", True)),
                visible=visible,
                focused=bool(entry.get("focused", False)),
                tag=_clean(entry.get("tag"), 20) or None,
                column=_clean(entry.get("column"), 80) or None,
                row_key=_clean(entry.get("row_key"), 80) or None,
                row_index=_int_or_none(entry.get("row_index")),
                col_index=_int_or_none(entry.get("col_index")),
                attrs={str(k): _clean(v, 80) for k, v in (entry.get("attrs") or {}).items()},
                text=text or None,
                handle=handles.get(ref) if ref is not None else None,
            )
        )
    return out


def diff_observations(before: list[IndexedElement], after: list[IndexedElement]) -> dict[str, list[str]]:
    """What appeared, disappeared, or changed between two element lists.

    Used to record what a human did during a handoff, and by discovery to tell
    "the click worked" from "the page never moved".
    """
    b = {e.identity(): e for e in before}
    a = {e.identity(): e for e in after}
    appeared = [a[k].display_name for k in a.keys() - b.keys()]
    disappeared = [b[k].display_name for k in b.keys() - a.keys()]
    changed = [
        f"{b[k].display_name}: {b[k].value!r} -> {a[k].value!r}"
        for k in a.keys() & b.keys()
        if b[k].value != a[k].value
    ]
    return {
        "appeared": sorted(appeared)[:40],
        "disappeared": sorted(disappeared)[:40],
        "changed": sorted(changed)[:40],
    }
