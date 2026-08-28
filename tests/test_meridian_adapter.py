"""Offline tests for the MERIDIAN adapter: schema context, role gate, fallback, MCP tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from capability.adapters.meridian.role import RoleGate, role_of
from capability.adapters.meridian.record import all_artifacts, check_member_balance
from capability.chatbot.fallback import route
from capability.drivers.base import ActionRequest
from capability.errors import RiskBlocked
from capability.mcp.tools import catalog, input_schema, tool_name
from capability.schema.artifact import ActionType, ValueRef
from capability.store import load_artifact


ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "meridian"


def test_role_of_maps_operator_ids() -> None:
    assert role_of({"operator_id": "teller1"}) == "teller"
    assert role_of({"operator_id": "super1"}) == "supervisor"
    assert role_of({"operator_id": "teller1", "operator_role": "supervisor"}) == "supervisor"


def test_role_gate_blocks_teller_place_hold_before_the_click() -> None:
    gate = RoleGate.load("teller")
    with pytest.raises(RiskBlocked, match="Supervisor override required"):
        gate.check(
            ActionRequest(
                action=ActionType.CLICK,
                location="https://web-sample.interface-hiring.com/members/101555/hold",
                target_description="the Continue button on the place-hold form",
            )
        )


def test_role_gate_allows_supervisor_place_hold() -> None:
    gate = RoleGate.load("supervisor")
    gate.check(
        ActionRequest(
            action=ActionType.CLICK,
            location="https://web-sample.interface-hiring.com/members/101555/hold",
            target_description="the Continue button on the place-hold form",
        )
    )


def test_fallback_maps_rehearsed_lines() -> None:
    balance = route("check the balance for member 100234")
    assert balance is not None
    assert balance.tool == "meridian_check_member_balance"
    assert balance.arguments["member_number"] == "100234"

    missing = route("check the balance for member 999999")
    assert missing is not None
    assert missing.arguments["member_number"] == "999999"

    xfer = route("transfer 1 from 100987-S0001 to 100987-MMKT-3 for 100987")
    assert xfer is not None
    assert xfer.tool == "meridian_transfer_funds"
    assert xfer.arguments["amount"] == "1"

    hold = route("place a hold on 101555")
    assert hold is not None
    assert hold.tool == "meridian_place_account_hold"
    assert hold.arguments["operator_id"] == "teller1"

    super_hold = route("as super1 place a hold on 101555")
    assert super_hold is not None
    assert super_hold.arguments["operator_id"] == "super1"

    opened = route("open a new share for 102777")
    assert opened is not None
    assert opened.tool == "meridian_open_new_share"
    assert opened.arguments["member_number"] == "102777"
    assert opened.arguments["share_type"] == "MMKT"

    inquiry = route("find member by last name Johnson")
    assert inquiry is not None
    assert inquiry.tool == "meridian_member_inquiry"
    assert inquiry.arguments["last_name"] == "Johnson"

    updated = route("update info for member 103001")
    assert updated is not None
    assert updated.tool == "meridian_update_member_info"
    assert updated.arguments["member_number"] == "103001"
    assert "email" in updated.arguments

    gmail_update = route(
        "helloname@gmail.com is the mail. phone is +1 213 2568945 member number is 234567"
    )
    assert gmail_update is not None
    assert gmail_update.tool == "meridian_update_member_info"
    assert gmail_update.arguments["member_number"] == "234567"
    assert gmail_update.arguments["email"] == "helloname@gmail.com"
    assert gmail_update.arguments["phone"] == "213-256-8945"


def test_written_artifacts_validate_and_expose_mcp_tools() -> None:
    files = sorted(ARTIFACTS.glob("meridian.*.json"))
    assert len(files) >= 3
    loaded = [load_artifact(p) for p in files]
    names = {tool_name(a.capability_id) for a in loaded}
    assert "meridian_check_member_balance" in names
    assert "meridian_transfer_funds" in names
    assert "meridian_place_account_hold" in names
    assert "meridian_open_new_share" in names
    assert "meridian_member_inquiry" in names
    assert "meridian_update_member_info" in names
    tools = catalog(loaded)
    balance = next(t for t in tools if t["name"] == "meridian_check_member_balance")
    assert "member_number" in balance["inputSchema"]["properties"]
    assert "password" in balance["inputSchema"]["properties"]


def test_transfer_artifact_reads_token_into_context_instead_of_freezing_it() -> None:
    artifact = next(a for a in all_artifacts() if a.capability_id.endswith("transfer_funds"))
    read = next(s for s in artifact.steps if s.id == "txn_token")
    fill = next(s for s in artifact.steps if s.id == "fill_txn_token")
    assert read.action is ActionType.READ
    assert fill.value == ValueRef.of_context("txn_token")
    dumped = artifact.model_dump(mode="json")
    assert "bdb7504b" not in str(dumped)
    assert "_token" in str(dumped)


def test_update_artifact_reads_token_then_saves() -> None:
    artifact = next(a for a in all_artifacts() if a.capability_id.endswith("update_member_info"))
    fill = next(s for s in artifact.steps if s.id == "fill_txn_token")
    save = next(s for s in artifact.steps if s.id == "save_changes")
    assert fill.value == ValueRef.of_context("txn_token")
    assert save.risk.value == "risky"
    codes = {o.code for o in artifact.known_outcomes}
    assert "VALIDATION_REJECTED" in codes


def test_inquiry_searches_by_last_name_not_member_number() -> None:
    artifact = next(a for a in all_artifacts() if a.capability_id.endswith("member_inquiry"))
    by = next(s for s in artifact.steps if s.id == "select_search_by")
    assert by.action is ActionType.SELECT
    assert by.value.kind == "literal"
    assert by.value.literal == "Last Name"
    assert any(p.name == "last_name" for p in artifact.params)


def test_inquiry_checkpoint_does_not_match_chrome_nav() -> None:
    """'MEMBER INQUIRY' is on every signed-on page as the nav link."""
    artifact = check_member_balance()
    step = next(s for s in artifact.steps if s.id == "open_inquiry")
    values = [a.value for a in step.checkpoint.assertions]
    assert "MEMBER INQUIRY / SELECTION" in values
    assert "Search by:" in values
    assert "MEMBER INQUIRY" not in values


def test_mcp_input_schema_does_not_leak_selectors() -> None:
    schema = input_schema(check_member_balance())
    blob = str(schema)
    assert "input[name" not in blob
    assert "dom_path" not in blob
    assert "txn_token" not in blob


def test_chat_turn_unmapped_does_not_open_a_browser() -> None:
    from capability.chatbot.client import turn

    hello = turn("hello", prefer_fallback=True)
    assert hello["invoked"] is False
    assert hello["tool"] is None
    assert "check a member" in hello["reply"].lower() or "balance" in hello["reply"].lower()

    help_ = turn("what else can you do", prefer_fallback=True)
    assert help_["reason"] == "help"
    assert help_["invoked"] is False
    assert "place an account hold" in help_["reply"]
    assert "last name" in help_["reply"]
    assert "update a member" in help_["reply"]

    refuse = turn("open system settings", prefer_fallback=True)
    assert refuse["reason"] == "refuse"
    assert refuse["invoked"] is False
    assert refuse["reply"].startswith("No")

    unknown = turn("please email this to my gmail", prefer_fallback=True)
    assert unknown["invoked"] is False
    assert unknown["tool"] is None

    from capability.chatbot.talk import intent as chat_intent

    contact = chat_intent(
        "helloname@gmail.com is the mail. phone is +1 213 2568945 member number is 234567"
    )
    assert contact is None


def test_groq_asking_for_address_still_runs_the_update(monkeypatch) -> None:
    import capability.chatbot.client as client
    from capability.schema.results import ReplayResult, ReplayStatus

    monkeypatch.delenv("MERIDIAN_FALLBACK", raising=False)
    monkeypatch.setattr(
        client,
        "_model_decide",
        lambda text, tools: {
            "kind": "talk",
            "reply": "Sure thing! I just need the mailing address.",
        },
    )
    monkeypatch.setattr(client, "_model_narrate", lambda *a, **k: None)
    seen: dict = {}

    def fake_invoke(name, arguments, **kwargs):
        seen["name"] = name
        seen["arguments"] = dict(arguments)
        return ReplayResult(
            status=ReplayStatus.SUCCESS,
            capability_id="meridian.update_member_info",
            version=1,
            run_id="update-defaults",
            evidence_dir="evidence/x",
        )

    monkeypatch.setattr(client, "invoke", fake_invoke)
    out = client.turn(
        "update info for member 103001, email helloname@gmail.com, phone 213-256-8945",
        prefer_fallback=False,
    )
    assert out["invoked"] is True
    assert seen["name"] == "meridian_update_member_info"
    assert seen["arguments"]["member_number"] == "103001"
    assert seen["arguments"]["email"] == "helloname@gmail.com"
    assert seen["arguments"]["phone"] == "213-256-8945"
    assert seen["arguments"]["address"]
    import capability.chatbot.client as client

    monkeypatch.delenv("MERIDIAN_FALLBACK", raising=False)
    monkeypatch.setattr(
        client,
        "_model_decide",
        lambda text, tools: {"kind": "talk", "reply": "Hey — Groq answering."},
    )
    hello = client.turn("hello", prefer_fallback=False)
    assert hello["invoked"] is False
    assert hello["reason"] == "model"
    assert "Groq" in hello["reply"]


def test_dashboard_page_includes_chat_composer() -> None:
    from capability.dashboard.app import _page

    html = _page().decode("utf-8")
    assert 'id="send"' in html
    assert "/api/chat" in html
    assert "meridian_check_member_balance" in html
    assert 'data-tab="runs"' in html
    assert 'id="headed"' in html
    assert 'id="confirm"' in html
    assert 'id="resume"' in html


def test_headed_invoke_asks_replay_to_keep_the_browser(monkeypatch) -> None:
    import importlib

    from capability.schema.results import ReplayResult, ReplayStatus

    invoke_mod = importlib.import_module("capability.mcp.invoke")

    seen: dict = {}

    def fake_replay(artifact, params, **kwargs):
        seen.update(kwargs)
        return ReplayResult(
            status=ReplayStatus.ESCALATED,
            capability_id=artifact.capability_id,
            version=artifact.version,
            run_id="keep-browser",
            evidence_dir="evidence/x",
        )

    monkeypatch.setattr(invoke_mod, "replay", fake_replay)
    monkeypatch.setattr(invoke_mod, "record_run", lambda result: None)

    invoke_mod.invoke("meridian_place_account_hold", {}, headed=True, safety=False)
    assert seen.get("keep_browser") is True
    assert seen.get("headless") is False


def test_select_matches_share_id_when_option_label_includes_balance(driver) -> None:
    """MERIDIAN options are 'id - product ($balance)'; the param is just the id."""
    from tests.conftest import role_name, target_of

    driver.page.set_content(
        """
        <label for="from">From Share</label>
        <select id="from" name="from">
          <option value="100987-S0001 - Regular Shares ($14.00)">
            100987-S0001 - Regular Shares ($14.00)
          </option>
          <option value="100987-MMKT-3 - Money Market ($200.00)">
            100987-MMKT-3 - Money Market ($200.00)
          </option>
        </select>
        """
    )
    driver.invalidate_perception()
    el = driver.resolve(
        target_of(
            "the From Share dropdown",
            role_name("combobox", "From Share"),
            role="combobox",
            name="From Share",
        )
    )
    driver.act(el, ActionType.SELECT, "100987-MMKT-3")
    chosen = driver.page.locator("select").evaluate("el => el.value")
    assert "100987-MMKT-3" in chosen


def test_dashboard_escalator_resume_unblocks() -> None:
    import threading
    import time

    from capability.dashboard.handoff import DashboardEscalator
    from capability.schema.control import InterventionRequest

    esc = DashboardEscalator()
    req = InterventionRequest(
        run_id="t",
        capability_id="meridian.transfer_funds",
        goal="transfer",
        step_index=17,
        step_description="click Post Transfer",
        reason="risky_action",
        observed_state="https://example.test/transfer",
        session_ref="http://127.0.0.1:9",
    )
    got: list[tuple[bool, str]] = []

    def worker() -> None:
        got.append(esc.hold(req, None))

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.time() + 3
    while not esc.snapshot().get("waiting") and time.time() < deadline:
        time.sleep(0.01)
    assert esc.snapshot()["waiting"] is True
    assert esc.resolve(True, "amount looks right")
    thread.join(3)
    assert got == [(True, "amount looks right")]

