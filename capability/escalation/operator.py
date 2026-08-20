"""Attaching a second process to a run's live browser session.

This is the part of the handoff story that is easy to claim and hard to fake. The
driver launches Chromium with a remote debugging port and ``session_ref`` is that
endpoint, so an operator on another terminal can connect to the *same* browser, the
same tab, the same cookies, and the same half-completed form. Nothing is replayed and
nothing is logged into again.

On a desktop surface the equivalent is attaching to the same window handle rather
than launching the application again. Same idea, different mechanism -- which is why
``session_ref`` is an opaque string on the driver interface rather than a URL.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from ..errors import DriverError


@dataclass
class SessionView:
    """What an attached operator can see without touching anything."""

    url: str
    title: str
    pages: int
    session_ref: str

    def describe(self) -> str:
        return f"{self.title or '(untitled)'}\n  at   {self.url}\n  tabs {self.pages}\n  via  {self.session_ref}"


@contextmanager
def attach(session_ref: str) -> Iterator["OperatorSession"]:
    """Connect to a running session. The browser keeps running when we detach."""
    from playwright.sync_api import sync_playwright

    if not session_ref or not session_ref.startswith("http"):
        raise DriverError(
            f"{session_ref!r} is not an attachable session reference. It should be the "
            "remote debugging endpoint printed in the intervention request."
        )

    playwright = sync_playwright().start()
    try:
        try:
            browser = playwright.chromium.connect_over_cdp(session_ref)
        except Exception as exc:
            raise DriverError(
                f"could not attach to {session_ref}: {exc}. The run may have finished, "
                "which closes the session."
            ) from exc
        try:
            yield OperatorSession(browser, session_ref)
        finally:
            # Close our connection, not the browser. The run still needs it.
            browser.close()
    finally:
        playwright.stop()


def attach_in_thread(session_ref: str, work: "Callable[[OperatorSession], Any]", timeout_s: float = 60.0) -> Any:
    """Run operator work against a live session from inside a process already driving one.

    Playwright's synchronous API allows one instance per thread, so a process that is
    already running a driver cannot simply open a second connection on the same
    thread. A real operator is in a separate process and never meets this, but an
    in-process escalator -- the automated tests, or a handoff handled by the same
    program -- does. Running the attachment on its own thread is the honest fix: the
    connection really is separate, and the browser genuinely does not care who is
    talking to it.
    """
    from concurrent.futures import ThreadPoolExecutor

    def run() -> Any:
        with attach(session_ref) as session:
            return work(session)

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="operator") as pool:
        return pool.submit(run).result(timeout=timeout_s)


class OperatorSession:
    """A human's view of a live automated session."""

    def __init__(self, browser, session_ref: str) -> None:
        self._browser = browser
        self.session_ref = session_ref

    @property
    def page(self):
        contexts = self._browser.contexts
        if not contexts or not contexts[0].pages:
            raise DriverError("the session has no open pages; it may have been closed")
        return contexts[0].pages[0]

    def view(self) -> SessionView:
        page = self.page
        return SessionView(
            url=page.url,
            title=page.title(),
            pages=sum(len(c.pages) for c in self._browser.contexts),
            session_ref=self.session_ref,
        )

    def goto(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded")

    def fill(self, selector: str, value: str) -> None:
        self.page.fill(selector, value)

    def click(self, selector: str) -> None:
        self.page.click(selector)
