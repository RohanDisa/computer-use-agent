"""Guardrails. Mostly fast, policy-level tests, plus the ones that need a browser.

The tests that matter most here are the negative ones: that the allowlist denies by
default, that a redirect cannot slip past a check that only ran on ``navigate``, and
that a page nobody wrote a risk rule for is treated as dangerous rather than fine.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from capability.errors import AllowlistDenied, RiskBlocked
from capability.drivers.base import ActionRequest
from capability.safety import Allowlist, Redactor, RiskGate, RiskPolicy
from capability.schema.artifact import ActionType, RiskLevel

CONFIG = Path(__file__).resolve().parents[1] / "config"


@pytest.fixture(scope="session")
def allowlist() -> Allowlist:
    return Allowlist.load(CONFIG / "allowlist.yaml")


@pytest.fixture(scope="session")
def policy() -> RiskPolicy:
    return RiskPolicy.load(CONFIG / "risk_policy.yaml")


@pytest.fixture
def redactor() -> Redactor:
    return Redactor.load(CONFIG / "redaction.yaml")


def request_for(action: ActionType, *, url: str = "", location: str = "", target: str = "") -> ActionRequest:
    return ActionRequest(action=action, location=location or url, url=url or None, target_description=target)


# -- allowlist --------------------------------------------------------------


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("http://localhost:8080/parabank/index.htm", True),
        ("http://localhost:8080/parabank/activity.htm?id=13566", True),
        # live ParaBank encodes the session in the path; that is still login.htm
        ("https://parabank.parasoft.com/parabank/login.htm;jsessionid=ABC123", True),
        ("https://parabank.parasoft.com/parabank/style.css;JSESSIONID=ABC123", True),
        ("https://parabank.parasoft.com/parabank/images/logo.gif;JSESSIONID=ABC123", True),
        ("https://parabank.parasoft.com/parabank/webjars/jquery/4.0.0/jquery.min.js;JSESSIONID=ABC", True),
        ("https://parabank.parasoft.com/parabank/services_proxy/bank/customers/36077/accounts", True),
        ("https://parabank.parasoft.com/parabank/services_proxy/bank/accounts/13566", True),
        ("https://parabank.parasoft.com/parabank/services_proxy/bank/createAccount", True),
        ("https://parabank.parasoft.com/parabank/services_proxy/bank/transfer", True),
        ("http://localhost:8080/parabank/register.htm", True),
        ("http://localhost:8080/parabank/wiretransfer.htm", True),
        # denied paths stay denied even with a session suffix
        ("https://parabank.parasoft.com/parabank/admin.htm;jsessionid=ABC123", False),
        # denied paths win over the prefix allow
        ("http://localhost:8080/parabank/admin.htm", False),
        ("http://localhost:8080/parabank/db.htm", False),
        # listed origin, outside the app
        ("http://localhost:8080/", False),
        # unlisted origin
        ("http://evil.example/parabank/index.htm", False),
        # right host, wrong port
        ("http://localhost:9999/parabank/index.htm", False),
        # right host and port, wrong scheme
        ("https://localhost:8080/parabank/index.htm", False),
    ],
)
def test_the_allowlist_fails_closed(allowlist, url, allowed) -> None:
    assert bool(allowlist.check_url(url)) is allowed


def test_a_denial_says_which_part_of_the_policy_refused(allowlist) -> None:
    assert "not on the allowlist" in allowlist.check_url("http://evil.example/parabank/index.htm").reason
    assert "explicitly denied" in allowlist.check_url("http://localhost:8080/parabank/admin.htm").reason
    assert "matches no allowed pattern" in allowlist.check_url("http://localhost:8080/nope.htm").reason


def test_a_blank_tab_is_not_a_policy_violation(allowlist) -> None:
    """Every browser starts at about:blank. Denying it would mean never starting."""
    assert allowlist.permits("about:blank")
    assert allowlist.permits("")


def test_action_types_are_allowlisted_too(allowlist) -> None:
    assert bool(allowlist.check_action("click"))
    assert not bool(allowlist.check_action("upload_file"))


def test_the_gate_raises_on_a_denied_url(allowlist) -> None:
    allowlist.check(request_for(ActionType.NAVIGATE, url="http://localhost:8080/parabank/index.htm"))
    with pytest.raises(AllowlistDenied) as exc:
        allowlist.check(request_for(ActionType.NAVIGATE, url="http://localhost:8080/parabank/admin.htm"))
    assert "admin.htm" in str(exc.value)


def test_widening_adds_one_origin_and_relaxes_nothing_else(allowlist) -> None:
    widened = allowlist.widen("http://127.0.0.1:54321", "offline fixture")

    assert widened.permits("http://127.0.0.1:54321/parabank/index.htm")
    assert not allowlist.permits("http://127.0.0.1:54321/parabank/index.htm"), "the original is unchanged"
    # The deny list and the path rules still apply on the widened origin.
    assert not widened.permits("http://127.0.0.1:54321/parabank/admin.htm")
    assert not widened.permits("http://127.0.0.1:54321/etc/passwd")
    assert not widened.permits("http://evil.example/parabank/index.htm")
    assert "offline fixture" in widened.notes[0]


def test_a_jsessionid_in_the_path_is_not_a_different_page(allowlist) -> None:
    """Tomcat puts the cookie in the URL. The allowlist must still recognise the page.

    Matching the raw path is how a permitted login becomes chrome-error:// after the
    submit, with CSS and images blocked on the way in. The suffix is session plumbing.
    """
    clean = "https://parabank.parasoft.com/parabank/login.htm"
    dirty = "https://parabank.parasoft.com/parabank/login.htm;jsessionid=33A50D56D67317FD"
    assert allowlist.permits(clean)
    assert allowlist.permits(dirty)
    assert not allowlist.permits(
        "https://parabank.parasoft.com/parabank/admin.htm;jsessionid=33A50D56D67317FD"
    )


def test_the_route_guard_answers_the_same_question_as_the_gate(allowlist) -> None:
    guard = allowlist.route_guard()
    assert guard("http://localhost:8080/parabank/index.htm", "document") is None
    assert guard("http://localhost:8080/parabank/admin.htm", "document") is not None
    assert guard(
        "https://parabank.parasoft.com/parabank/login.htm;jsessionid=ABC", "document"
    ) is None


# -- risk policy ------------------------------------------------------------


@pytest.mark.parametrize(
    "action,url,target,expected",
    [
        ("click", "/parabank/transfer.htm", "Transfer", RiskLevel.RISKY),
        ("click", "/parabank/openaccount.htm", "Open New Account", RiskLevel.RISKY),
        ("click", "/parabank/billpay.htm", "Send Payment", RiskLevel.RISKY),
        ("click", "/parabank/index.htm", "Log In", RiskLevel.SAFE),
        ("click", "/parabank/findtrans.htm", "Find Transactions", RiskLevel.SAFE),
        ("type", "/parabank/transfer.htm", "Amount", RiskLevel.SAFE),
        ("read", "/parabank/transfer.htm", "Balance", RiskLevel.SAFE),
        ("navigate", "/parabank/overview.htm", "", RiskLevel.SAFE),
    ],
)
def test_risk_classification(policy, action, url, target, expected) -> None:
    assert policy.classify(action, url, target).level is expected


def test_an_unrecognised_submit_is_assumed_irreversible(policy) -> None:
    """The dangerous case is the page nobody wrote a rule for."""
    decision = policy.classify("click", "/parabank/somethingnew.htm", "Confirm Withdrawal")
    assert decision.level is RiskLevel.RISKY
    assert decision.rule_id == "default_submit"
    assert "assumed irreversible" in decision.reason


def test_an_unrecognised_ordinary_click_is_not_treated_as_a_submit(policy) -> None:
    decision = policy.classify("click", "/parabank/somethingnew.htm", "Next Page")
    assert decision.level is RiskLevel.SAFE
    assert decision.rule_id == "default"


def test_typing_is_safe_even_on_a_dangerous_page(policy) -> None:
    """The submit that follows carries the risk, not the keystrokes."""
    assert policy.classify("type", "/parabank/transfer.htm", "Amount").level is RiskLevel.SAFE


def test_the_gate_blocks_a_risky_action_only_when_unattended(policy) -> None:
    request = request_for(ActionType.CLICK, url="http://localhost:8080/parabank/transfer.htm", target="Transfer")

    RiskGate(policy, mode="attended").check(request)  # permitted, a human is watching

    with pytest.raises(RiskBlocked) as exc:
        RiskGate(policy, mode="unattended").check(request)
    assert "Irreversible" in str(exc.value) or "irreversible" in str(exc.value)


def test_the_gate_reports_every_decision_not_just_the_blocks(policy) -> None:
    seen = []
    gate = RiskGate(policy, mode="attended", on_decision=lambda r, d: seen.append(d.level))
    gate.check(request_for(ActionType.READ, url="http://localhost:8080/parabank/overview.htm"))
    gate.check(request_for(ActionType.CLICK, url="http://localhost:8080/parabank/transfer.htm", target="Transfer"))
    assert seen == [RiskLevel.SAFE, RiskLevel.RISKY]


# -- redaction --------------------------------------------------------------


def test_a_declared_secret_is_removed_wherever_it_appears(redactor) -> None:
    redactor.register_secret("hunter2swordfish", "password")
    text = "login failed for hunter2swordfish at /login?p=hunter2swordfish"
    scrubbed = redactor.text(text)
    assert "hunter2swordfish" not in scrubbed
    assert scrubbed.count("[REDACTED:password]") == 2


def test_a_short_secret_is_redacted_without_corrupting_the_log(redactor) -> None:
    """A four-character password is still a password. ``democracy`` is still a word."""
    redactor.register_secret("demo", "password")
    assert redactor.text("logged in as demo") == "logged in as [REDACTED:password]"
    assert redactor.text("a democracy of one") == "a democracy of one"
    assert redactor.scrub({"password": "demo"}) == {"password": "[REDACTED:password]"}


@pytest.mark.parametrize(
    "raw,gone",
    [
        ("SSN 123-45-6789 on file", "123-45-6789"),
        ("card 4111 1111 1111 1111", "4111 1111 1111 1111"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
        ("Cookie: JSESSIONID=A1B2C3D4E5", "A1B2C3D4E5"),
        ("write to alice@example.com", "alice@example.com"),
    ],
)
def test_patterns_catch_what_was_never_declared(redactor, raw, gone) -> None:
    assert gone not in redactor.text(raw)


def test_urls_keep_their_path_and_lose_their_identifiers(redactor) -> None:
    scrubbed = redactor.url("http://localhost:8080/parabank/activity.htm?id=13566&sort=date")
    assert "/parabank/activity.htm" in scrubbed, "the path is the diagnostic value"
    assert "13566" not in scrubbed
    assert "sort=date" in scrubbed, "only denylisted parameters are touched"


def test_prose_that_merely_mentions_a_url_survives_intact(redactor) -> None:
    """Regression: a prompt containing a URL is not itself a URL.

    Treating it as one handed the whole transcript to a URL parser, which parsed
    ``GOAL:`` as a scheme and reassembled the text as a query string. Nothing
    raised; the evidence was just silently wrong.
    """
    prose = (
        "GOAL: read the balance\n\n"
        "CURRENT SCREEN:\nLOCATION: http://localhost:8080/parabank/overview.htm?id=13566\n"
        "  [3] link \"13566\" in='accountTable'\n"
    )
    out = redactor.text(prose)
    assert out.startswith("GOAL: read the balance")
    assert out.count("\n") == prose.count("\n"), "line structure must survive redaction"
    assert "[3] link" in out


def test_scrub_walks_nested_structures(redactor) -> None:
    redactor.register_secret("s3cr3t-value-here", "password")
    payload = {
        "params": {"password": "s3cr3t-value-here", "username": "john"},
        "events": [{"url": "http://localhost:8080/parabank/activity.htm?accountId=13566"}],
        "attrs": {"id": "type", "value": "13566", "href": "/x"},
    }
    out = redactor.scrub(payload)

    assert out["params"]["password"] == "[REDACTED:password]"
    assert out["params"]["username"] == "john", "over-redaction destroys the log's usefulness"
    assert "13566" not in out["events"][0]["url"]
    assert "value" not in out["attrs"] and "href" not in out["attrs"], "denylisted attributes are dropped"
    assert out["attrs"]["id"] == "type"


def test_a_disabled_redactor_is_available_for_tests_that_need_raw_content() -> None:
    assert Redactor.disabled().scrub({"password": "demo"}) == {"password": "[REDACTED:password]"}, (
        "structural rules still apply -- 'disabled' means no config patterns, not no safety"
    )


# -- enforcement against a live driver --------------------------------------


def test_a_denied_navigation_is_refused_by_the_driver(fixture_site, tmp_path) -> None:
    """The gate is on the driver, so nothing above it can route around the policy."""
    from capability.drivers.web_playwright import WebPlaywrightDriver
    from capability.evidence.capture import EvidenceCapture

    allowlist = Allowlist.load(CONFIG / "allowlist.yaml").widen(fixture_site.base_url, "test")
    driver = WebPlaywrightDriver(
        headless=True, capture=EvidenceCapture(tmp_path), gates=[allowlist], trace=False
    ).start()
    try:
        driver.navigate(fixture_site.url("index.htm"))
        with pytest.raises(AllowlistDenied):
            driver.navigate(fixture_site.url("admin.htm"))
    finally:
        driver.close()


def test_the_route_guard_catches_what_the_gate_cannot_see(fixture_site, tmp_path) -> None:
    """A link click is not a `navigate` call, so only the network-layer guard sees it.

    This is the whole reason the policy is installed twice.
    """
    from capability.drivers.web_playwright import WebPlaywrightDriver
    from capability.evidence.capture import EvidenceCapture
    from capability.safety import BlockLog

    allowlist = Allowlist.load(CONFIG / "allowlist.yaml").widen(fixture_site.base_url, "test")
    blocks = BlockLog()
    driver = WebPlaywrightDriver(
        headless=True, capture=EvidenceCapture(tmp_path), gates=[allowlist], trace=False
    ).start()
    try:
        driver.add_route_guard(blocks.guard_for(allowlist))
        driver.navigate(fixture_site.url("index.htm"))
        driver.page.evaluate("() => { location.href = 'admin.htm'; }")
        driver.page.wait_for_timeout(500)

        assert blocks.blocked, "a script-initiated navigation must not escape the policy"
        assert "admin.htm" in blocks.blocked[0][0]
        assert "explicitly denied" in blocks.blocked[0][1]
    finally:
        driver.close()


def test_a_real_run_writes_no_password_to_disk(fixture_site, tmp_path) -> None:
    """The end-to-end version of the claim: grep the evidence directory."""
    from capability.replay.engine import replay
    from capability.store import load_artifact

    artifact = load_artifact(Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "parabank.read_account_activity.v1.json")
    secret = "correct-horse-battery"

    result = replay(
        artifact,
        {"username": "john", "password": secret, "account_id": "13566"},
        base_url=fixture_site.base_url,
        evidence_root=tmp_path / "evidence",
        trace=False,
    )

    written = [p for p in Path(result.evidence_dir).rglob("*") if p.suffix in (".json", ".jsonl", ".txt")]
    assert written, "there should be something to check"
    for path in written:
        assert secret not in path.read_text(encoding="utf-8"), f"password leaked into {path.name}"

    log = (Path(result.evidence_dir) / "run.jsonl").read_text(encoding="utf-8")
    assert "[REDACTED:password]" in log, "and it should be visible that something was removed"


def test_the_run_header_states_the_policy_in_force(fixture_site, tmp_path) -> None:
    from capability.replay.engine import replay
    from capability.store import load_artifact

    artifact = load_artifact(Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "parabank.read_account_activity.v1.json")
    result = replay(
        artifact,
        {"username": "john", "password": "demo", "account_id": "13566"},
        base_url=fixture_site.base_url,
        evidence_root=tmp_path / "evidence",
        trace=False,
    )

    header = json.loads((Path(result.evidence_dir) / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert header["kind"] == "run_start"
    assert "origin(s)" in header["policy"]["allowlist"]
    assert header["policy"]["widened"], "a widened allowlist must say so, in the header"
    assert header["policy"]["redaction"] == "on"
