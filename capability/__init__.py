"""Computer-use automation: the model discovers, the artifact is the capability,
deterministic replay is how a production agent invokes it.

Import policy, enforced by tests:
  * ``capability.schema``  imports no driver and contains no locator syntax.
  * ``capability.replay``  imports no LLM client.
"""

from .errors import (
    AllowlistDenied,
    AmbiguousTargetError,
    ArtifactValidationError,
    CapabilityError,
    NotHoldingControl,
    ParamValidationError,
    RiskBlocked,
    SchemaVersionError,
    TargetResolutionError,
)
from .schema import Artifact, ReplayResult, ReplayStatus
from .store import load_artifact, resolve_artifact, save_artifact

__version__ = "0.1.0"

__all__ = [
    "Artifact",
    "ReplayResult",
    "ReplayStatus",
    "load_artifact",
    "resolve_artifact",
    "save_artifact",
    "CapabilityError",
    "SchemaVersionError",
    "ArtifactValidationError",
    "ParamValidationError",
    "TargetResolutionError",
    "AmbiguousTargetError",
    "AllowlistDenied",
    "RiskBlocked",
    "NotHoldingControl",
    "__version__",
]
