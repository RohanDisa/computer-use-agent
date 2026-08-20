"""Surface drivers. The seam between surface-agnostic logic and real mechanism."""

from .base import (
    ActionGate,
    ActionRequest,
    AssertionResult,
    IndexedElement,
    NullGate,
    Observation,
    ResolvedElement,
    SurfaceDriver,
)

__all__ = [
    "ActionGate",
    "ActionRequest",
    "AssertionResult",
    "IndexedElement",
    "NullGate",
    "Observation",
    "ResolvedElement",
    "SurfaceDriver",
    "WebPlaywrightDriver",
]


def __getattr__(name: str):
    """Import the web driver lazily so that schema-only use never loads Playwright."""
    if name == "WebPlaywrightDriver":
        from .web_playwright import WebPlaywrightDriver

        return WebPlaywrightDriver
    raise AttributeError(name)
