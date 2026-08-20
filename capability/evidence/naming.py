"""Naming a run's evidence directory after what the run turned out to demonstrate.

A directory called ``replay-20260815T185424-8fda08`` tells a reviewer nothing.
``replay-hard-failure-fault-session_timeout-20260815T185424-8fda08`` tells them what
they are looking at before they open it, and makes ``evidence/`` readable as a
contents page.

The status is not knowable until the run ends, so the directory is created neutrally
and renamed once at the end. The retry loop is not superstition: on Windows the
browser's trace file and screenshot handles are released a moment after close, and a
rename issued in that window fails with a sharing violation. Losing the name is
harmless but it makes the evidence harder to read, which is the one job it has.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

#: Roughly four seconds in total. Generous because the thing holding the file is
#: usually a virus scanner reading it for the first time, which is not something the
#: process can coordinate with -- only outwait.
RENAME_ATTEMPTS = 8
RENAME_BACKOFF_S = 0.12

#: How a replay status appears in a directory name. ``failed`` is written as
#: ``hard-failure`` because that is the word the error taxonomy uses, and a reviewer
#: moving between the log and the directory listing should not have to translate.
#: The sweep and the end-of-run rename share this map so they cannot disagree and
#: stack one vocabulary on top of the other.
STATUS_SLUG = {
    "success": "success",
    "business_outcome": "business-outcome",
    "failed": "hard-failure",
    "escalated": "escalated",
}


def slugify(*parts: str | None) -> str:
    """Join name parts into one filesystem-safe slug, dropping the empty ones."""
    joined = "-".join(str(p) for p in parts if p)
    return re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", joined)).strip("-")


def sweep(root: Path | str, prefix: str = "replay") -> dict[str, str]:
    """Give provisional names a second chance, once nothing is running.

    The rename at the end of a run is opportunistic: it happens while the browser is
    still being torn down, and on Windows a file inside the directory is sometimes
    still held -- by the departing Playwright process, or by a scanner reading a
    just-written log. Retrying for a few seconds inside the run fixes most of it and
    is not worth extending, because the run has already finished and the caller is
    waiting on a directory name.

    Sweeping afterwards costs nothing and catches the rest. Returns the renames it
    made, so a caller holding stale paths can update them.
    """
    root = Path(root)
    renamed: dict[str, str] = {}
    if not root.exists():
        return renamed

    for directory in sorted(root.iterdir()):
        result = directory / "result.json"
        if not directory.is_dir() or not directory.name.startswith(f"{prefix}-") or not result.exists():
            continue
        try:
            payload = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        slug = STATUS_SLUG.get(str(payload.get("status", "")))
        if not slug or slug in directory.name:
            continue

        suffix = directory.name[len(prefix) + 1 :]
        target = root / slugify(prefix, slug, suffix)
        landed = finalise_run_dir(directory, target)
        if landed != directory:
            renamed[directory.name] = landed.name
            _repoint(landed / "result.json", directory.name, landed.name)
    return renamed


def _repoint(path: Path, old: str, new: str) -> None:
    """Keep the evidence paths recorded inside a renamed directory pointing at it."""
    try:
        path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    except OSError:
        pass


def finalise_run_dir(run_dir: Path, target: Path) -> Path:
    """Rename a finished run's directory, returning wherever it actually ended up.

    Never raises. An evidence directory that kept its provisional name is a cosmetic
    problem; a run that reported failure because it could not rename a folder is a
    real one.
    """
    if target == run_dir or target.exists():
        return run_dir

    for attempt in range(RENAME_ATTEMPTS):
        try:
            run_dir.rename(target)
            return target
        except OSError:
            if attempt == RENAME_ATTEMPTS - 1:
                return run_dir
            time.sleep(RENAME_BACKOFF_S * (attempt + 1))
    return run_dir
