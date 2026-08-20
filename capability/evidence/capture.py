"""Screenshots, traces and page snapshots.

Screenshots are the known hole in redaction: the redactor scrubs text on its way to
disk, but it cannot scrub pixels. A password field renders as dots, but an account
number on screen is in the image. The limitation is accepted and written down in
REPORT.md rather than papered over.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..schema.results import EvidenceRef

_SAFE = re.compile(r"[^a-z0-9._-]+")


def _slug(label: str) -> str:
    return _SAFE.sub("-", label.lower()).strip("-")[:60] or "capture"


class EvidenceCapture:
    """Owns the layout of one run's evidence directory."""

    def __init__(self, run_dir: str | Path, *, redactor: Any | None = None) -> None:
        self.run_dir = Path(run_dir)
        self.steps_dir = self.run_dir / "steps"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor
        self._seq = 0

    def _next(self) -> int:
        n = self._seq
        self._seq += 1
        return n

    def relative(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.run_dir.parent.parent))
        except ValueError:
            return str(path)

    def screenshot(self, data: bytes, label: str, *, step: bool = True) -> EvidenceRef:
        directory = self.steps_dir if step else self.run_dir
        directory.mkdir(parents=True, exist_ok=True)
        # The number is a capture counter, not a step index -- it exists so the
        # directory sorts in the order things happened. Naming it `step-NN` invited the
        # reading that `step-00-final-success` was taken at step zero.
        name = f"{self._next():02d}-{_slug(label)}.png" if step else f"{_slug(label)}.png"
        path = directory / name
        path.write_bytes(data)
        return EvidenceRef(kind="screenshot", path=self.relative(path), label=label)

    def text(self, content: str, label: str, *, suffix: str = ".txt", kind: str = "page_snapshot") -> EvidenceRef:
        if self.redactor is not None:
            content = self.redactor.text(content)
        path = self.run_dir / f"{_slug(label)}{suffix}"
        path.write_text(content, encoding="utf-8")
        return EvidenceRef(kind=kind, path=self.relative(path), label=label)

    def trace_path(self) -> Path:
        return self.run_dir / "trace.zip"

    def trace_ref(self) -> EvidenceRef:
        return EvidenceRef(kind="trace", path=self.relative(self.trace_path()), label="playwright trace")
