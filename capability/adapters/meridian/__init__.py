"""MERIDIAN CORE adapter: allowlist, risk, role gating, one-shot query inject.

Nothing here is a new driver. Replay still talks to ``SurfaceDriver``; this package
loads the policies that make that driver fail closed on this origin, and the role
gate that refuses a teller Place Hold before the click.
"""

from pathlib import Path

ADAPTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = ADAPTER_DIR.parents[2]
ALLOWLIST_PATH = ADAPTER_DIR / "allowlist.yaml"
RISK_POLICY_PATH = ADAPTER_DIR / "risk_policy.yaml"
OUTCOMES_PATH = ADAPTER_DIR / "outcomes.yaml"
ARTIFACTS_DIR = REPO_ROOT / "artifacts" / "meridian"
ENTRY_URL = "https://web-sample.interface-hiring.com/signon"

from .role import RoleGate, role_of  # noqa: E402
from .stack import meridian_replay_kwargs  # noqa: E402

__all__ = [
    "ADAPTER_DIR",
    "ALLOWLIST_PATH",
    "ARTIFACTS_DIR",
    "ENTRY_URL",
    "OUTCOMES_PATH",
    "REPO_ROOT",
    "RISK_POLICY_PATH",
    "RoleGate",
    "meridian_replay_kwargs",
    "role_of",
]
