"""Command line interface.

One verb per thread of the system. ``discover`` explores an application with a model
and records a capability; ``replay`` runs a recorded one with no model involved;
``validate`` checks an artifact without touching a browser; ``attach`` connects to a
run that has stopped and asked for help; ``fixture`` serves the offline stand-in so
all of it can be exercised with no network and no Docker.

Exit codes are meaningful, because a capability is meant to be invoked by
something other than a person:

===  =========================================================================
0    SUCCESS -- the capability did its job
2    BUSINESS_OUTCOME -- the capability did its job and the answer was "no"
3    ESCALATED -- stopped safely, a human is needed
1    FAILED -- hard failure, see the evidence directory
4    the invocation itself was wrong (bad artifact, bad parameters)
===  =========================================================================

0 and 2 are both successes. They are distinct so that a caller can branch on the
difference without parsing anything.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .errors import ArtifactValidationError, CapabilityError, ParamValidationError, SchemaVersionError
from .replay.injection import FAULTS
from .schema.results import ReplayStatus
from .store import load_artifact

EXIT_CODES = {
    ReplayStatus.SUCCESS: 0,
    ReplayStatus.FAILED: 1,
    ReplayStatus.BUSINESS_OUTCOME: 2,
    ReplayStatus.ESCALATED: 3,
}
EXIT_BAD_INVOCATION = 4


def _params(raw: str | None = None, *, path: str | Path | None = None) -> dict[str, Any]:
    """Parse ``--params`` (inline JSON) or ``--params-file``.

    A file is not a convenience. Parameters routinely contain credentials, and a
    command line is visible in the process table and saved in shell history.
    PowerShell also strips the quotes out of inline JSON, so a file is the form
    that actually works there.
    """
    if raw and path:
        raise SystemExit("pass --params or --params-file, not both")
    if path:
        raw = Path(path).read_text(encoding="utf-8")
    if not raw:
        return {}
    if raw.startswith("@"):
        raw = Path(raw[1:]).read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"--params is not valid JSON: {exc}\n"
            "On PowerShell, inline JSON usually arrives with its quotes stripped. "
            "Use --params-file params-login.json instead."
        )
    if not isinstance(parsed, dict):
        raise SystemExit("--params must be a JSON object")
    return parsed


def cmd_validate(args: argparse.Namespace) -> int:
    """Everything checkable about an artifact without opening a browser."""
    try:
        artifact = load_artifact(args.artifact)
    except (ArtifactValidationError, SchemaVersionError) as exc:
        print(f"invalid: {exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION

    print(f"{artifact.capability_id} v{artifact.version}  [{artifact.approval}]")
    print(f"  {artifact.name}: {artifact.description}")
    print(f"  surface     : {artifact.surface.kind.value} {artifact.surface.entry_url}")
    print(f"  parameters  : {', '.join(p.name + ('*' if p.sensitive else '') for p in artifact.params) or '-'}")
    print(f"  outputs     : {', '.join(f'{o.name}:{o.type}' for o in artifact.outputs) or '-'}")
    print(f"  steps       : {len(artifact.steps)} ({sum(1 for s in artifact.steps if s.risk.value == 'risky')} risky)")
    print(f"  outcomes    : {', '.join(o.code for o in artifact.known_outcomes) or '-'}")

    for step in artifact.steps:
        if not step.target:
            continue
        first = step.target.candidates[0]
        if first.strategy.value in ("dom_path", "coordinates"):
            print(
                f"  warning     : step {step.index} ({step.id}) leads with "
                f"{first.strategy.value} -- brittle first choice",
                file=sys.stderr,
            )
        elif first.name_inferred:
            print(
                f"  warning     : step {step.index} ({step.id}) leads with the name "
                f"{first.name or first.label!r}, which the application does not declare "
                "-- it was read off nearby text",
                file=sys.stderr,
            )
    print("  * = sensitive, redacted on every path to disk")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    from .replay.engine import replay

    try:
        artifact = load_artifact(args.artifact)
    except (ArtifactValidationError, SchemaVersionError) as exc:
        print(f"invalid artifact: {exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION

    server = None
    base_url = args.base_url
    if args.fixture:
        from .fixture_server import FixtureServer

        server = FixtureServer().start()
        base_url = server.base_url
        print(f"offline fixture on {base_url}")

    try:
        result = replay(
            artifact,
            _params(args.params, path=args.params_file),
            base_url=base_url,
            mode=args.mode,
            headless=not args.headed,
            inject=tuple(args.inject or ()),
            inject_at=args.inject_at,
            strict_fingerprint=args.strict_fingerprint,
            evidence_root=args.evidence,
            label=args.label,
            safety=not args.no_safety,
            escalator=_escalator(args),
            echo=args.verbose,
            allowlist_path=getattr(args, "allowlist", None),
            risk_policy_path=getattr(args, "risk_policy", None),
        )
    except ParamValidationError as exc:
        print(f"{exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION
    except CapabilityError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION
    finally:
        if server is not None:
            server.stop()

    print()
    print(result.summary_line())
    if result.outcome:
        print(f"  outcome  : {result.outcome.code} -- {result.outcome.description}")
        print(f"  detected : {result.outcome.detected_by}")
    if result.outputs:
        for name, value in result.outputs.items():
            print(f"  output   : {name} = {value!r}")
    if result.failure:
        print(f"  failed   : {result.failure.message}")
        print(f"  expected : {result.failure.expected}")
        print(f"  observed : {result.failure.observed}")
    for warning in result.drift_warnings:
        print(f"  drift    : [{warning.kind}] {warning.detail}")
    if result.intervention_ref:
        print(f"  handoff  : {result.intervention_ref}")
    print(f"  evidence : {result.evidence_dir}")

    return EXIT_CODES.get(result.status, 1)


def _escalator(args: argparse.Namespace):
    """Build the operator channel named on the command line.

    ``none`` is the honest default for an unattended invocation: with nobody on call,
    a run that stops should report ESCALATED and exit, not block forever waiting for
    a prompt no one will read.
    """
    choice = getattr(args, "operator", "none")
    if choice == "console":
        from .escalation import ConsoleEscalator

        return ConsoleEscalator()
    if choice == "abort":
        from .escalation import AbortingEscalator

        return AbortingEscalator()
    return None


def cmd_discover(args: argparse.Namespace) -> int:
    from .discovery import LLMError, ScriptedLLM, available_providers, build_client, discover

    server = None
    entry_url = args.url
    if args.fixture:
        from .fixture_server import FixtureServer

        server = FixtureServer().start()
        entry_url = server.url("index.htm")
        print(f"offline fixture on {server.base_url}")

    try:
        llm = build_client(args.provider, args.model)
    except LLMError as exc:
        if server is not None:
            server.stop()
        print(f"{exc}", file=sys.stderr)
        print(f"providers with a key in the environment: {available_providers() or '(none)'}", file=sys.stderr)
        return EXIT_BAD_INVOCATION

    try:
        result = discover(
            args.goal,
            entry_url,
            llm=llm,
            params=_params(args.params, path=args.params_file),
            capability_id=args.capability_id,
            name=args.name,
            budget=args.budget,
            mode=args.mode,
            headless=not args.headed,
            evidence_root=args.evidence,
            artifacts_dir=args.artifacts,
            escalator=_escalator(args),
            safety=not args.no_safety,
            echo=args.verbose,
            allowlist_path=getattr(args, "allowlist", None),
            risk_policy_path=getattr(args, "risk_policy", None),
        )
    except CapabilityError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION
    finally:
        if server is not None:
            server.stop()

    print()
    print(result.summary_line())
    if result.artifact is not None:
        artifact = result.artifact
        print(f"  recorded : {artifact.capability_id} v{artifact.version} -> {result.artifact_path}")
        print(f"  params   : {', '.join(p.name + ('*' if p.sensitive else '') for p in artifact.params) or '-'}")
        print(f"  outputs  : {', '.join(o.name for o in artifact.outputs) or '-'}")
        print(f"  approval : {artifact.approval} -- review it before anything depends on it")
    for path in result.interventions:
        print(f"  handoff  : {path}")
    print(f"  evidence : {result.evidence_dir}")

    if result.status == "recorded":
        return 0
    if result.status == "escalated":
        return 3
    return 1


def cmd_attach(args: argparse.Namespace) -> int:
    """Join a live session that a run has handed over."""
    from .errors import DriverError
    from .escalation import attach

    try:
        with attach(args.session) as session:
            view = session.view()
            print(view.describe())
            if args.goto:
                session.goto(args.goto)
                print(f"  moved to {session.page.url}")
            print()
            print("This is the run's own session. Anything you do here, it will see.")
            print("Return to the terminal running the capability to hand control back.")
    except DriverError as exc:
        print(f"{exc}", file=sys.stderr)
        return EXIT_BAD_INVOCATION
    return 0


def cmd_fixture(args: argparse.Namespace) -> int:
    import threading

    from .fixture_server import FixtureServer

    with FixtureServer(port=args.port) as server:
        print(f"offline ParaBank on {server.url('index.htm')}")
        print("log in with any username and password. ctrl-c to stop.")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            print()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="capability", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="check an artifact without running it")
    validate.add_argument("--artifact", required=True, help="path to an artifact JSON file")
    validate.set_defaults(func=cmd_validate)

    rep = sub.add_parser("replay", help="execute a recorded capability deterministically")
    rep.add_argument("--artifact", required=True)
    rep.add_argument("--params", help="JSON object. Prefer --params-file on PowerShell.")
    rep.add_argument("--params-file", help="path to a JSON object of parameters")
    rep.add_argument("--mode", choices=("attended", "unattended"), default="attended")
    rep.add_argument("--base-url", help="run against a different origin than the recorded one")
    rep.add_argument("--fixture", action="store_true", help="run against the offline fixture site")
    rep.add_argument("--headed", action="store_true", help="show the browser")
    rep.add_argument(
        "--inject",
        action="append",
        choices=FAULTS,
        help="inject a fault to demonstrate an error path; repeatable",
    )
    rep.add_argument("--inject-at", type=int, help="step index to inject at")
    rep.add_argument(
        "--strict-fingerprint",
        action="store_true",
        help="refuse to run if the application changed since recording",
    )
    rep.add_argument("--evidence", default="evidence", help="evidence root directory")
    rep.add_argument("--label", help="name the evidence directory explicitly")
    _add_guardrail_flags(rep)
    rep.add_argument("-v", "--verbose", action="store_true", help="echo run events to stderr")
    rep.set_defaults(func=cmd_replay)

    dis = sub.add_parser("discover", help="explore an application with a model and record a capability")
    dis.add_argument("--goal", required=True, help="what to accomplish, in plain English")
    dis.add_argument("--url", help="where to start")
    dis.add_argument("--fixture", action="store_true", help="explore the offline fixture site")
    dis.add_argument("--params", help="JSON object of values the goal refers to. Prefer --params-file on PowerShell.")
    dis.add_argument("--params-file", help="path to a JSON object of parameters")
    dis.add_argument("--capability-id", help="dotted slug for the recorded capability")
    dis.add_argument("--name", help="human-readable name for the capability")
    dis.add_argument(
        "--provider",
        choices=("openai", "anthropic", "groq"),
        help="defaults to whichever key is set",
    )
    dis.add_argument("--model", help="model name for the chosen provider")
    dis.add_argument("--budget", type=int, default=70, help="maximum actions before giving up")
    dis.add_argument("--mode", choices=("attended", "unattended"), default="attended")
    dis.add_argument("--headed", action="store_true", help="show the browser")
    dis.add_argument("--evidence", default="evidence")
    dis.add_argument("--artifacts", default="artifacts", help="where to write the recorded artifact")
    _add_guardrail_flags(dis)
    dis.add_argument("-v", "--verbose", action="store_true")
    dis.set_defaults(func=cmd_discover)

    att = sub.add_parser("attach", help="join the live session of a run that asked for help")
    att.add_argument("--session", required=True, help="session_ref from the intervention request")
    att.add_argument("--goto", help="navigate the session to this URL after attaching")
    att.set_defaults(func=cmd_attach)

    fix = sub.add_parser("fixture", help="serve the offline ParaBank stand-in")
    fix.add_argument("--port", type=int, default=8081)
    fix.set_defaults(func=cmd_fixture)

    return parser


def _add_guardrail_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--operator",
        choices=("none", "console", "abort"),
        default="none",
        help="who to ask when the run stops: nobody, this terminal, or refuse immediately",
    )
    parser.add_argument(
        "--no-safety",
        action="store_true",
        help="run without allowlist, risk policy or redaction. For debugging only.",
    )
    parser.add_argument(
        "--allowlist",
        help="path to an allowlist YAML (defaults to config/allowlist.yaml)",
    )
    parser.add_argument(
        "--risk-policy",
        help="path to a risk-policy YAML (defaults to config/risk_policy.yaml)",
    )


def _load_env() -> None:
    """Read a local ``.env`` before anything asks the environment a question.

    Searched from the working directory, not from this file. The default search starts
    at the calling module, which for an installed package is somewhere inside
    site-packages -- so the ``.env`` sitting next to the artifacts you are running
    would never be found.

    Only fills in names that are not already set, so an explicitly exported variable
    always beats the file. Missing python-dotenv is not an error: every command except
    ``discover`` runs without any environment at all, and ``discover`` says exactly
    which key it wanted if it turns out not to be there.
    """
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:  # pragma: no cover - dotenv is a declared dependency
        return
    found = find_dotenv(usecwd=True)
    if found:
        load_dotenv(found, override=False)


def main(argv: list[str] | None = None) -> int:
    _load_env()
    args = build_parser().parse_args(argv)
    if args.command == "discover" and not (args.url or args.fixture):
        print("discover needs either --url or --fixture", file=sys.stderr)
        return EXIT_BAD_INVOCATION
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
