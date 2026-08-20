"""Desktop driver: deliberately unimplemented, deliberately present.

One surface was required and the web one is built. This file exists to demonstrate
that the ``SurfaceDriver`` abstraction is load-bearing rather than aspirational: the
mapping from every method of the interface onto Windows UI Automation is written out
below, and nothing in ``schema/``, ``replay/``, ``discovery/`` or ``safety/`` would
need to change to accommodate it. Cited in REPORT.md section 4.

Why UI Automation specifically: it is the accessibility layer Windows applications
already expose, which means the same "role plus accessible name" perception model
the web driver uses maps onto it directly. ``ControlType`` corresponds to role,
``Name`` to accessible name, ``AutomationId`` to a stable developer-assigned handle
with no web equivalent, and the control patterns (``InvokePattern``,
``ValuePattern``, ``SelectionItemPattern``) correspond to the action verbs. The
candidate ladder survives the move intact; only the rung implementations change.

Do not implement this. If desktop support is ever needed, implement it here against
``pywinauto``'s UIA backend and change nothing above the seam.
"""

from __future__ import annotations

from typing import Any

from ..schema.artifact import (
    ActionType,
    AppFingerprint,
    Assertion,
    Fingerprint,
    Strategy,
    Target,
    TargetCandidate,
)
from ..schema.results import EvidenceRef
from .base import AssertionResult, Observation, ResolvedElement, SurfaceDriver

_UNBUILT = (
    "The desktop driver is a documented seam, not an implementation. "
    "See the docstring for the UI Automation call it would make."
)


class DesktopUIADriver(SurfaceDriver):
    """Windows UI Automation driver. Every method raises; every method is specified."""

    surface_kind = "desktop"

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
        raise NotImplementedError(
            f"{_UNBUILT} Construction would attach to a running application via "
            "`pywinauto.Application(backend='uia').connect(process=pid)` and cache "
            "the top-level window element."
        )

    def perceive(self, *, screenshot: bool = False, label: str = "") -> Observation:
        """Walk the UIA tree from the focused top-level window.

        ``IUIAutomationTreeWalker.GetFirstChildElement`` / ``GetNextSiblingElement``
        under the control view, reading ``CurrentControlType`` (to role),
        ``CurrentName`` (to accessible name), ``CurrentAutomationId``,
        ``CurrentIsEnabled`` and ``CurrentIsOffscreen`` (to visible). The containing
        pane or group's ``Name`` becomes ``region``. The resulting descriptor dicts
        go through the same ``perception.elements.build_indexed_elements`` the web
        driver uses -- that function is surface-agnostic precisely so this is true.
        Screenshots via ``PrintWindow`` on the window handle.
        """
        raise NotImplementedError(_UNBUILT)

    def find_candidates(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        """Map one rung onto a UIA condition and return every match.

        ==================  ==========================================================
        rung                UI Automation
        ==================  ==========================================================
        ``ROLE_NAME``       ``CreateAndCondition(ControlTypePropertyId == mapped role,
                            NamePropertyId == name)`` then ``FindAll(TreeScope_Subtree)``
        ``LABEL``           ``LabeledByPropertyId`` on the candidate set, falling back
                            to the nearest preceding ``Text`` element in the tab order
        ``STRUCTURAL``      ``FindAll`` scoped to the container matched by ``within``;
                            ``row_where`` uses ``GridPattern.GetItem(row, column)`` after
                            locating the column by ``TableItemPattern`` header text
        ``DOM_PATH``        reinterpreted as ``AutomationIdPropertyId``, which is the
                            desktop analogue: developer-assigned, stable, not portable
        ``COORDINATES``     ``ElementFromPoint``. Supported here, unlike on the web,
                            because a pixel-only surface is a real desktop case
        ==================  ==========================================================

        Returning all matches rather than the first is what lets the shared ladder in
        ``replay/resolver.py`` detect ambiguity, unchanged.
        """
        raise NotImplementedError(_UNBUILT)

    def inspect_handle(self, handle: Any) -> Fingerprint:
        """Read ``CurrentControlType``, ``CurrentName``, ``CurrentClassName`` and
        ``CurrentAutomationId`` into a ``Fingerprint`` for drift comparison."""
        raise NotImplementedError(_UNBUILT)

    def resolve(
        self,
        target: Target,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        step_id: str | None = None,
        step_index: int | None = None,
    ) -> ResolvedElement:
        """Unchanged: ``resolve_via_ladder(self, target, params)``.

        The ladder policy -- rung order, exactly-one-match, drift on fall-through --
        is surface-agnostic and is reused verbatim.
        """
        raise NotImplementedError(_UNBUILT)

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
        """Invoke the control pattern for the verb, after the same ``guarded`` call.

        ``CLICK`` uses ``InvokePattern.Invoke()``, or ``TogglePattern.Toggle()`` for
        checkboxes and ``SelectionItemPattern.Select()`` for radios and list items.
        ``TYPE`` uses ``ValuePattern.SetValue(value)`` in preference to synthesised
        keystrokes, since SetValue is atomic and does not depend on focus. ``SELECT``
        expands via ``ExpandCollapsePattern`` then selects the matching item.
        ``WAIT_FOR`` polls ``FindFirst`` behind a bounded timeout.

        Physical location is computed here, at act time, from
        ``CurrentBoundingRectangle`` -- never recorded into the artifact.
        """
        raise NotImplementedError(_UNBUILT)

    def read(self, element: ResolvedElement) -> str:
        """``ValuePattern.CurrentValue``, falling back to ``TextPattern.DocumentRange
        .GetText()`` and then to ``CurrentName``."""
        raise NotImplementedError(_UNBUILT)

    def navigate(self, url: str, *, step_id: str | None = None, step_index: int | None = None) -> None:
        """Reinterpreted for desktop: ``url`` addresses a window or a menu path, e.g.
        ``window:Accounts`` or ``menu:File>Open``. Resolved by walking the top-level
        windows of the attached process, or by invoking the menu items in sequence."""
        raise NotImplementedError(_UNBUILT)

    def current_location(self) -> str:
        """The focused window's ``Name`` plus the active tab or view identifier -- the
        desktop analogue of a URL, and what ``url_matches`` assertions compare to."""
        raise NotImplementedError(_UNBUILT)

    def snapshot(self, label: str) -> EvidenceRef:
        """``PrintWindow`` into a bitmap, written through the same ``EvidenceCapture``."""
        raise NotImplementedError(_UNBUILT)

    def check_assertion(
        self,
        assertion: Assertion,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> AssertionResult:
        """The same four questions, answered against the UIA tree.

        ``url_matches`` matches the window/view identifier, ``text_present`` and
        ``text_absent`` search the concatenated ``Name`` and ``TextPattern`` content
        of the window subtree, ``element_visible`` is ``FindFirst`` plus
        ``CurrentIsOffscreen == False``. No assertion in the schema assumes a browser,
        which is why the artifact needs no desktop-specific variant.
        """
        raise NotImplementedError(_UNBUILT)

    def app_fingerprint(self) -> AppFingerprint:
        """``FileVersionInfo`` of the executable plus the main window title and the
        names of its top-level panes -- the desktop equivalent of the landmark set."""
        raise NotImplementedError(_UNBUILT)

    def session_ref(self) -> str:
        """``pid`` plus the top-level window handle. An operator taking control gets
        the window that is already open, not a fresh launch of the application."""
        raise NotImplementedError(_UNBUILT)

    def close(self) -> None:
        """Detach from the process. Deliberately does not terminate it: the session
        may have been handed to a human who is still using it."""
        raise NotImplementedError(_UNBUILT)


#: Roles that survive the crossing unchanged, and the ones that do not.
#: A rung recorded on the web resolves on the desktop when its role appears here.
WEB_TO_UIA_ROLE: dict[str, str] = {
    "button": "Button",
    "link": "Hyperlink",
    "textbox": "Edit",
    "searchbox": "Edit",
    "checkbox": "CheckBox",
    "radio": "RadioButton",
    "combobox": "ComboBox",
    "listbox": "List",
    "option": "ListItem",
    "listitem": "ListItem",
    "menuitem": "MenuItem",
    "tab": "TabItem",
    "heading": "Text",
    "paragraph": "Text",
    "text": "Text",
    "cell": "DataItem",
    "columnheader": "HeaderItem",
    "row": "DataItem",
    "table": "DataGrid",
    "img": "Image",
    "alert": "Text",
}

#: Strategies whose meaning changes across the seam, documented so a future
#: implementer does not silently reinterpret a recorded artifact.
STRATEGY_NOTES: dict[Strategy, str] = {
    Strategy.ROLE_NAME: "Direct: ControlType + Name. Portable across both surfaces.",
    Strategy.LABEL: "LabeledBy property; weaker on desktop, where many controls have none.",
    Strategy.STRUCTURAL: "GridPattern and tree position. Often *stronger* than on the web.",
    Strategy.DOM_PATH: "Reinterpreted as AutomationId. Not portable in either direction.",
    Strategy.COORDINATES: "Supported on desktop, never emitted by the web recorder.",
}
