"""Deliberate faults, so the error paths can be demonstrated rather than described.

Every fault is injected at the network or page layer rather than by special-casing
the engine. That matters: the engine has no idea a fault is present, so what the
evidence shows is genuinely how replay behaves when an application misbehaves, not
how it behaves when told to pretend. The same faults can be aimed at the real
ParaBank and at the offline fixture without either knowing about them.

The faults map onto the taxonomy on purpose, so that every class in it can be shown
rather than asserted:

==================  =========================================================
fault               what it should produce
==================  =========================================================
``interstitial``    a modal appears over the step's target; the artifact
                    declares how to dismiss it -> RECOVERABLE, then success
``session_timeout`` clears cookies mid-run; the app bounces to login and the
                    next step's target is gone -> HARD_FAILURE with evidence
``slow_load``       delays responses; Playwright's actionability waits absorb
                    it, which is the point -- a slow app is not a broken one
``server_error``    500s the next document request -> HARD_FAILURE
``element_missing`` the step's target never renders -> ladder exhaustion,
                    then ESCALATE (nobody on call still ends the run)
==================  =========================================================
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover
    from ..drivers.web_playwright import WebPlaywrightDriver
    from ..schema.artifact import Step

FAULTS = ("interstitial", "session_timeout", "slow_load", "server_error", "element_missing")

SLOW_LOAD_DELAY_S = 2.0

#: A modal over the page, of the kind banks put in front of you at the worst moment:
#: a maintenance notice, a survey, a cookie banner. Transient and dismissible, which
#: is precisely what separates RECOVERABLE from HARD_FAILURE -- the run can clear it
#: itself, provided the artifact says how.
_INTERSTITIAL_JS = r"""
() => {
  if (document.getElementById('injectedInterstitial')) return false;
  const veil = document.createElement('div');
  veil.id = 'injectedInterstitial';
  veil.setAttribute('role', 'dialog');
  veil.setAttribute('aria-label', 'Scheduled Maintenance');
  veil.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:99999;' +
    'display:flex;align-items:center;justify-content:center';
  const card = document.createElement('div');
  card.style.cssText = 'background:#fff;padding:28px 32px;max-width:420px;font-family:sans-serif';
  const title = document.createElement('h2');
  title.textContent = 'Scheduled Maintenance';
  const body = document.createElement('p');
  body.textContent = 'Online banking will be unavailable this Sunday from 02:00 to 04:00.';
  const close = document.createElement('button');
  close.type = 'button';
  close.textContent = 'Continue to Account';
  close.onclick = () => veil.remove();
  card.append(title, body, close);
  veil.append(card);
  document.body.append(veil);
  return true;
}
"""

#: Removes elements whose accessible name matches, standing in for "the resource
#: that renders it was blocked". The observable effect on the resolver is the same:
#: the ladder runs out of rungs.
_REMOVE_BY_NAME_JS = r"""
(wanted) => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const want = norm(wanted);
  if (!want) return 0;
  let removed = 0;
  document.querySelectorAll('a,button,input,select,textarea,td,th,p,h1,h2,h3').forEach(el => {
    const tag = el.tagName.toLowerCase();
    const text = (tag === 'input') ? norm(el.value) : norm(el.innerText || el.textContent);
    const label = norm(el.getAttribute('aria-label') || '');
    if (text === want || label === want) { el.remove(); removed++; }
  });
  return removed;
}
"""


class UnknownFault(ValueError):
    def __init__(self, name: str) -> None:
        super().__init__(f"unknown fault {name!r}. Available: {', '.join(FAULTS)}")


@dataclass
class FaultInjector:
    """Applies the requested faults at the right moment in a run.

    ``at_step`` defaults to late in the flow rather than the beginning. A session
    that expires before login proves nothing; the interesting case is the one where
    the run is most of the way through something irreversible.
    """

    faults: tuple[str, ...] = ()
    at_step: int | None = None
    log: Callable[[str, dict[str, Any]], None] | None = None
    _fired: set[str] = field(default_factory=set, init=False)
    _routes_installed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        for name in self.faults:
            if name not in FAULTS:
                raise UnknownFault(name)

    @property
    def active(self) -> bool:
        return bool(self.faults)

    def _note(self, fault: str, **fields: Any) -> None:
        if self.log is not None:
            self.log(fault, fields)

    def trigger_step(self, total_steps: int) -> int:
        if self.at_step is not None:
            return self.at_step
        return max(1, total_steps - 2)

    # -- installation -----------------------------------------------------

    def install(self, driver: "WebPlaywrightDriver", total_steps: int) -> None:
        """Register route-level faults. Called once, after the session opens."""
        if not self.active or self._routes_installed:
            return
        self._routes_installed = True
        page = driver.page

        if "slow_load" in self.faults:
            delay = SLOW_LOAD_DELAY_S

            def slow(route, request) -> None:
                # The one legitimate sleep in the codebase: slowness is the thing
                # being simulated, and it happens on the network, not in the engine.
                if request.resource_type == "document":
                    time.sleep(delay)
                route.continue_()

            page.route("**/*", slow)
            self._note("slow_load", delay_s=delay, scope="document requests")

        if "server_error" in self.faults:
            trigger = self.trigger_step(total_steps)

            def error(route, request) -> None:
                if request.resource_type == "document" and "server_error" in self._fired:
                    route.fulfill(
                        status=500,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><head><title>ParaBank | Error</title></head><body>"
                            "<h1 class='title'>Internal Server Error</h1>"
                            "<p class='error'>The application encountered an unexpected "
                            "condition. Request id 500-injected.</p></body></html>"
                        ),
                    )
                else:
                    route.continue_()

            page.route("**/*", error)
            self._note("server_error", armed_from_step=trigger)

    # -- per-step ---------------------------------------------------------

    def before_step(self, driver: "WebPlaywrightDriver", step: "Step", total_steps: int) -> None:
        """Fire the faults that are aimed at a specific point in the flow."""
        if not self.active or step.index != self.trigger_step(total_steps):
            return

        if "interstitial" in self.faults and "interstitial" not in self._fired:
            self._fired.add("interstitial")
            shown = driver.page.evaluate(_INTERSTITIAL_JS)
            driver.invalidate_perception()
            self._note("interstitial", at_step=step.index, shown=bool(shown))

        if "session_timeout" in self.faults and "session_timeout" not in self._fired:
            self._fired.add("session_timeout")
            context = driver.context
            if context is not None:
                context.clear_cookies()
            driver.invalidate_perception()
            self._note("session_timeout", at_step=step.index, detail="session cookies cleared")

        if "server_error" in self.faults:
            self._fired.add("server_error")

        if "element_missing" in self.faults and "element_missing" not in self._fired:
            self._fired.add("element_missing")
            wanted = _target_name(step)
            removed = 0
            if wanted:
                removed = driver.page.evaluate(_REMOVE_BY_NAME_JS, wanted)
                driver.invalidate_perception()
            self._note("element_missing", at_step=step.index, target=wanted, removed=removed)

    def summary(self) -> dict[str, Any]:
        return {"requested": list(self.faults), "fired": sorted(self._fired), "at_step": self.at_step}


def _target_name(step: "Step") -> str:
    if step.target is None:
        return ""
    for candidate in step.target.candidates:
        if candidate.name:
            return candidate.name
        if candidate.label:
            return candidate.label
    return ""
