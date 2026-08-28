"""Shared builders and the offline surface.

The whole suite runs with no network and no ParaBank: the fixture site is served
over a real HTTP server on an ephemeral port, so navigation, the allowlist's host
and port checks, and route interception all behave as they do against a live app.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

if str(REPO_ROOT) not in sys.path:  # allows `pytest` without an editable install
    sys.path.insert(0, str(REPO_ROOT))

from capability.schema.artifact import (  # noqa: E402
    ActionType,
    Artifact,
    Assertion,
    BusinessOutcome,
    Checkpoint,
    Fingerprint,
    OutputSpec,
    ParamSpec,
    Provenance,
    RiskLevel,
    Step,
    Strategy,
    SurfaceKind,
    SurfaceSpec,
    Target,
    TargetCandidate,
    ValueRef,
)


# -- artifact builders ------------------------------------------------------


def make_fingerprint(role: str = "button", name: str | None = "Submit") -> Fingerprint:
    return Fingerprint(role=role, name=name, tag="button", attrs={"type": "submit"}, text_hash="abc123")


def role_name(role: str, name: str, *, match: str = "exact", confidence: float = 0.95, **kw) -> TargetCandidate:
    return TargetCandidate(
        strategy=Strategy.ROLE_NAME, role=role, name=name, name_match=match, confidence=confidence, **kw
    )


def label_candidate(text: str, *, match: str = "exact", confidence: float = 0.8, **kw) -> TargetCandidate:
    return TargetCandidate(
        strategy=Strategy.LABEL, label=text, name_match=match, confidence=confidence, **kw
    )


def make_target(
    description: str = "the Submit button",
    *,
    role: str = "button",
    name: str = "Submit",
    extra: list[TargetCandidate] | None = None,
) -> Target:
    return Target(
        description=description,
        candidates=[role_name(role, name)] + (extra or []),
        fingerprint=make_fingerprint(role, name),
    )


def target_of(description: str, *candidates: TargetCandidate, role: str = "button", name: str = "Submit") -> Target:
    return Target(
        description=description,
        candidates=list(candidates),
        fingerprint=make_fingerprint(role, name),
    )


def make_artifact(**overrides) -> Artifact:
    base = dict(
        capability_id="parabank.test_capability",
        version=1,
        name="Test capability",
        description="A minimal but structurally complete artifact for tests.",
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url="http://localhost:8080/parabank/index.htm"),
        params=[
            ParamSpec(name="account_id", type="string", description="Source account", pattern=r"\d{5,6}"),
            ParamSpec(name="password", type="string", description="Login password", sensitive=True),
        ],
        outputs=[
            OutputSpec(
                name="balance",
                type="currency",
                description="Resulting balance",
                extract=make_target("the balance cell", role="cell", name="Balance"),
                transform="currency",
            )
        ],
        steps=[
            Step(
                id="s0",
                index=0,
                action=ActionType.NAVIGATE,
                value=ValueRef.of_literal("http://localhost:8080/parabank/index.htm"),
            ),
            Step(
                id="s1",
                index=1,
                action=ActionType.TYPE,
                target=make_target("the account field", role="textbox", name="Account"),
                value=ValueRef.of_param("account_id"),
            ),
            Step(
                id="s2",
                index=2,
                action=ActionType.CLICK,
                target=make_target(),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="landed on the activity page",
                    assertions=[Assertion(kind="url_matches", value=r"activity\.htm")],
                ),
            ),
        ],
        final_checkpoint=Checkpoint(
            description="account {{account_id}} is shown",
            assertions=[Assertion(kind="text_present", value="{{account_id}}")],
        ),
        known_outcomes=[
            BusinessOutcome(
                code="ACCOUNT_NOT_FOUND",
                description="The supplied account does not exist for this customer.",
                detect=[Assertion(kind="text_present", value="does not exist")],
            )
        ],
        provenance=Provenance(
            recorded_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            run_id="test-run",
            goal="test",
            model="test",
        ),
    )
    base.update(overrides)
    return Artifact(**base)


@pytest.fixture
def artifact() -> Artifact:
    return make_artifact()


# -- offline surface --------------------------------------------------------


@pytest.fixture(scope="session")
def fixture_site():
    from capability.fixture_server import FixtureServer

    with FixtureServer() as server:
        yield server


@pytest.fixture
def driver(tmp_path):
    from capability.drivers.web_playwright import WebPlaywrightDriver
    from capability.evidence.capture import EvidenceCapture

    d = WebPlaywrightDriver(
        headless=True,
        capture=EvidenceCapture(tmp_path / "evidence"),
        trace=False,
        default_timeout_ms=4_000,
        assertion_timeout_ms=1_500,
    ).start()
    try:
        yield d
    finally:
        d.close()


def login(driver, fixture_site) -> None:
    """Reach an authenticated state. The fixture gates its pages on a session."""
    driver.navigate(fixture_site.url("index.htm"))
    driver.act(driver.resolve(target_of("username", label_candidate("Username"))), ActionType.TYPE, "john")
    driver.act(driver.resolve(target_of("password", label_candidate("Password"))), ActionType.TYPE, "demo")
    driver.act(driver.resolve(target_of("log in", role_name("button", "Log In"))), ActionType.CLICK)


@pytest.fixture
def on_login(driver, fixture_site):
    driver.navigate(fixture_site.url("index.htm"))
    return driver


@pytest.fixture
def logged_in(driver, fixture_site):
    login(driver, fixture_site)
    return driver


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT
