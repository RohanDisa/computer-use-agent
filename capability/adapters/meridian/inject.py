"""One-shot ``?inject=<kind>`` on the first member-document request.

The target injects for us; this only chooses *which* request carries the query
parameter, and only once. Retry of the same step then hits the real page, which is
how a 503 maintenance interstitial can be dismissed and the capability still
succeed. Re-injecting on retry would exhaust the recoverable budget and look like
a hard failure.

Not a core change: ``ReplayEngine`` already calls ``injector.install`` /
``before_step``. This object is that seam.
"""

from __future__ import annotations

from typing import Any

from ...replay.injection import FaultInjector


class QueryInjector:
    def __init__(self, kind: str | None = None) -> None:
        self.kind = (kind or "").strip() or None
        if self.kind in {"none", "off", "-"}:
            self.kind = None
        self._fired = False

    @property
    def active(self) -> bool:
        return bool(self.kind)

    def summary(self) -> dict[str, Any]:
        return {"query_inject": self.kind, "fired": self._fired}

    def install(self, driver: Any, total_steps: int) -> None:
        if not self.active:
            return
        kind = self.kind

        def hook(route, request) -> None:  # noqa: ANN001
            url = request.url
            if (
                (not self._fired)
                and request.resource_type == "document"
                and "/members" in url
                and "inject=" not in url
            ):
                self._fired = True
                sep = "&" if "?" in url else "?"
                route.continue_(url=f"{url}{sep}inject={kind}")
                return
            route.continue_()

        driver.page.route("**/*", hook)

    def before_step(self, driver: Any, step: Any, total_steps: int) -> None:
        return


class CompositeInjector:
    """Fan-out so a run can carry the core Playwright faults and a query inject."""

    def __init__(self, *parts: Any) -> None:
        self.parts = parts

    @property
    def active(self) -> bool:
        return any(getattr(p, "active", False) for p in self.parts)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for part in self.parts:
            data = part.summary() if hasattr(part, "summary") else {}
            if isinstance(data, dict):
                out.update(data)
        return out

    def install(self, driver: Any, total_steps: int) -> None:
        for part in self.parts:
            part.install(driver, total_steps)

    def before_step(self, driver: Any, step: Any, total_steps: int) -> None:
        for part in self.parts:
            part.before_step(driver, step, total_steps)


def build_injector(
    *,
    query_kind: str | None = None,
    faults: tuple[str, ...] = (),
    inject_at: int | None = None,
    log=None,
) -> Any:
    query = QueryInjector(query_kind)
    core = FaultInjector(faults=faults, at_step=inject_at, log=log)
    if query.active and core.active:
        return CompositeInjector(query, core)
    if query.active:
        return query
    return core
