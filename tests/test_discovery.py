"""Discovery: a model explores once, and a reusable capability comes out.

The decision model here is scripted rather than live. That is deliberate and it is
not a shortcut: it separates "is the loop correct" from "did the model choose well",
and only the first is this project's problem. A failure in this file is always a bug
in the graph, the recorder or the ladder -- never a bad day for a language model.

The test that carries the most weight is the last one: discover a capability, then
replay the artifact it produced, with the model gone.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from capability.discovery import Decision, ScriptedLLM, discover, suggest_capability_id
from capability.discovery.graph import _two_cycle
from capability.discovery.llm import LLMError, parse_decision
from capability.discovery.recorder import (
    Recorder,
    TraceEntry,
    candidates_for,
    derive_assertion,
    describe,
    _is_ephemeral_assertion,
    _is_value_name,
    _unique_name,
)
from capability.drivers.base import IndexedElement, Observation
from capability.schema.artifact import ActionType, RiskLevel, Strategy
from capability.schema.results import ReplayStatus

GOAL = "Log in and read the balance of account 13566"
PARAMS = {"username": "john", "password": "demo", "account_id": "13566"}


# -- the decision script ----------------------------------------------------


def index_of(rendered: str, role: str, name: str) -> int | None:
    """Find an element index the way the model would: by reading the screen."""
    match = re.search(rf'^\s*\[(\d+)\] {role} "{re.escape(name)}"', rendered, re.MULTILINE)
    return int(match.group(1)) if match else None


def account_activity_script(rendered: str, turn: int) -> Decision:
    """A competent operator's path through the fixture, expressed as decisions.

    Written against what is on screen rather than as a fixed index list, so that a
    change in perception ordering shows up as a real failure rather than silently
    clicking the wrong thing.
    """
    if (i := index_of(rendered, "textbox", "Username")) is not None and "Accounts Overview" not in rendered:
        if "value='john'" not in rendered:
            return Decision(
                action="type", element_index=i, value="john", param_name="username",
                expected_after="the Username field holds the member's login name",
                thought="Credentials always come from the caller, never from the recording.",
                confidence=0.95,
            )
        j = index_of(rendered, "textbox", "Password")
        if j is not None and "Log In" in rendered and turn == 1:
            return Decision(
                action="type", element_index=j, value="demo", param_name="password",
                expected_after="the Password field is filled", confidence=0.95,
            )
        k = index_of(rendered, "button", "Log In")
        return Decision(
            action="click", element_index=k,
            expected_after='the page shows "Accounts Overview"',
            thought="Submitting the login form. Reversible by logging out.",
            confidence=0.9,
        )

    if (i := index_of(rendered, "link", "13566")) is not None:
        return Decision(
            action="click", element_index=i, param_name="account_id",
            expected_after='the page shows "Account Details"',
            thought="The account number is the caller's argument, so it must be a parameter.",
            confidence=0.9,
        )

    if (
        (i := index_of(rendered, "cell", "$2,345.67")) is not None
        and "Account Details" in rendered
        and "read the $2,345.67 cell" not in rendered  # not already in the history block
    ):
        return Decision(
            action="read", element_index=i, param_name="balance",
            expected_after="the balance has been read", confidence=0.9,
        )

    return Decision(
        action="done", expected_after='the page shows "Account Details"',
        thought="The balance is on screen, which is what was asked for.", confidence=0.95,
    )


@pytest.fixture
def discovered(fixture_site, tmp_path):
    return discover(
        GOAL,
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(resolver=account_activity_script),
        params=PARAMS,
        capability_id="parabank.discovered_activity",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=10,
        trace=False,
        screenshots=False,
    )


# -- the loop ---------------------------------------------------------------


def test_discovery_produces_a_valid_artifact(discovered) -> None:
    assert discovered.status == "recorded", discovered.summary_line()
    assert discovered.artifact is not None
    assert discovered.artifact.capability_id == "parabank.discovered_activity"
    assert Path(discovered.artifact_path).exists()


def test_a_recording_is_never_self_approved(discovered) -> None:
    """A model recorded it. A human decides whether it may be used."""
    assert discovered.artifact.approval == "draft"


def test_provenance_says_where_the_capability_came_from(discovered) -> None:
    provenance = discovered.artifact.provenance
    assert provenance.goal == GOAL
    assert provenance.model == "scripted"
    assert provenance.run_id == discovered.run_id
    assert provenance.discovery_steps == len(discovered.artifact.steps)


def test_the_transcript_is_kept(discovered) -> None:
    transcript = Path(discovered.evidence_dir) / "llm_transcript.jsonl"
    lines = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert {line["role"] for line in lines} == {"user", "assistant"}

    prompts_sent = [line["content"] for line in lines if line["role"] == "user"]
    assert any("GOAL: Log in and read the balance of" in p for p in prompts_sent)

    # The transcript goes through the redactor like everything else on its way to
    # disk, so the account number in the goal's prose is scrubbed.
    assert any("[REDACTED:account_number]" in p for p in prompts_sent)

    # It is NOT scrubbed out of the element list, and that is a deliberate limit
    # rather than an oversight: the model has to be shown the link it is meant to
    # click, and a transcript reading `click [REDACTED]` cannot be debugged. What
    # the guarantee actually covers is credentials, which never appear at all.
    assert any('link "13566"' in p for p in prompts_sent)
    assert all("demo" not in p for p in prompts_sent), "the password, by contrast, is nowhere"


# -- what the recorder made of it -------------------------------------------


def test_values_from_the_goal_became_parameters(discovered) -> None:
    params = {p.name: p for p in discovered.artifact.params}
    assert set(params) == {"username", "password", "account_id"}
    assert params["password"].sensitive, "a credential must be marked sensitive without being told"
    assert not params["username"].sensitive


def test_the_clicked_account_number_became_a_parameter_in_the_target(discovered) -> None:
    """The hard case: the parameter is the link's text, not a typed value."""
    step = next(s for s in discovered.artifact.steps if s.id.endswith("account_id"))
    names = [c.name for c in step.target.candidates if c.name]
    assert "{{account_id}}" in names, f"expected a parameterised target name, got {names}"
    assert "13566" not in json.dumps(
        step.target.model_dump(mode="json")["candidates"]
    ), "the recorded account number must not survive as a literal"


def test_the_first_rung_is_the_portable_one(discovered) -> None:
    for step in discovered.artifact.steps:
        if step.target is None:
            continue
        first = step.target.candidates[0]
        assert first.strategy in (Strategy.ROLE_NAME, Strategy.LABEL), (
            f"step {step.id} leads with {first.strategy.value}, which is not portable"
        )
        assert first.confidence >= 0.7


def test_a_dom_path_appears_only_as_a_last_resort(discovered) -> None:
    for step in discovered.artifact.steps:
        if step.target is None:
            continue
        strategies = [c.strategy for c in step.target.candidates]
        if Strategy.DOM_PATH in strategies:
            assert strategies[-1] is Strategy.DOM_PATH, "a selector must be the last thing tried"
            assert step.target.candidates[-1].confidence <= 0.4


def test_no_coordinates_are_ever_recorded(discovered) -> None:
    payload = json.dumps(discovered.artifact.model_dump(mode="json"))
    assert "coordinates" not in payload


def test_checkpoints_were_verified_at_record_time(discovered) -> None:
    """Only expectations that were observably true got written down."""
    checkpoints = [s.checkpoint for s in discovered.artifact.steps if s.checkpoint]
    assert checkpoints, "the flow has verifiable moments and they should have been captured"
    values = [a.value for c in checkpoints for a in c.assertions]
    assert "Accounts Overview" in values
    assert "Account Details" in values
    assert not any("$" in v for v in values)
    assert not any("$" in a.value for a in discovered.artifact.final_checkpoint.assertions)


def test_a_read_became_a_typed_output(discovered) -> None:
    outputs = {o.name: o for o in discovered.artifact.outputs}
    assert "balance" in outputs
    assert outputs["balance"].type == "currency"
    assert outputs["balance"].transform == "currency"


def test_risk_was_assigned_from_the_policy_not_the_model(discovered) -> None:
    by_id = {s.id: s for s in discovered.artifact.steps}
    login = next(s for s in by_id.values() if "log_in" in s.id.lower())
    assert login.risk is RiskLevel.SAFE, "logging in is reversible and the policy says so"


def test_no_password_reaches_the_artifact_or_the_evidence(fixture_site, tmp_path) -> None:
    secret = "correct-horse-battery-staple"
    result = discover(
        GOAL,
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(
            resolver=lambda r, t: _swap_password(account_activity_script(r, t), secret)
        ),
        params={**PARAMS, "password": secret},
        capability_id="parabank.secret_check",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=10,
        trace=False,
        screenshots=False,
    )
    assert result.status == "recorded"
    for path in Path(result.evidence_dir).rglob("*"):
        if path.suffix in (".json", ".jsonl"):
            assert secret not in path.read_text(encoding="utf-8"), f"leaked into {path.name}"
    assert secret not in Path(result.artifact_path).read_text(encoding="utf-8")


def _swap_password(decision: Decision, secret: str) -> Decision:
    if decision.param_name == "password":
        return decision.model_copy(update={"value": secret})
    return decision


# -- the whole point --------------------------------------------------------


def test_a_discovered_artifact_replays_without_the_model(discovered, fixture_site, tmp_path) -> None:
    """Discovery ran once with a model. Replay runs forever without one."""
    from capability.replay.engine import replay

    result = replay(
        discovered.artifact,
        PARAMS,
        base_url=fixture_site.base_url,
        evidence_root=tmp_path / "replay-evidence",
        trace=False,
    )
    assert result.status is ReplayStatus.SUCCESS, result.summary_line()
    assert result.outputs["balance"] == 2345.67


def test_the_discovered_artifact_works_for_a_different_account(discovered, fixture_site, tmp_path) -> None:
    """The parameterisation claim, tested against an account never seen at record time."""
    from capability.replay.engine import replay

    result = replay(
        discovered.artifact,
        {**PARAMS, "account_id": "13788"},
        base_url=fixture_site.base_url,
        evidence_root=tmp_path / "replay-evidence",
        trace=False,
    )
    assert result.status is ReplayStatus.SUCCESS, result.summary_line()
    assert result.outputs["balance"] == 550.25


# -- loop control -----------------------------------------------------------


def test_a_model_that_goes_nowhere_is_stopped(fixture_site, tmp_path) -> None:
    """The same decision on the same screen is a loop, not deliberation."""
    result = discover(
        "spin forever",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(
            resolver=lambda r, t: Decision(
                action="wait_for", element_index=index_of(r, "button", "Log In"), expected_after=""
            )
        ),
        params={},
        capability_id="parabank.spinner",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=12,
        trace=False,
        screenshots=False,
        save=False,
    )
    assert result.status == "escalated"
    assert result.interventions, "being stuck is a reason to ask for help, not to crash"
    request = json.loads(Path(result.interventions[0]).read_text(encoding="utf-8"))
    assert request["reason"] == "stuck"
    assert request["session_ref"].startswith("http")


def test_reading_several_fields_is_not_mistaken_for_being_stuck(fixture_site, tmp_path) -> None:
    """Reading does not change the page. Three reads must not look like a loop.

    The fixture caught this: a screen-comparison stuck detector declares any
    multi-output capability stuck for doing exactly what it was asked to do.
    """
    wanted = ["Username", "Password", "Customer Login"]

    def script(rendered: str, turn: int) -> Decision:
        if turn < len(wanted):
            role = "heading" if wanted[turn] == "Customer Login" else "cell"
            return Decision(
                action="read", element_index=index_of(rendered, role, wanted[turn]),
                param_name=f"field_{turn}", expected_after="", confidence=0.9,
            )
        return Decision(action="done", expected_after='the page shows "Customer Login"')

    result = discover(
        "read three things off one page",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(resolver=script),
        params={},
        capability_id="parabank.three_reads",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=8,
        trace=False,
        screenshots=False,
        save=False,
    )
    assert result.status == "recorded", result.summary_line()
    assert len(result.artifact.outputs) == 3


def test_the_budget_is_enforced(fixture_site, tmp_path) -> None:
    result = discover(
        "keep typing",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(
            resolver=lambda r, r_turn: Decision(
                action="type",
                element_index=index_of(r, "textbox", "Username"),
                value=f"attempt-{r_turn}",
                expected_after="",
            )
        ),
        params={},
        capability_id="parabank.budget",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=3,
        trace=False,
        screenshots=False,
        save=False,
    )
    assert result.status == "budget_exhausted"
    assert result.steps_taken == 3


def test_an_invented_index_is_corrected_rather_than_executed(fixture_site, tmp_path) -> None:
    """The model must never act on an index that was not on the screen."""
    seen: list[str] = []

    def script(rendered: str, turn: int) -> Decision:
        seen.append(rendered)
        if turn == 0:
            return Decision(action="click", element_index=999, expected_after="something")
        return Decision(action="done", expected_after="nothing")

    result = discover(
        "click something that is not there",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(resolver=script),
        params={},
        capability_id="parabank.badindex",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=6,
        trace=False,
        screenshots=False,
        save=False,
    )
    assert "999 is not in the current ELEMENTS list" in seen[1]
    assert result.status in ("recorded", "gave_up", "failed")


def test_a_business_answer_is_recorded_as_a_recognisable_outcome(fixture_site, tmp_path) -> None:
    """What the model learned from giving up is worth keeping."""
    def script(rendered: str, turn: int) -> Decision:
        if (i := index_of(rendered, "textbox", "Username")) is not None and turn == 0:
            return Decision(action="type", element_index=i, value="john", param_name="username",
                            expected_after="filled")
        if (i := index_of(rendered, "button", "Log In")) is not None and turn == 1:
            return Decision(action="click", element_index=i, expected_after='the page shows "Accounts Overview"')
        return Decision(
            action="give_up",
            outcome_code="NO_SUCH_ACCOUNT",
            expected_after='the page shows "Accounts Overview"',
            thought="The account the caller asked about is not in this member's list.",
        )

    result = discover(
        "read account 99999999",
        fixture_site.url("index.htm"),
        llm=ScriptedLLM(resolver=script),
        params={},
        capability_id="parabank.outcome",
        evidence_root=tmp_path / "evidence",
        artifacts_dir=tmp_path / "artifacts",
        budget=6,
        trace=False,
        screenshots=False,
        save=False,
    )
    assert result.status == "gave_up"
    assert result.outcome_code == "NO_SUCH_ACCOUNT"


# -- unit-level pieces ------------------------------------------------------


def test_the_model_cannot_express_a_selector() -> None:
    """The decision schema has no field for one, which is the point."""
    decision = parse_decision('{"action": "click", "element_index": 3, "selector": "#login"}')
    assert not hasattr(decision, "selector")
    assert decision.element_index == 3


@pytest.mark.parametrize(
    "raw",
    [
        '{"action": "click", "element_index": 2}',
        '```json\n{"action": "click", "element_index": 2}\n```',
        'Sure! Here you go:\n{"action": "click", "element_index": 2}\nHope that helps.',
        # Trailing prose after an answer that starts at character zero. An earlier
        # version only trimmed when the reply did *not* begin with a brace, so this
        # shape -- the common one -- was the one it could not read.
        '{"action": "click", "element_index": 2}\nThat should do it.',
        # Reasoning models narrate, and the narration contains braces.
        'We want {the Log In button}, index 2.\n{"action": "click", "element_index": 2}',
        # ...and sometimes emit a second, speculative object after the real one.
        '{"action": "click", "element_index": 2}\n{"note": "or maybe index 3"}',
        # A brace inside a string value must not unbalance the scan.
        '{"action": "click", "element_index": 2, "thought": "the } button"}',
        # Groq (and others) send null for unused string fields.
        '{"action": "click", "element_index": 2, "expected_after": null}',
    ],
)
def test_decisions_survive_the_usual_packaging(raw) -> None:
    """Aborting a live browser session over a code fence is not a defensible failure."""
    assert parse_decision(raw).element_index == 2


def test_the_first_object_that_fits_the_schema_wins() -> None:
    """A model that narrates in JSON before answering is still answering."""
    raw = '{"scratch": "considering options"}\n{"action": "click", "element_index": 7}'
    assert parse_decision(raw).element_index == 7


def test_an_unreadable_reply_is_an_error_not_a_guess() -> None:
    with pytest.raises(LLMError):
        parse_decision("I think you should click the login button.")
    with pytest.raises(LLMError):
        parse_decision('{"action": "teleport"}')


def test_a_two_page_loop_is_stuck_even_when_no_action_repeats() -> None:
    """Overview, find-transactions, overview, find-transactions... is going nowhere.

    Consecutive-repeat detection misses it: each click is on a different screen, so
    the signature never repeats, and the run burns the budget instead of stopping.
    """
    a, b = "overview", "findtrans"
    assert not _two_cycle([a, b, a, b])
    assert _two_cycle([a, b, a, b, a, b])
    assert not _two_cycle([a, a, a, a, a, a]), "that's the other detector's job"
    assert _two_cycle(["login", a, b, a, b, a, b])
    assert not _two_cycle(["login", a, "other", b, a, b])


def test_dollar_amounts_are_values_not_names() -> None:
    assert _is_value_name("$2,345.67")
    assert _is_value_name("-$2300.00")
    assert _is_value_name("$-2300.00")
    assert not _is_value_name("13566")
    assert not _is_value_name("Username")
    """The live run read -$2300 twice, then died on 'output names must be unique'."""
    taken: set[str] = set()
    assert _unique_name("2300_00", taken) == "2300_00"
    assert _unique_name("2300_00", taken) == "2300_00_2"


def _overview_cell(index: int, name: str) -> tuple[IndexedElement, Observation]:
    cell = IndexedElement(index=index, role="cell", name=name, region="accountTable", tag="td")
    obs = Observation(
        location="https://parabank.parasoft.com/parabank/overview.htm",
        title="Accounts Overview",
        elements=[cell],
        text="Accounts Overview",
    )
    return cell, obs


def test_rereading_the_same_cell_is_one_output() -> None:
    """The model often reads a cell, then reads it again before saying done."""
    cell, obs = _overview_cell(44, "-$2300.00")
    recorder = Recorder(goal="read the first balance", run_id="t")
    for _ in range(2):
        recorder.record(
            TraceEntry(action=ActionType.READ, before=obs, after=obs, element=cell, read_value="-$2300.00")
        )
    artifact = recorder.build(
        capability_id="parabank.log_as_john_read",
        name="read",
        description="read",
        entry_url="https://parabank.parasoft.com/parabank/index.htm",
    )
    assert [o.name for o in artifact.outputs] == ["balance"]


def test_two_cells_that_slug_the_same_still_record() -> None:
    recorder = Recorder(goal="read two balances", run_id="t")
    for index, raw in ((44, "-$2300.00"), (48, "$-2300.00")):
        cell, obs = _overview_cell(index, raw)
        recorder.record(
            TraceEntry(action=ActionType.READ, before=obs, after=obs, element=cell, read_value=raw)
        )
    artifact = recorder.build(
        capability_id="parabank.log_as_john_read",
        name="read",
        description="read",
        entry_url="https://parabank.parasoft.com/parabank/index.htm",
    )
    names = [o.name for o in artifact.outputs]
    assert names[0] == "balance"
    assert len(names) == 2
    assert len(set(names)) == 2


def test_capability_ids_are_suggested_not_invented() -> None:
    assert suggest_capability_id(
        "Open a new checking account", "http://localhost:8080/parabank/index.htm"
    ) == "parabank.open_new_checking_account"
    assert suggest_capability_id("read the balance", "https://bank.example/app/") == "app.read_balance"


def test_an_expectation_is_only_recorded_if_it_held(fixture_site, driver) -> None:
    driver.navigate(fixture_site.url("index.htm"))
    before = driver.perceive()

    assert derive_assertion('the page shows "Customer Login"', before).value == "Customer Login"
    assert derive_assertion("the flying spaghetti monster appears", before, before) is None


def test_a_dollar_amount_is_not_recorded_as_a_checkpoint(fixture_site, driver) -> None:
    """The amount in a cell is an output, not a post-condition.

    Discovery used to harvest "-$2350.00" from the model's expected_after because
    it was on screen that day. Replay then failed as soon as the sandbox moved.
    """
    driver.navigate(fixture_site.url("overview.htm?username=john&password=demo"))
    after = driver.perceive()
    assertion = derive_assertion(
        "cell with text '-$2,345.67' is visible in the Balance column",
        after,
        after,
    )
    assert assertion is None or not _is_ephemeral_assertion(assertion.value)
    kept = derive_assertion('the page shows "Accounts Overview"', after)
    assert kept is not None and kept.value == "Accounts Overview"


def test_an_ambiguous_element_gets_a_ladder_that_still_identifies_it(fixture_site, driver) -> None:
    """Two cells read $2,345.67. The recorded ladder must still find exactly one.

    Checked by resolving through the ladder rather than by inspecting its fields:
    what matters is that it locates one element, not that it looks narrowed.
    """
    from capability.schema.artifact import Target
    from capability.discovery.recorder import fingerprint_for

    driver.navigate(fixture_site.url("overview.htm?username=john&password=demo"))
    observation = driver.perceive()
    duplicates = [e for e in observation.elements if e.name == "$2,345.67" and e.role == "cell"]
    assert len(duplicates) >= 2, "the fixture is supposed to be ambiguous here"

    for element in duplicates:
        ladder = candidates_for(element, observation)
        assert ladder, "an ambiguous element still deserves a ladder"
        resolved = driver.resolve(
            Target(
                description=describe(element),
                candidates=ladder,
                fingerprint=fingerprint_for(element),
            )
        )
        assert resolved is not None, "a recorded ladder that cannot resolve is not worth recording"
        assert not any(
            (c.name or "").startswith("$") for c in ladder if c.strategy is Strategy.ROLE_NAME
        ), "a dollar amount is a value, not a locator"


def test_overview_balance_is_located_by_column_not_amount(fixture_site, driver) -> None:
    """'First account balance' must survive the amount changing overnight."""
    from capability.schema.artifact import Target
    from capability.discovery.recorder import fingerprint_for

    driver.navigate(fixture_site.url("overview.htm?username=john&password=demo"))
    observation = driver.perceive()
    cell = next(
        e
        for e in observation.elements
        if e.role == "cell" and e.column and e.column.startswith("Balance") and e.row_index == 0
    )
    assert cell.name == "$2,345.67"
    ladder = candidates_for(cell, observation)
    assert ladder[0].strategy is Strategy.STRUCTURAL
    assert ladder[0].anchor is not None
    assert ladder[0].anchor.kind == "row_where"
    assert "Balance" in (ladder[0].anchor.column or "")
    assert ladder[0].nth == 0
    assert not any(c.name == "$2,345.67" for c in ladder)

    driver.page.evaluate(
        """() => {
          const row = document.querySelector('#accountTable tbody tr');
          row.children[1].textContent = '$9,999.99';
        }"""
    )
    driver.invalidate_perception()
    resolved = driver.resolve(
        Target(description=describe(cell), candidates=ladder, fingerprint=fingerprint_for(cell))
    )
    assert driver.read(resolved) == "$9,999.99"
