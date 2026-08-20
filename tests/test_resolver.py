"""The candidate ladder, against a real browser and the offline fixture site.

These are the tests that decide whether the portability claim is true. They run
against markup copied from a legacy banking app -- table-based forms, no
``<label for>``, submit buttons whose text lives in a value attribute -- because
that is where an accessibility-first strategy either works or quietly does not.
"""

from __future__ import annotations

import pytest

from capability.errors import AmbiguousTargetError, TargetResolutionError
from capability.schema.artifact import ActionType, Strategy, Target, TargetCandidate

from conftest import label_candidate, make_fingerprint, role_name, target_of


# -- perception -------------------------------------------------------------


def test_perceives_a_table_based_form_the_way_a_person_reads_it(on_login) -> None:
    """No <label for> anywhere on this page, yet the fields must still be named."""
    obs = on_login.perceive()
    fields = {e.name: e for e in obs.elements if e.role == "textbox"}
    assert "Username" in fields
    assert fields["Username"].label == "Username"
    assert fields["Username"].region == "loginForm"

    buttons = [e.name for e in obs.elements if e.role == "button"]
    assert "Log In" in buttons, "a submit input's value must become its accessible name"


def test_a_name_read_off_the_page_is_marked_as_inferred(on_login) -> None:
    """The table cell to the left is not a label the application published.

    Using it is right -- it is what a person reads, and without it the field has no
    name at all -- but the artifact should not present it as though the application
    declared it. A screen reader on this same control announces nothing.
    """
    fields = {e.name: e for e in on_login.perceive().elements if e.role == "textbox"}
    assert fields["Username"].name_source == "inferred"

    buttons = {e.name: e for e in on_login.perceive().elements if e.role == "button"}
    assert buttons["Log In"].name_source == "declared", "a submit's value is declared"


def test_the_live_sites_label_pattern_is_read_and_marked(on_login) -> None:
    """Live ParaBank labels its login fields with a preceding block, not a table cell.

    <p><b>Username</b></p><div class="login"><input name="username"></div> -- no
    <label>, no `for`, no aria-label, no placeholder. The fixture uses a table, so
    this pattern is exercised directly rather than left to the live site to catch.
    """
    on_login.page.set_content(
        """
        <div id="loginPanel">
          <form name="login">
            <p><b>Username</b></p>
            <div class="login"><input type="text" name="username"></div>
            <p><b>Password</b></p>
            <div class="login"><input type="password" name="password"></div>
            <div class="login"><input type="submit" value="Log In"></div>
          </form>
        </div>
        """
    )
    elements = on_login.perceive().elements
    fields = {e.name: e for e in elements if e.role == "textbox"}

    assert set(fields) >= {"Username", "Password"}
    assert fields["Username"].name_source == "inferred"
    assert fields["Password"].name_source == "inferred"

    submit = next(e for e in elements if e.role == "button")
    assert submit.name == "Log In", "the caption hunt must not swallow the submit's value"


def test_the_caption_hunt_stops_at_the_previous_field(on_login) -> None:
    """Otherwise a field inherits the caption of the one above it and both look right."""
    on_login.page.set_content(
        """
        <form>
          <p>Account number</p>
          <div><input type="text" name="account"></div>
          <div><input type="text" name="amount"></div>
        </form>
        """
    )
    fields = [e for e in on_login.perceive().elements if e.role == "textbox"]

    named = [e for e in fields if e.name]
    assert [e.name for e in named] == ["Account number"]


def test_password_contents_never_leave_the_page(on_login) -> None:
    on_login.act(on_login.resolve(target_of("password", label_candidate("Password"))), ActionType.TYPE, "hunter2")
    obs = on_login.perceive()
    assert all("hunter2" not in (e.value or "") for e in obs.elements)


# -- rung order -------------------------------------------------------------


def test_rung_one_wins_when_it_matches(on_login) -> None:
    target = target_of(
        "the Log In button",
        role_name("button", "Log In"),
        label_candidate("Log In", confidence=0.6),
        name="Log In",
    )
    resolved = on_login.resolve(target)
    assert resolved.matched_rung is Strategy.ROLE_NAME
    assert on_login.last_resolution().candidate_index == 0
    assert on_login.last_resolution().drift == []


def test_falling_through_to_a_lower_rung_succeeds_and_warns(on_login) -> None:
    """The artifact still works, and the report says it is now leaning on rung 2."""
    target = target_of(
        "the username field",
        role_name("textbox", "User ID"),  # renamed since recording
        label_candidate("Username"),
        role="textbox",
        name="Username",
    )
    resolved = on_login.resolve(target)

    assert resolved.matched_rung is Strategy.LABEL
    drift = on_login.last_resolution().drift
    warning = next(d for d in drift if d.kind == "rung_fallthrough")
    assert warning.expected == "role_name" and warning.observed == "label"
    assert "1 higher rung" in warning.detail


def test_attempts_are_recorded_for_every_rung_tried(on_login) -> None:
    target = target_of(
        "the username field",
        role_name("textbox", "User ID"),
        label_candidate("Username"),
        role="textbox",
        name="Username",
    )
    on_login.resolve(target)
    attempts = on_login.last_resolution().attempts
    assert len(attempts) == 2
    assert attempts[0].startswith("role_name") and "0 match" in attempts[0]
    assert attempts[1].startswith("label") and "1 match" in attempts[1]


# -- ambiguity --------------------------------------------------------------


def test_two_matches_raises_rather_than_taking_the_first(logged_in) -> None:
    """Balance and Available Amount both read $2,345.67. Guessing is not an option."""
    target = target_of("the balance cell", role_name("cell", "$2,345.67"), role="cell", name="$2,345.67")
    with pytest.raises(AmbiguousTargetError) as exc:
        logged_in.resolve(target)
    assert exc.value.count == 2
    assert exc.value.strategy is Strategy.ROLE_NAME
    assert "ambiguous" in str(exc.value)


def test_an_ambiguous_rung_is_disqualified_not_fatal_when_a_lower_rung_disambiguates(logged_in) -> None:
    """A structural anchor says *which* $2,345.67 -- the one in account 13566's row."""
    target = target_of(
        "the balance for the account in question",
        role_name("cell", "$2,345.67"),
        TargetCandidate(
            strategy=Strategy.STRUCTURAL,
            role="cell",
            anchor={"kind": "row_where", "column": "Account", "equals": "{{account_id}}"},
            nth=1,
            confidence=0.75,
        ),
        role="cell",
        name="$2,345.67",
    )
    resolved = logged_in.resolve(target, {"account_id": "13566"})
    assert resolved.matched_rung is Strategy.STRUCTURAL
    assert logged_in.read(resolved) == "$2,345.67"
    assert "ambiguous, rung disqualified" in logged_in.last_resolution().attempts[0]


def test_anchor_matching_no_row_yields_no_match(logged_in) -> None:
    target = target_of(
        "balance for an account that is not listed",
        TargetCandidate(
            strategy=Strategy.STRUCTURAL,
            role="cell",
            anchor={"kind": "row_where", "column": "Account", "equals": "{{account_id}}"},
            nth=1,
            confidence=0.75,
        ),
        role="cell",
        name="$0.00",
    )
    with pytest.raises(TargetResolutionError):
        logged_in.resolve(target, {"account_id": "99999999"})


# -- exhaustion -------------------------------------------------------------


def test_exhausting_the_ladder_raises_with_every_attempt_listed(on_login) -> None:
    target = target_of(
        "a button that is not there",
        role_name("button", "Wire Transfer"),
        label_candidate("Wire Transfer"),
        role="button",
        name="Wire Transfer",
    )
    with pytest.raises(TargetResolutionError) as exc:
        on_login.resolve(target)
    message = str(exc.value)
    assert "a button that is not there" in message
    assert "role_name" in message and "label" in message


def test_web_driver_refuses_a_coordinates_rung_without_aborting_the_ladder(on_login) -> None:
    """A pixel rung means the artifact came from a driver this one cannot honour."""
    target = target_of(
        "something also reachable by role",
        role_name("button", "Log In"),
        TargetCandidate(strategy=Strategy.COORDINATES, raw="640,480", confidence=0.2),
    )
    assert on_login.resolve(target).matched_rung is Strategy.ROLE_NAME

    unreachable = target_of(
        "only reachable by pixels",
        TargetCandidate(strategy=Strategy.COORDINATES, raw="640,480", confidence=0.2),
    )
    with pytest.raises(TargetResolutionError) as exc:
        on_login.resolve(unreachable)
    assert "unsupported on this surface" in str(exc.value)


# -- drift ------------------------------------------------------------------


def test_fingerprint_change_is_reported_but_does_not_stop_the_run(on_login) -> None:
    target = Target(
        description="the Log In button",
        candidates=[role_name("button", "Log In")],
        fingerprint=make_fingerprint("button", "Sign In"),  # what it was called at record time
    )
    assert on_login.resolve(target).matched_rung is Strategy.ROLE_NAME

    drift = on_login.last_resolution().drift
    assert [d.kind for d in drift] == ["fingerprint_mismatch"]
    assert "Sign In" in drift[0].detail and "Log In" in drift[0].detail


# -- name matching ----------------------------------------------------------


@pytest.mark.parametrize(
    "name,mode,expect_match",
    [
        ("Log In", "exact", True),
        ("LOG IN", "exact", True),  # a tenant shouting is not a different button
        ("Log", "exact", False),
        ("Log", "contains", True),
        (r"^Log\s?In$", "regex", True),
        ("Transfer", "contains", False),
    ],
)
def test_name_match_modes(on_login, name, mode, expect_match) -> None:
    target = target_of("the log in button", role_name("button", name, match=mode))
    if expect_match:
        assert on_login.resolve(target).matched_rung is Strategy.ROLE_NAME
    else:
        with pytest.raises(TargetResolutionError):
            on_login.resolve(target)


def test_within_narrows_to_a_region(logged_in) -> None:
    """'Open New Account' is a link in the services menu, not in the results panel."""
    found = target_of(
        "the Open New Account link in the services menu",
        role_name("link", "Open New Account", within="leftPanel"),
        role="link",
        name="Open New Account",
    )
    assert logged_in.resolve(found).matched_rung is Strategy.ROLE_NAME

    missing = target_of(
        "the same link, looked for in the wrong region",
        role_name("link", "Open New Account", within="rightPanel"),
        role="link",
        name="Open New Account",
    )
    with pytest.raises(TargetResolutionError):
        logged_in.resolve(missing)
