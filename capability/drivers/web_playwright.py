"""The web SurfaceDriver, implemented on Playwright's sync API.

This is the only file in the system that knows what a browser is. Everything
Playwright-shaped stops here: locators are wrapped in ``ResolvedElement``, the
accessibility work is done in one injected script, and callers get schema types
back.

One decision is worth calling out, because it is not the obvious one. Playwright
ships ``get_by_role`` and ``get_by_label``, which map neatly onto the top two rungs
of the ladder, and an earlier cut of this driver used them. It was wrong. Playwright
computes accessible names by the strict ARIA algorithm, while the recorder computes
them from the same page using its own reading -- including the heuristic that in a
table-based form the visible label is the cell to the left. On a modern app the two
agree. On a legacy banking app, which is the entire reason this project exists, they
disagree precisely on the fields that matter, and a name that was recorded would then
fail to resolve.

So rungs 1 and 2 resolve against the driver's own perception snapshot: the same
function that produced the recorded name produces the name being matched, which makes
record and replay symmetric by construction. Playwright still does the heavy lifting
everywhere it is unambiguously better -- actionability checks, in-browser waiting,
request interception, structural row filtering, tracing.
"""

from __future__ import annotations

import re
import socket
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeout, sync_playwright

from ..errors import DriverError
from ..evidence.capture import EvidenceCapture
from ..perception.elements import build_indexed_elements
from ..replay.resolver import Resolution, resolve_via_ladder
from ..schema.artifact import (
    ActionType,
    AppFingerprint,
    Assertion,
    Fingerprint,
    Strategy,
    Target,
    TargetCandidate,
    render_template,
)
from ..schema.results import EvidenceRef
from .base import (
    ActionGate,
    ActionRequest,
    AssertionResult,
    IndexedElement,
    Observation,
    ResolvedElement,
    SurfaceDriver,
)

#: Roles Playwright's ``get_by_role`` accepts, used only on the structural rung.
ARIA_ROLES: frozenset[str] = frozenset(
    """alert alertdialog application article banner blockquote button caption cell checkbox code
    columnheader combobox complementary contentinfo definition deletion dialog directory document
    emphasis feed figure form generic grid gridcell group heading img insertion link list listbox
    listitem log main marquee math menu menubar menuitem menuitemcheckbox menuitemradio meter
    navigation none note option paragraph presentation progressbar radio radiogroup region row
    rowgroup rowheader scrollbar search searchbox separator slider spinbutton status strong
    subscript superscript switch tab table tablist tabpanel term textbox time timer toolbar
    tooltip tree treegrid treeitem""".split()
)

MARK_ATTR = "data-cap-el"

#: Shared by the perception pass and the in-browser wait, so that "is it there yet"
#: is answered by exactly the same definition of role and name as "what is here".
_JS_HELPERS = r"""
  const MARK = 'data-cap-el';

  const textOf = el => ((el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim());

  const isVisible = el => {
    if (!el.getClientRects || !el.getClientRects().length) return false;
    const s = window.getComputedStyle(el);
    return !(s.visibility === 'hidden' || s.display === 'none' || s.opacity === '0');
  };

  const computeRole = el => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.trim().toLowerCase();
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : 'generic';
    if (tag === 'button') return 'button';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'hidden') return 'hidden';
      if (['submit', 'button', 'reset', 'image'].includes(t)) return 'button';
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'file') return 'file';
      if (t === 'search') return 'searchbox';
      return 'textbox';
    }
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return el.multiple ? 'listbox' : 'combobox';
    if (/^h[1-6]$/.test(tag)) return 'heading';
    if (tag === 'td') return 'cell';
    if (tag === 'th') return 'columnheader';
    if (tag === 'li') return 'listitem';
    if (tag === 'p') return 'paragraph';
    return 'text';
  };

  // A field's caption where markup does not declare one. Legacy banking pages put
  // the caption in the preceding block -- `<p><b>Username</b></p>` above the input's
  // wrapper div -- with no <label>, no `for`, no aria-label and no placeholder. A
  // person reads that as the field's name; without this the field has no name at all,
  // the model has to guess which unlabelled box is which, and the recorded ladder
  // cannot lead with role+name.
  //
  // The search walks up through wrappers and backwards over siblings, and stops dead
  // at any block containing a form control, because that block is the previous
  // field's and its caption is not this one's.
  const CONTROLS = 'input,select,textarea,button';
  const precedingText = el => {
    let node = el;
    for (let hops = 0; node && node !== document.body && hops < 4; hops++) {
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.querySelector && sib.querySelector(CONTROLS)) return '';
        const t = textOf(sib);
        if (t) return t.length < 80 ? t.replace(/[:*]\s*$/, '').trim() : '';
      }
      node = node.parentElement;
    }
    return '';
  };

  // Visible label association, in the order a person's eye would resolve it. The
  // first two branches are declared by the markup; the last two are read off nearby
  // text because nothing was declared, and they say so via labelSource.
  const labelText = el => labelFor(el).text;

  const labelSource = el => labelFor(el).source;

  const labelFor = el => {
    if (el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) return { text: textOf(l), source: 'declared' };
    }
    const wrap = el.closest('label');
    if (wrap) return { text: textOf(wrap), source: 'declared' };
    const cell = el.closest('td');
    if (cell && cell.previousElementSibling) {
      const t = textOf(cell.previousElementSibling);
      if (t && t.length < 80) return { text: t.replace(/:\s*$/, '').trim(), source: 'inferred' };
    }
    const near = precedingText(el);
    return near ? { text: near, source: 'inferred' } : { text: '', source: 'declared' };
  };

  // 'inferred' only where the name had to be read off neighbouring text. Everything
  // the markup states about itself -- aria, a real label, a button's value, an
  // image's alt -- is declared.
  const nameSource = el => {
    if ((el.getAttribute('aria-label') || '').trim()) return 'declared';
    if (el.getAttribute('aria-labelledby')) return 'declared';
    const tag = el.tagName.toLowerCase();
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (['submit', 'button', 'reset', 'image'].includes(t)) return 'declared';
      return labelFor(el).text ? labelSource(el) : 'declared';
    }
    if (tag === 'select' || tag === 'textarea') return labelSource(el);
    return 'declared';
  };

  const accessibleName = el => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const parts = by.split(/\s+/)
        .map(id => { const n = document.getElementById(id); return n ? textOf(n) : ''; })
        .filter(Boolean);
      if (parts.length) return parts.join(' ');
    }
    const tag = el.tagName.toLowerCase();
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (['submit', 'button', 'reset'].includes(t)) return (el.value || '').trim();
      if (t === 'image') return (el.getAttribute('alt') || '').trim();
      return labelText(el) || (el.getAttribute('placeholder') || '').trim();
    }
    if (tag === 'select' || tag === 'textarea') return labelText(el);
    if (tag === 'img') return (el.getAttribute('alt') || '').trim();
    const t = textOf(el);
    if (t) return t.slice(0, 120);
    return (el.getAttribute('title') || '').trim();
  };

  const LANDMARK_TAGS = {
    nav: 'navigation', main: 'main', header: 'banner', footer: 'contentinfo',
    aside: 'complementary', form: 'form', section: 'region'
  };

  // The nearest enclosing region, named the way a person would refer to it:
  // its heading if it has one, else its id, else what kind of landmark it is.
  // Falling back to the bare tag would make every form on the site "form", which
  // is useless as a `within` scope.
  const regionOf = el => {
    let n = el.parentElement;
    while (n && n !== document.body) {
      const aria = n.getAttribute && n.getAttribute('aria-label');
      if (aria && aria.trim()) return aria.trim();
      const role = n.getAttribute && n.getAttribute('role');
      const tag = n.tagName.toLowerCase();
      if (LANDMARK_TAGS[tag]) {
        const h = n.querySelector('h1,h2,h3');
        if (h && textOf(h)) return textOf(h).slice(0, 60);
        const named = n.id || n.getAttribute('name');
        if (named) return named.trim();
        return LANDMARK_TAGS[tag];
      }
      if (role && ['navigation', 'main', 'banner', 'contentinfo', 'region', 'form', 'search'].includes(role)) {
        return role;
      }
      if (n.id) return n.id;
      n = n.parentElement;
    }
    return '';
  };

  const SELECTOR = [
    'a[href]', 'button', 'input', 'select', 'textarea', '[role]',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'td', 'th', 'li', 'p',
    '.error', '.title'
  ].join(',');

  // Data tables only (they have <th>). Form tables (label | value) leave these
  // empty so the recorder keeps using the cell to the left as a caption.
  const tableMeta = el => {
    const td = el.closest ? el.closest('td') : null;
    if (!td) return { column: '', row_key: '', row_index: null, col_index: null };
    const table = td.closest('table');
    const tr = td.parentElement;
    if (!table || !tr) return { column: '', row_key: '', row_index: null, col_index: null };
    // Modern tables use <th>. Legacy banking tables put the header in a <tr class=lbl>
    // of <td>s, with no <th> at all. Treat that row as headers so column-based
    // structural rungs work on both.
    let headerRow = null;
    if (table.querySelector('th')) {
      headerRow = table.querySelector('thead tr') || table.querySelector('tr');
    } else {
      headerRow = [...table.querySelectorAll('tr')].find(r => {
        if (r.querySelector('input,select,textarea,button')) return false;
        return r.classList.contains('lbl') || r.querySelector('td.lbl');
      }) || null;
    }
    if (!headerRow) return { column: '', row_key: '', row_index: null, col_index: null };
    if (tr === headerRow) {
      return { column: '', row_key: '', row_index: null, col_index: [...tr.children].indexOf(td) };
    }
    const headers = [...headerRow.children].map(c => textOf(c));
    const colIndex = [...tr.children].indexOf(td);
    const dataRows = [...table.querySelectorAll('tr')].filter(r => r.querySelector('td') && r !== headerRow);
    return {
      column: (headers[colIndex] || '').slice(0, 80),
      row_key: tr.children[0] ? textOf(tr.children[0]).slice(0, 80) : '',
      col_index: colIndex,
      row_index: dataRows.indexOf(tr)
    };
  };

  const describe = (el, ref) => {
    const tag = el.tagName.toLowerCase();
    const isField = ['input', 'select', 'textarea'].includes(tag);
    const type = (el.getAttribute('type') || '').toLowerCase();
    const grid = tableMeta(el);
    return {
      ref: ref,
      role: computeRole(el),
      name: accessibleName(el),
      name_source: nameSource(el),
      label: labelText(el),
      // A password field's contents never leave the page, not even as a preview.
      value: isField && type !== 'password' ? (el.value || '') : '',
      region: regionOf(el),
      enabled: !el.disabled,
      visible: true,
      focused: document.activeElement === el,
      tag: tag,
      column: grid.column,
      row_key: grid.row_key,
      col_index: grid.col_index,
      row_index: grid.row_index,
      attrs: { tag: tag, type: type, name: el.getAttribute('name') || '', id: el.id || '' },
      text: textOf(el).slice(0, 200)
    };
  };
"""

_PERCEIVE_JS = (
    "() => {"
    + _JS_HELPERS
    + r"""
  document.querySelectorAll('[' + MARK + ']').forEach(e => e.removeAttribute(MARK));

  const out = [];
  let ref = 0;
  for (const el of document.querySelectorAll(SELECTOR)) {
    if (out.length >= 400) break;
    const role = computeRole(el);
    if (role === 'hidden' || role === 'generic') continue;
    if (!isVisible(el)) continue;
    el.setAttribute(MARK, String(ref));
    out.push(describe(el, ref));
    ref += 1;
  }

  const landmarks = [];
  document.querySelectorAll('nav,main,header,footer,form,[role],[id]').forEach(n => {
    const label = (n.getAttribute('aria-label') || n.id || n.getAttribute('role') || '').toString();
    if (label) landmarks.push(label.trim().slice(0, 40));
  });

  return {
    elements: out,
    title: document.title || '',
    text: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 20000),
    landmarks: Array.from(new Set(landmarks)).sort().slice(0, 25),
    generator: (document.querySelector('meta[name="generator"]') || {}).content || ''
  };
}
"""
)

#: In-browser polling predicate. Playwright re-runs this on its own schedule with a
#: bounded timeout, which is how the driver waits without ever calling sleep().
_WAIT_JS = (
    "(arg) => {"
    + _JS_HELPERS
    + r"""
  const want = (arg.name || '').trim().toLowerCase();
  for (const el of document.querySelectorAll(SELECTOR)) {
    if (!isVisible(el)) continue;
    if (arg.role && computeRole(el) !== arg.role) continue;
    const got = (arg.by_label ? labelText(el) : accessibleName(el)).trim().toLowerCase();
    if (!want) return true;
    if (arg.match === 'exact' ? got === want : got.includes(want)) return true;
  }
  return false;
}
"""
)

#: Identity of one already-resolved element, for drift comparison. Built from the
#: same helpers as perception, and that is not incidental: a fingerprint computed by
#: a second, slightly different naming rule would report drift on every table-based
#: form on the site, where the two rules disagree.
_INSPECT_JS = (
    "el => {"
    + _JS_HELPERS
    + r"""
  const tag = el.tagName.toLowerCase();
  return {
    tag: tag,
    role: computeRole(el),
    name: accessibleName(el),
    name_source: nameSource(el),
    text: textOf(el).slice(0, 200),
    attrs: {
      type: (el.getAttribute('type') || '').toLowerCase(),
      name: el.getAttribute('name') || '',
      id: el.id || ''
    }
  };
}
"""
)


def _column_match(actual: str | None, wanted: str) -> bool:
    a = " ".join((actual or "").split()).rstrip("*:").strip().lower()
    w = " ".join((wanted or "").split()).rstrip("*:").strip().lower()
    return bool(w) and a == w


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _matches(actual: str, wanted: str, mode: str) -> bool:
    a, w = " ".join((actual or "").split()), " ".join((wanted or "").split())
    if not w:
        return True
    if mode == "regex":
        try:
            return bool(re.search(w, a, re.IGNORECASE))
        except re.error:
            return False
    if mode == "contains":
        return w.lower() in a.lower()
    # Exact means the whole visible string, but case-insensitively: a tenant that
    # renders a button as "LOG IN" instead of "Log In" has not changed the intent.
    return a.lower() == w.lower()


class WebPlaywrightDriver(SurfaceDriver):
    surface_kind = "web"

    def __init__(
        self,
        *,
        headless: bool = True,
        capture: EvidenceCapture | None = None,
        evidence_dir: str | Path = "evidence/_scratch",
        gates: Iterable[ActionGate] | None = None,
        default_timeout_ms: int = 10_000,
        assertion_timeout_ms: int = 3_000,
        trace: bool = True,
        slow_mo_ms: int = 0,
    ) -> None:
        super().__init__(gates)
        self.headless = headless
        self.capture = capture or EvidenceCapture(evidence_dir)
        self.default_timeout_ms = default_timeout_ms
        # Assertions get a shorter budget than actions on purpose. A checkpoint that
        # is going to fail should fail promptly; it is a question about the current
        # state, not an instruction to wait for a state to arrive.
        self.assertion_timeout_ms = assertion_timeout_ms
        self._trace_enabled = trace
        self._slow_mo = slow_mo_ms
        self._cdp_port = _free_port()
        self._session_id = uuid.uuid4().hex[:12]

        self._pw = None
        self._browser = None
        self._context = None
        self._page: Page | None = None
        self._observation: Observation | None = None
        self._observation_stale = True
        self._route_handlers: list[Any] = []
        self._last_resolution: Resolution | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "WebPlaywrightDriver":
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=self.headless,
            slow_mo=self._slow_mo,
            # Exposed so an operator in another process can attach to *this* browser
            # during a handoff instead of opening a fresh one.
            args=[f"--remote-debugging-port={self._cdp_port}"],
        )
        self._context = self._browser.new_context(viewport={"width": 1360, "height": 900})
        self._context.set_default_timeout(self.default_timeout_ms)
        if self._trace_enabled:
            self._context.tracing.start(screenshots=True, snapshots=True, sources=False)
        self._page = self._context.new_page()
        return self

    def __enter__(self) -> "WebPlaywrightDriver":
        return self.start()

    def close(self) -> None:
        try:
            if self._context is not None:
                if self._trace_enabled:
                    try:
                        self._context.tracing.stop(path=str(self.capture.trace_path()))
                    except PlaywrightError:
                        pass
                self._context.close()
            if self._browser is not None:
                self._browser.close()
        except PlaywrightError:
            pass
        finally:
            if self._pw is not None:
                self._pw.stop()
            self._pw = self._browser = self._context = self._page = None

    def finish_trace(self) -> None:
        """Write the Playwright trace without closing the window.

        Used when a headed run is left on screen after escalate/success so a
        person can see the last page. ``close`` still stops the trace if this
        was not called first.
        """
        if self._context is None or not self._trace_enabled:
            return
        try:
            self._context.tracing.stop(path=str(self.capture.trace_path()))
        except PlaywrightError:
            pass
        self._trace_enabled = False

    @property
    def page(self) -> Page:
        if self._page is None:
            raise DriverError("driver not started; call start() or use it as a context manager")
        return self._page

    @property
    def context(self):
        return self._context

    def add_route_guard(self, predicate: Callable[[str, str], str | None]) -> None:
        """Install a request-level veto.

        The allowlist uses this so a redirect, a form post or a script-initiated
        request is subject to the same policy as an explicit ``navigate`` call. A
        check that only ran on driver methods would be bypassed by the application
        itself the first time it issued a redirect.
        """

        def handler(route, request) -> None:
            denial = predicate(request.url, request.resource_type)
            if denial is None:
                route.continue_()
            else:
                route.abort("blockedbyclient")

        self._route_handlers.append(handler)
        self.page.route("**/*", handler)

    def suspend_route_guards(self) -> int:
        """Stop intercepting requests, and say how many guards were lifted.

        Necessary during a handoff, and for a reason that is not obvious until it
        deadlocks. Interception is serviced by *this* connection's event loop, and
        during a handoff this connection is blocked waiting for the human. An
        operator attached over the debugging port then issues a navigation, the
        request is intercepted, and nothing is ever there to let it through: the
        session hangs until the timeout, on the one occasion when someone is watching
        it live.

        Lifting the guard is also right on the merits. The allowlist exists to bound
        what the *automation* may reach. While a person holds the session, they are
        the accountable party, and their own browser is not subject to it either.
        Guards are reinstated before the automation resumes.
        """
        if not self._route_handlers or self._page is None:
            return 0
        lifted = 0
        for handler in self._route_handlers:
            try:
                self.page.unroute("**/*", handler)
                lifted += 1
            except PlaywrightError:
                pass
        return lifted

    def resume_route_guards(self) -> int:
        if not self._route_handlers or self._page is None:
            return 0
        for handler in self._route_handlers:
            self.page.route("**/*", handler)
        return len(self._route_handlers)

    # -- perception --------------------------------------------------------

    def _settle(self, timeout_ms: int = 3_000) -> None:
        """Reach a steady state using Playwright's own load signals."""
        for state in ("domcontentloaded", "networkidle"):
            try:
                self.page.wait_for_load_state(state, timeout=timeout_ms)  # type: ignore[arg-type]
            except (PlaywrightTimeout, PlaywrightError):
                pass

    def invalidate_perception(self) -> None:
        self._observation_stale = True

    def perceive(self, *, screenshot: bool = False, label: str = "") -> Observation:
        self._settle()
        try:
            raw = self.page.evaluate(_PERCEIVE_JS)
        except PlaywrightError as exc:
            raise DriverError(f"could not read the page: {exc}") from exc

        handles = {
            int(d["ref"]): self.page.locator(f'[{MARK_ATTR}="{int(d["ref"])}"]')
            for d in raw["elements"]
        }
        title = raw.get("title", "")
        obs = Observation(
            location=self.page.url,
            title=title,
            elements=build_indexed_elements(raw["elements"], handles=handles),
            text=raw.get("text", ""),
            app_fingerprint=AppFingerprint(
                app_name=(title.split("|")[0].strip() or None) if title else None,
                title=title,
                version_hint=raw.get("generator") or None,
                landmark_names=sorted(raw.get("landmarks", [])),
            ),
            screenshot=self.snapshot(label or "observation") if screenshot else None,
        )
        self._observation = obs
        self._observation_stale = False
        return obs

    def _current_elements(self) -> list[IndexedElement]:
        """Perception snapshot, recomputed only when the page may have moved."""
        if self._observation is None or self._observation_stale:
            self.perceive()
        assert self._observation is not None
        return self._observation.elements

    def app_fingerprint(self) -> AppFingerprint:
        if self._observation is None or self._observation_stale:
            self.perceive()
        assert self._observation is not None
        return self._observation.app_fingerprint

    # -- the candidate ladder ----------------------------------------------

    def find_candidates(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        params = params or {}
        strategy = candidate.strategy

        if strategy is Strategy.COORDINATES:
            raise NotImplementedError(
                "the web driver never resolves by coordinates; a pixel rung means this "
                "artifact was recorded by a driver this one cannot honour"
            )

        if strategy in (Strategy.ROLE_NAME, Strategy.LABEL):
            return self._find_by_perception(candidate, params)

        if strategy is Strategy.STRUCTURAL:
            return self._find_structural(candidate, params)

        if strategy is Strategy.DOM_PATH:
            if not candidate.raw:
                return []
            return self._nth(
                self._visible(self.page.locator(candidate.raw), include_hidden_inputs=True),
                candidate,
            )

        return []

    def _find_by_perception(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        by_label = candidate.strategy is Strategy.LABEL
        wanted = render_template((candidate.label if by_label else candidate.name) or "", params)
        role = (candidate.role or "").lower()
        within = render_template(candidate.within or "", params).lower()

        found: list[Any] = []
        for element in self._current_elements():
            if role and element.role != role:
                continue
            if within and within not in (element.region or "").lower():
                continue
            actual = element.label if by_label else element.name
            if not _matches(actual or "", wanted, candidate.name_match):
                continue
            if element.handle is not None:
                found.append(element.handle)
        return self._nth(found, candidate)

    def _find_structural(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        """Anchored location: a row identified by its content, a region, an ordinal.

        Row filtering stays on Playwright because it is matching row *text*, not an
        accessible name, so the two naming models cannot diverge here.
        """
        anchor = candidate.anchor
        scope: Page | Locator = self.page

        if candidate.within:
            scope = self._scope(candidate.within, params)

        if anchor is not None:
            if anchor.kind == "row_where":
                wanted = render_template(anchor.equals or "", params)
                if not wanted.strip() and anchor.column:
                    return self._find_column_cells(candidate, params)
                rows = self._visible(scope.get_by_role("row").filter(has_text=wanted))
                if len(rows) != 1:
                    # Zero rows means the anchor describes nothing; two or more means
                    # it no longer identifies one row. Returning the list unchanged
                    # lets the ladder see the count and disqualify this rung, rather
                    # than this method quietly picking a row.
                    return rows
                scope = rows[0]
            elif anchor.kind in ("near_text", "within_section"):
                text = render_template(anchor.text or "", params)
                holders = self._visible(scope.locator(f"xpath=.//*[contains(., {_xpath_literal(text)})]"))
                if not holders:
                    return []
                scope = holders[-1]  # innermost element containing the anchor text
            elif anchor.kind == "after_label":
                text = render_template(anchor.text or "", params)
                scope = scope.locator(
                    f"xpath=.//*[normalize-space(text())={_xpath_literal(text)}]/following::*[1]"
                )

        role = (candidate.role or "").lower()
        if role and role in ARIA_ROLES:
            name = render_template(candidate.name or "", params)
            loc = (
                scope.get_by_role(role, name=name, exact=candidate.name_match == "exact")  # type: ignore[arg-type]
                if name
                else scope.get_by_role(role)  # type: ignore[arg-type]
            )
        elif isinstance(scope, Locator):
            loc = scope
        else:
            return []

        return self._nth(self._visible(loc), candidate)

    def _find_column_cells(self, candidate: TargetCandidate, params: dict[str, Any]) -> list[Any]:
        """The nth data-row cell in a named column. Amount-proof: the header is the locator."""
        assert candidate.anchor is not None
        column = render_template(candidate.anchor.column or "", params)
        role = (candidate.role or "").lower()
        within = render_template(candidate.within or "", params).lower()
        found: list[Any] = []
        for element in self._current_elements():
            if role and element.role != role:
                continue
            if within and within not in (element.region or "").lower():
                continue
            if not _column_match(element.column, column):
                continue
            if element.handle is not None:
                found.append(element.handle)
        return self._nth(found, candidate)

    @staticmethod
    def _nth(found: list[Any], candidate: TargetCandidate) -> list[Any]:
        if candidate.nth is None:
            return found
        return [found[candidate.nth]] if 0 <= candidate.nth < len(found) else []

    def _scope(self, within: str, params: dict[str, Any]) -> Page | Locator:
        name = render_template(within, params)
        if name.lower() in ARIA_ROLES:
            loc = self.page.get_by_role(name.lower())  # type: ignore[arg-type]
            if loc.count() >= 1:
                return loc.first
        for probe in (f'[aria-label="{name}"]', f'[id="{name}"]'):
            try:
                loc = self.page.locator(probe)
                if loc.count() >= 1:
                    return loc.first
            except PlaywrightError:
                continue
        return self.page

    def _visible(
        self, locator: Locator, limit: int = 25, *, include_hidden_inputs: bool = False
    ) -> list[Locator]:
        """Every currently visible match.

        Hidden matches are dropped rather than counted: a template that renders an
        invisible duplicate should not make a target look ambiguous.

        ``include_hidden_inputs`` is the per-transaction token exception: the value
        lives on ``input type=hidden``, which is not visible, and the artifact
        addresses it by a low-rung ``dom_path`` (typically ``input[name='_token']``).
        """
        try:
            count = locator.count()
        except PlaywrightError:
            return []
        found: list[Locator] = []
        for i in range(min(count, limit)):
            item = locator.nth(i)
            try:
                if item.is_visible() or (include_hidden_inputs and _is_hidden_input(item)):
                    found.append(item)
            except PlaywrightError:
                continue
        return found

    def inspect_handle(self, handle: Any) -> Fingerprint:
        desc = handle.evaluate(_INSPECT_JS)
        return Fingerprint(
            role=desc.get("role") or "",
            name=(desc.get("name") or "")[:120] or None,
            tag=desc.get("tag") or None,
            attrs={k: v for k, v in (desc.get("attrs") or {}).items() if v},
        )

    def resolve(
        self,
        target: Target,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        step_id: str | None = None,
        step_index: int | None = None,
    ) -> ResolvedElement:
        params = params or {}
        budget = timeout_ms or self.default_timeout_ms
        self._settle(min(budget, 3_000))
        self.invalidate_perception()

        try:
            resolution = resolve_via_ladder(self, target, params, step_id=step_id, step_index=step_index)
        except Exception as first_error:
            # One retry, driven by an in-browser wait on the recorded first-choice
            # rung rather than by a sleep. If that rung genuinely no longer exists
            # this costs one bounded timeout and then lets the lower rungs try again
            # against a settled page.
            if not self._wait_for_top_rung(target, params, min(budget, 5_000)):
                raise first_error
            self.invalidate_perception()
            resolution = resolve_via_ladder(self, target, params, step_id=step_id, step_index=step_index)

        self._last_resolution = resolution
        return ResolvedElement(
            target_description=target.description,
            matched_rung=resolution.matched_rung,
            _handle=resolution.handle,
            observed=resolution.observed,
            resolution_ms=resolution.resolution_ms,
            candidate_index=resolution.candidate_index,
        )

    def last_resolution(self) -> Resolution | None:
        return self._last_resolution

    def _wait_for_top_rung(self, target: Target, params: dict[str, Any], timeout_ms: int) -> bool:
        candidate = target.candidates[0]
        if candidate.strategy not in (Strategy.ROLE_NAME, Strategy.LABEL):
            return False
        by_label = candidate.strategy is Strategy.LABEL
        arg = {
            "role": (candidate.role or "").lower(),
            "name": render_template((candidate.label if by_label else candidate.name) or "", params),
            "match": candidate.name_match,
            "by_label": by_label,
        }
        try:
            self.page.wait_for_function(_WAIT_JS, arg=arg, timeout=timeout_ms)
            return True
        except (PlaywrightTimeout, PlaywrightError):
            return False

    def wait_for(
        self, target: Target, params: dict[str, Any] | None = None, timeout_ms: int = 10_000
    ) -> ResolvedElement:
        return self.resolve(target, params, timeout_ms=timeout_ms)

    # -- actions -----------------------------------------------------------

    def _request(
        self,
        action: ActionType,
        *,
        description: str = "",
        url: str | None = None,
        value: str | None = None,
        step_id: str | None = None,
        step_index: int | None = None,
    ) -> ActionRequest:
        return ActionRequest(
            action=action,
            location=self.current_location(),
            target_description=description,
            url=url,
            value_preview=value,
            step_id=step_id,
            step_index=step_index,
        )

    def navigate(
        self, url: str, *, step_id: str | None = None, step_index: int | None = None
    ) -> None:
        self.guarded(
            self._request(ActionType.NAVIGATE, url=url, description=url, step_id=step_id, step_index=step_index)
        )
        self.invalidate_perception()
        try:
            # Navigation is not a click. A live tenant that took 2s last run can take
            # 15s this run, and 10s -- the action timeout -- is how you fail before
            # the HTML arrives. Actions stay at default_timeout_ms.
            self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=max(self.default_timeout_ms, 30_000),
            )
        except PlaywrightError as exc:
            raise DriverError(f"navigation to {url} failed: {exc}") from exc
        self._settle()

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
        self.guarded(
            self._request(
                action,
                description=element.target_description,
                value=value,
                step_id=step_id,
                step_index=step_index,
            )
        )
        handle: Locator = element._handle
        timeout = timeout_ms or self.default_timeout_ms
        self.invalidate_perception()

        try:
            if action is ActionType.CLICK:
                handle.click(timeout=timeout)
                self._settle()
            elif action is ActionType.TYPE:
                # Playwright refuses Locator.fill() on type=hidden even with force.
                # MERIDIAN CORE's per-transaction token lives in a hidden input; we
                # set it through the DOM so TYPE still goes through act() without a
                # new SurfaceDriver method.
                if _is_hidden_input(handle):
                    handle.evaluate(
                        """(el, v) => {
                            el.value = v;
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                        }""",
                        value or "",
                    )
                else:
                    handle.fill(value or "", timeout=timeout)
            elif action is ActionType.SELECT:
                # Exact label/value first (short timeout). MERIDIAN CORE share
                # options are ``100987-S0001 - Regular Shares ($14.00)``; the
                # recorded param is the id. Prefix match stays inside act().
                _select_option(handle, value or "", timeout)
            elif action is ActionType.WAIT_FOR:
                handle.wait_for(state="visible", timeout=timeout)
            elif action is ActionType.READ:
                self.read(element)
            elif action is ActionType.NAVIGATE:
                raise DriverError("navigate does not act on an element; call navigate()")
            else:
                raise DriverError(f"unsupported action {action}")
        except PlaywrightTimeout as exc:
            raise DriverError(
                f"{action.value} on {element.target_description!r} timed out after {timeout}ms"
            ) from exc
        except PlaywrightError as exc:
            raise DriverError(f"{action.value} on {element.target_description!r} failed: {exc}") from exc

    def read(self, element: ResolvedElement) -> str:
        handle: Locator = element._handle
        try:
            tag = (handle.evaluate("el => el.tagName.toLowerCase()") or "").lower()
            if tag in ("input", "textarea"):
                return (handle.input_value() or "").strip()
            if tag == "select":
                return (handle.evaluate("el => el.options[el.selectedIndex]?.text || ''") or "").strip()
            return " ".join((handle.inner_text() or "").split())
        except PlaywrightError as exc:
            raise DriverError(f"could not read {element.target_description!r}: {exc}") from exc

    def current_location(self) -> str:
        """Ask the page where it is, rather than trusting the cached URL.

        ``page.url`` is a value maintained from navigation events this connection has
        received, and it is stale exactly when it matters most: after a handoff, when
        an operator on a second connection moved the session. Reading it there
        reported the page the automation last visited and made a successful handoff
        look like one that changed nothing. A round trip costs a millisecond and this
        is not a hot path.
        """
        if self._page is None:
            return ""
        try:
            return self.page.evaluate("() => document.location.href")
        except PlaywrightError:
            try:
                return self.page.url
            except PlaywrightError:
                return ""

    # -- assertions --------------------------------------------------------

    def check_assertion(
        self,
        assertion: Assertion,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> AssertionResult:
        params = params or {}
        timeout_ms = timeout_ms or self.assertion_timeout_ms
        expected = render_template(assertion.value, params)
        kind = assertion.kind

        if kind == "url_matches":
            url = self.current_location()
            try:
                passed = bool(re.search(expected, url))
            except re.error as exc:
                return AssertionResult(False, f"invalid pattern: {exc}", expected)
            return AssertionResult(passed, url, f"url matching /{expected}/")

        if kind in ("text_present", "text_absent"):
            try:
                body = self.page.locator("body").inner_text(timeout=timeout_ms)
            except PlaywrightError:
                body = ""
            found = expected.lower() in " ".join(body.split()).lower()
            passed = found if kind == "text_present" else not found
            return AssertionResult(
                passed,
                ("found" if found else "not found") + " in visible text",
                f"text {kind.split('_')[1]}: {expected!r}",
            )

        if kind == "element_visible":
            try:
                self._assertion_locator(expected).first.wait_for(state="visible", timeout=timeout_ms)
                return AssertionResult(True, "visible", f"{expected} visible")
            except (PlaywrightTimeout, PlaywrightError):
                return AssertionResult(False, "not visible", f"{expected} visible")

        return AssertionResult(False, f"unsupported assertion kind {kind}", kind)

    def _assertion_locator(self, expected: str) -> Locator:
        if "=" in expected:
            role, _, name = expected.partition("=")
            role = role.strip().lower()
            if role in ARIA_ROLES:
                return self.page.get_by_role(role, name=name.strip())  # type: ignore[arg-type]
        return self.page.get_by_text(expected, exact=False)

    # -- evidence ----------------------------------------------------------

    def snapshot(self, label: str, *, step: bool = True) -> EvidenceRef:
        try:
            data = self.page.screenshot(full_page=False)
        except PlaywrightError as exc:
            raise DriverError(f"screenshot failed: {exc}") from exc
        return self.capture.screenshot(data, label, step=step)

    def session_ref(self) -> str:
        """CDP endpoint of the live browser.

        A separate operator process attaches to this and drives the very session the
        automation paused, which is what makes a handoff a transfer of control rather
        than a restart.
        """
        return f"http://127.0.0.1:{self._cdp_port}"

    @property
    def session_id(self) -> str:
        return self._session_id


def _select_option(handle: Locator, value: str, timeout: float) -> None:
    """Pick a ``<select>`` option by value, label, or share-id prefix.

    Playwright's ``select_option`` waits the full timeout for an exact match.
    MERIDIAN labels include product name and live balance, so ``100987-S0001``
    never equals the visible option text and both exact tries can burn 10s and
    fail. A prefix match on the same element is still SELECT through ``act()``.
    """
    wanted = (value or "").strip()
    quick = min(int(timeout), 1500) if timeout else 1500
    try:
        handle.select_option(value=wanted, timeout=quick)
        return
    except (PlaywrightTimeout, PlaywrightError):
        pass
    try:
        handle.select_option(label=wanted, timeout=quick)
        return
    except (PlaywrightTimeout, PlaywrightError):
        pass
    matched = handle.evaluate(
        """(sel, wanted) => {
            const opts = Array.from(sel.options || []);
            const hit = opts.find((o) => {
                const label = (o.label || o.text || "").trim();
                const val = (o.value || "").trim();
                return (
                    val === wanted
                    || label === wanted
                    || val.startsWith(wanted)
                    || label.startsWith(wanted)
                    || val.includes(wanted)
                    || label.includes(wanted)
                );
            });
            if (!hit) return null;
            sel.value = hit.value;
            sel.dispatchEvent(new Event("input", { bubbles: true }));
            sel.dispatchEvent(new Event("change", { bubbles: true }));
            return hit.value;
        }""",
        wanted,
    )
    if not matched:
        raise DriverError(f"no <option> matching {wanted!r}")


def _is_hidden_input(locator: Locator) -> bool:
    """True for ``<input type=hidden>``, which ``is_visible()`` always rejects."""
    try:
        return bool(
            locator.evaluate(
                "el => el && el.tagName && el.tagName.toLowerCase() === 'input' "
                "&& (el.getAttribute('type') || '').toLowerCase() === 'hidden'"
            )
        )
    except PlaywrightError:
        return False


def _xpath_literal(value: str) -> str:
    """Quote a string for XPath, including the awkward case of embedded quotes."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"
