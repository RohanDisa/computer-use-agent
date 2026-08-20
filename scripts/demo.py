"""Produce the evidence directory: every thread of the system, end to end, offline.

    python scripts/demo.py

Runs against the bundled fixture, so it needs no network, no Docker and no API key.
Each scenario leaves its own directory under ``examples/offline-demo/``, named after
what it demonstrates, and a summary is written to ``examples/offline-demo/SUMMARY.md``.
``evidence/`` is reserved for real-model discovery and replay.

The scenarios are chosen to cover the outcomes that are easy to claim and hard to
show: not just the happy path, but the four error classes, a handoff that a human
resumes, and a capability that was discovered by a model and then replayed without
one against an account it had never seen.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from capability.discovery import Decision, ScriptedLLM, discover  # noqa: E402
from capability.escalation import AbortingEscalator, ScriptedEscalator, attach_in_thread  # noqa: E402
from capability.evidence import sweep  # noqa: E402
from capability.fixture_server import FixtureServer  # noqa: E402
from capability.replay.engine import replay  # noqa: E402
from capability.schema.artifact import (  # noqa: E402
    ActionType,
    Fingerprint,
    RiskLevel,
    Step,
    Strategy,
    Target,
    TargetCandidate,
)
from capability.store import load_artifact  # noqa: E402

EVIDENCE = ROOT / "examples" / "offline-demo"
ARTIFACT = ROOT / "tests" / "fixtures" / "parabank.read_account_activity.v1.json"
PARAMS = {"username": "john", "password": "demo", "account_id": "13566"}
MISSING = {**PARAMS, "account_id": "99999999"}


@dataclass
class Scenario:
    name: str
    shows: str
    outcome: str = ""
    directory: str = ""
    detail: list[str] = field(default_factory=list)


scenarios: list[Scenario] = []


def record(name: str, shows: str, result, detail: list[str] | None = None) -> None:
    status = getattr(result, "status", "?")
    scenarios.append(
        Scenario(
            name=name,
            shows=shows,
            outcome=getattr(status, "value", str(status)),
            directory=Path(getattr(result, "evidence_dir", "")).name,
            detail=detail or [],
        )
    )
    print(f"  {name:34} {getattr(status, 'value', status)}")


# --------------------------------------------------------------------------
# The offline decision script used for the discovery scenario
# --------------------------------------------------------------------------


def index_of(rendered: str, role: str, name: str) -> int | None:
    match = re.search(rf'^\s*\[(\d+)\] {role} "{re.escape(name)}"', rendered, re.MULTILINE)
    return int(match.group(1)) if match else None


def decision_script(rendered: str, turn: int) -> Decision:
    """What a competent operator would do, written against the screen rather than by index."""
    if (i := index_of(rendered, "textbox", "Username")) is not None and "Accounts Overview" not in rendered:
        if "value='john'" not in rendered:
            return Decision(
                action="type", element_index=i, value="john", param_name="username",
                thought="Credentials come from the caller, never from the recording.",
                expected_after="the Username field holds the login name", confidence=0.95,
            )
        if turn == 1 and (j := index_of(rendered, "textbox", "Password")) is not None:
            return Decision(
                action="type", element_index=j, value="demo", param_name="password",
                expected_after="the Password field is filled", confidence=0.95,
            )
        return Decision(
            action="click", element_index=index_of(rendered, "button", "Log In"),
            thought="Submitting the login form. Reversible by logging out.",
            expected_after='the page shows "Accounts Overview"', confidence=0.9,
        )
    if (i := index_of(rendered, "link", "13566")) is not None:
        return Decision(
            action="click", element_index=i, param_name="account_id",
            thought="The account number is the caller's argument, so it must be a parameter.",
            expected_after='the page shows "Account Details"', confidence=0.9,
        )
    if (
        (i := index_of(rendered, "cell", "$2,345.67")) is not None
        and "Account Details" in rendered
        and "read the $2,345.67 cell" not in rendered
    ):
        return Decision(
            action="read", element_index=i, param_name="balance",
            expected_after="the balance has been read", confidence=0.9,
        )
    return Decision(
        action="done", expected_after='the page shows "Account Details"',
        thought="The balance is on screen, which is what was asked for.", confidence=0.95,
    )


def with_ambiguous_balance_read(artifact):
    """Force an ambiguous resolve: after login, two overview cells read $2,345.67."""
    clone = artifact.model_copy(deep=True)
    clone.steps[4] = Step(
        id="read_balance_cell",
        index=4,
        action=ActionType.READ,
        target=Target(
            description="the $2,345.67 cell",
            candidates=[
                TargetCandidate(
                    strategy=Strategy.ROLE_NAME,
                    role="cell",
                    name="$2,345.67",
                    name_match="exact",
                    confidence=0.9,
                )
            ],
            fingerprint=Fingerprint(role="cell", name="$2,345.67"),
        ),
    )
    return clone


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


def run_replays(site: FixtureServer, artifact) -> None:
    print("\nreplay -- deterministic, no model in the loop")

    record(
        "happy path",
        "A recorded capability runs to completion and extracts a typed output.",
        replay(artifact, PARAMS, base_url=site.base_url, evidence_root=EVIDENCE, label="happy-path"),
    )

    result = replay(
        artifact, MISSING, base_url=site.base_url, evidence_root=EVIDENCE, label="no-such-account"
    )
    record(
        "business outcome",
        "The application answered 'no such account'. That is a result, not a failure, "
        "and it exits 2 rather than 1.",
        result,
        [f"outcome: {result.outcome.code}" if result.outcome else ""],
    )

    result = replay(
        artifact, PARAMS, base_url=site.base_url, evidence_root=EVIDENCE,
        inject=("interstitial",), inject_at=3, label="fault-interstitial",
    )
    record(
        "recoverable: an interstitial appears",
        "A maintenance modal covers the button the step needs. The artifact declares "
        "how to recognise and dismiss it, so the run clears it and carries on. The "
        "retry is visible in the log and reported as drift, not hidden.",
        result,
        [f"drift: {w.detail}" for w in result.drift_warnings],
    )

    for fault, at, shows in (
        (
            "slow_load",
            4,
            "Every response delayed. Actionability waiting absorbs it: a slow "
            "application is not a broken one, and the run still succeeds.",
        ),
        (
            "session_timeout",
            4,
            "The session is expired underneath the run. The application bounces to "
            "login, the next step's target is gone, and this ends as a hard failure "
            "with evidence rather than as a retry loop.",
        ),
        (
            "server_error",
            4,
            "The application returned a 500. Nothing is retried blindly; the run "
            "stops and says what it saw.",
        ),
        (
            "element_missing",
            3,
            "A recorded element never renders. Every rung of the ladder is tried, "
            "then the run escalates rather than guessing. With nobody on call it "
            "stops after writing an intervention request.",
        ),
    ):
        record(
            f"injected {fault}",
            shows,
            replay(
                artifact, PARAMS, base_url=site.base_url, evidence_root=EVIDENCE,
                inject=(fault,), inject_at=at, label=f"fault-{fault}",
            ),
        )

    risky = artifact.model_copy(deep=True)
    risky.steps[3].risk = RiskLevel.RISKY

    record(
        "escalation, nobody on call",
        "An irreversible step in an unattended run stops before acting and writes an "
        "intervention request a person could act on.",
        replay(
            risky, PARAMS, base_url=site.base_url, mode="unattended",
            escalator=AbortingEscalator(), evidence_root=EVIDENCE, label="nobody-on-call",
        ),
    )

    seen: list[str] = []

    def operator(request, driver):
        # A separate connection to the run's own browser, exactly as `capability
        # attach --session ...` would give a person.
        seen.append(attach_in_thread(request.session_ref, lambda s: s.view().url))
        return True, "reviewed the transfer and approved it"

    record(
        "escalation, human resumes",
        "The same step, with an operator attached to the live session. They approve, "
        "and the run finishes on the session it paused.",
        replay(
            risky, PARAMS, base_url=site.base_url, mode="unattended",
            escalator=ScriptedEscalator(handler=operator), evidence_root=EVIDENCE,
            label="human-resumes",
        ),
        [f"operator attached to the live session at {seen[0]}" if seen else ""],
    )

    record(
        "escalation, ambiguous target",
        "Two cells share the same accessible name. Replay refuses to pick the first "
        "and hands the live session to an operator. The operator is on call; the "
        "duplicates remain, so the run still ends escalated rather than guessing.",
        replay(
            with_ambiguous_balance_read(artifact),
            PARAMS,
            base_url=site.base_url,
            mode="unattended",
            escalator=ScriptedEscalator(handler=lambda req, drv: (True, "saw two matching cells")),
            evidence_root=EVIDENCE,
            label="ambiguous-target",
        ),
    )


def run_discovery(site: FixtureServer) -> None:
    print("\ndiscovery -- a model explores once and a capability comes out")

    result = discover(
        "Log in and read the balance of account 13566",
        site.url("index.htm"),
        llm=ScriptedLLM(resolver=decision_script),
        params=PARAMS,
        capability_id="parabank.demo_account_activity",
        name="Read the balance of one account",
        evidence_root=EVIDENCE,
        artifacts_dir=EVIDENCE / "discovered-artifacts",
        budget=10,
    )
    record(
        "discovery",
        "A model drove the application by element index, and the recorder turned its "
        "choices into a portable candidate ladder, typed parameters and verified "
        "checkpoints. The decision script is offline, so this runs without an API key.",
        result,
        [
            f"artifact: {result.artifact_path}",
            f"parameters: {', '.join(p.name for p in result.artifact.params)}"
            if result.artifact
            else "",
        ],
    )

    if result.artifact is None:
        return

    print("\nthe whole point -- replaying what was discovered, with no model")
    for account, expected in (("13566", 2345.67), ("13788", 550.25)):
        replayed = replay(
            result.artifact,
            {**PARAMS, "account_id": account},
            base_url=site.base_url,
            evidence_root=EVIDENCE,
            label=f"discovered-replay-{account}",
        )
        got = (replayed.outputs or {}).get("balance")
        record(
            f"replay of discovered artifact, account {account}",
            "The artifact recorded from one exploration, replayed deterministically. "
            + (
                "This account was never seen during discovery, which is what the "
                "parameterisation is for."
                if account != "13566"
                else "Same account as the recording."
            ),
            replayed,
            [f"balance = {got} (expected {expected})"],
        )


# --------------------------------------------------------------------------


def write_summary() -> None:
    lines = [
        "# Evidence",
        "",
        "Generated by `python scripts/demo.py` against the offline fixture in",
        "`fixtures/parabank/`. No network, no Docker, no API key.",
        "",
        "Every directory below contains `run.jsonl` (the ordered event log, redacted),",
        "`result.json` (the machine-readable outcome) and screenshots. Discovery runs",
        "also contain `llm_transcript.jsonl`; handoffs contain `intervention_request.json`",
        "and `intervention_resolution.json`.",
        "",
        "| scenario | outcome | directory |",
        "| --- | --- | --- |",
    ]
    for s in scenarios:
        lines.append(f"| {s.name} | `{s.outcome}` | `{s.directory}` |")
    lines.append("")
    for s in scenarios:
        lines.append(f"### {s.name}")
        lines.append("")
        lines.append(s.shows)
        lines.append("")
        for extra in [d for d in s.detail if d]:
            lines.append(f"- {extra}")
        if any(s.detail):
            lines.append("")
        lines.append(f"Directory: `{s.directory}` (outcome `{s.outcome}`)")
        lines.append("")

    (EVIDENCE / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")


def clear_evidence() -> None:
    """Delete the previous run's evidence, outwaiting whatever is reading it.

    On Windows a scanner routinely holds a just-written log open for a second or two,
    and a demo that dies on that is a demo nobody can rerun.
    """
    for attempt in range(6):
        try:
            if EVIDENCE.exists():
                shutil.rmtree(EVIDENCE)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.5 * (attempt + 1))


def main() -> int:
    clear_evidence()
    EVIDENCE.mkdir(parents=True)

    artifact = load_artifact(ARTIFACT)
    started = time.monotonic()

    with FixtureServer() as site:
        print(f"offline fixture on {site.base_url}")
        run_replays(site, artifact)
        run_discovery(site)

    # A run that could not rename its own directory -- because something was still
    # holding a file inside it -- gets its name now that every browser is gone.
    for old, new in sweep(EVIDENCE).items():
        for scenario in scenarios:
            if scenario.directory == old:
                scenario.directory = new

    write_summary()
    print(f"\n{len(scenarios)} scenarios in {time.monotonic() - started:.0f}s -> {EVIDENCE / 'SUMMARY.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
