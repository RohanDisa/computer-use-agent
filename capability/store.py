"""Artifact persistence: versioned JSON on disk, validated on load.

No database, on purpose. An artifact is a reviewable object: a human should be able
to read it in a pull request, and a diff between v1 and v2 of a capability should be
legible enough to approve or reject. That property is worth more here than query
performance over a corpus that will never be large.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from pydantic import ValidationError

from .errors import ArtifactValidationError, SchemaVersionError
from .schema.artifact import SCHEMA_VERSION, Artifact

ARTIFACT_SUFFIX = ".json"


def parse_artifact(data: dict[str, Any], *, source: str = "<dict>") -> Artifact:
    """Validate a raw dict into an Artifact, rejecting unknown schema versions first.

    The version gate runs before Pydantic so that a v2.0 artifact produces "this
    build does not understand 2.0" rather than a wall of field errors that reads
    like the artifact is malformed.
    """
    found = data.get("schema_version")
    if found != SCHEMA_VERSION:
        raise SchemaVersionError(found, SCHEMA_VERSION)
    try:
        return Artifact.model_validate(data)
    except ValidationError as exc:
        raise ArtifactValidationError(f"{source} failed validation:\n{exc}") from exc


def load_artifact(path: str | Path) -> Artifact:
    p = Path(path)
    if not p.exists():
        raise ArtifactValidationError(f"artifact not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ArtifactValidationError(f"{p} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ArtifactValidationError(f"{p} must contain a JSON object")
    return parse_artifact(data, source=str(p))


def artifact_to_json(artifact: Artifact, redactor: Any | None = None) -> str:
    """Serialise to the exact bytes that go to disk, redacted if a redactor is given."""
    payload = artifact.model_dump(mode="json", exclude_none=True)
    if redactor is not None:
        payload = redactor.scrub(payload)
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False)


def save_artifact(
    artifact: Artifact,
    directory: str | Path,
    *,
    redactor: Any | None = None,
    overwrite: bool = False,
) -> Path:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    out = d / artifact.filename
    if out.exists() and not overwrite:
        raise ArtifactValidationError(
            f"{out} already exists. Bump `version` rather than overwriting a recorded "
            "capability; the version history is the audit trail."
        )
    out.write_text(artifact_to_json(artifact, redactor) + "\n", encoding="utf-8")
    return out


def next_version(directory: str | Path, capability_id: str) -> int:
    """The version a fresh recording of this capability should claim."""
    versions = [a.version for a in iter_artifacts(directory) if a.capability_id == capability_id]
    return max(versions, default=0) + 1


def iter_artifacts(directory: str | Path) -> Iterable[Artifact]:
    d = Path(directory)
    if not d.exists():
        return
    for p in sorted(d.glob(f"*{ARTIFACT_SUFFIX}")):
        try:
            yield load_artifact(p)
        except (SchemaVersionError, ArtifactValidationError):
            # A catalog listing should not be taken down by one bad file. The
            # specific artifact still raises loudly when it is loaded by id.
            continue


def latest_by_id(directory: str | Path) -> dict[str, Artifact]:
    """Highest version of each capability found in `directory`."""
    best: dict[str, Artifact] = {}
    for a in iter_artifacts(directory):
        cur = best.get(a.capability_id)
        if cur is None or a.version > cur.version:
            best[a.capability_id] = a
    return best


def resolve_artifact(ref: str, directory: str | Path = "artifacts") -> Artifact:
    """Load by path if `ref` looks like one, otherwise by capability id (latest version)."""
    p = Path(ref)
    if p.suffix == ARTIFACT_SUFFIX or p.exists():
        return load_artifact(p)
    found = latest_by_id(directory).get(ref)
    if found is None:
        known = ", ".join(sorted(latest_by_id(directory))) or "(none)"
        raise ArtifactValidationError(f"no capability {ref!r} in {directory}. Known: {known}")
    return found
