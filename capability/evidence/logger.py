"""Structured JSONL run logs.

One line per event, append-only, every value passed through the redactor on the way
out. Redaction happens here rather than at each call site because "remember to
redact" is not a security control -- the only version that holds is the one where
there is no path to disk that skips it.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def new_run_id(prefix: str = "") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    suffix = os.urandom(3).hex()
    return f"{prefix}{stamp}-{suffix}" if prefix else f"{stamp}-{suffix}"


def run_dir_for(kind: str, run_id: str, root: str | Path = "evidence") -> Path:
    d = Path(root) / f"{kind}-{run_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


class RunLogger:
    """Append-only JSONL writer with a redaction choke point."""

    def __init__(
        self,
        run_dir: str | Path,
        *,
        filename: str = "run.jsonl",
        redactor: Any | None = None,
        echo: bool = False,
    ) -> None:
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.run_dir / filename
        self.redactor = redactor
        self.echo = echo
        self._lock = threading.Lock()
        self._fh = self.path.open("a", encoding="utf-8")
        self._closed = False

    def event(self, kind: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
        }
        record.update(fields)
        if self.redactor is not None:
            record = self.redactor.scrub(record)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            if not self._closed:
                self._fh.write(line + "\n")
                self._fh.flush()
        if self.echo:
            print(f"  · {kind}: {_brief(record)}", file=sys.stderr)
        return record

    def write_json(self, name: str, payload: Any) -> Path:
        """Write a sidecar JSON file (result.json, intervention_request.json, ...)."""
        if self.redactor is not None:
            payload = self.redactor.scrub(payload)
        out = self.run_dir / name
        out.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
        return out

    def append_jsonl(self, name: str, payload: dict[str, Any]) -> None:
        if self.redactor is not None:
            payload = self.redactor.scrub(payload)
        with (self.run_dir / name).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._fh.close()

    def __enter__(self) -> "RunLogger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _brief(record: dict[str, Any]) -> str:
    skip = {"at", "kind"}
    bits = []
    for k, v in record.items():
        if k in skip:
            continue
        text = str(v)
        bits.append(f"{k}={text[:70]}")
        if len(bits) >= 4:
            break
    return " ".join(bits)
