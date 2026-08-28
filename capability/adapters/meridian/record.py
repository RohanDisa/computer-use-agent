"""Build the MERIDIAN CORE artifacts from the live page walk. Not discovery output.

Hand-authored on purpose: Groq 429s already ate the discovery budget on ParaBank.
The shape is the same one the recorder would emit (params, outputs, per-step risk,
checkpoints, known outcomes, candidate ladders). The token is a read-then-context
fill; it is never frozen.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ...schema.artifact import (
    ActionType,
    AppFingerprint,
    Artifact,
    Assertion,
    BusinessOutcome,
    Checkpoint,
    Fingerprint,
    OutputSpec,
    ParamSpec,
    Provenance,
    RecoverableRule,
    RiskLevel,
    Step,
    Strategy,
    SurfaceKind,
    SurfaceSpec,
    Target,
    TargetCandidate,
    ValueRef,
)
from ...store import save_artifact
from . import ARTIFACTS_DIR, ENTRY_URL

APP_FP = AppFingerprint(app_name="MERIDIAN CORE", title="Sign On - Meridian Core")


def _fp(role: str, name: str | None, tag: str = "input", attrs: dict[str, str] | None = None) -> Fingerprint:
    return Fingerprint(role=role, name=name, tag=tag, attrs=attrs or {})


def _target(
    description: str,
    candidates: list[TargetCandidate],
    *,
    role: str,
    name: str | None,
    tag: str = "input",
    html_name: str | None = None,
    html_type: str | None = None,
) -> Target:
    attrs: dict[str, str] = {}
    if html_name:
        attrs["name"] = html_name
    if html_type:
        attrs["type"] = html_type
    return Target(
        description=description,
        candidates=candidates,
        fingerprint=_fp(role, name, tag, attrs),
    )


def _maintenance() -> RecoverableRule:
    return RecoverableRule(
        id="maintenance_interstitial",
        detect=[Assertion(kind="text_present", value="SCHEDULED MAINTENANCE")],
        remedy="dismiss",
        dismiss_target=_target(
            "the Continue link on the maintenance interstitial",
            [
                TargetCandidate(
                    strategy=Strategy.ROLE_NAME,
                    role="link",
                    name="Continue",
                    confidence=0.9,
                ),
                TargetCandidate(strategy=Strategy.DOM_PATH, raw="a[href='/menu']", confidence=0.35),
            ],
            role="link",
            name="Continue",
            tag="a",
        ),
        max_attempts=2,
    )


def _sign_on_params() -> list[ParamSpec]:
    return [
        ParamSpec(name="operator_id", type="string", description="Operator sign-on id (teller1 or super1)."),
        ParamSpec(
            name="password",
            type="string",
            description="Operator password. Never written to disk.",
            sensitive=True,
        ),
        ParamSpec(
            name="branch",
            type="string",
            required=False,
            default="MAIN-001",
            description="Branch code. Defaults to MAIN-001.",
        ),
    ]


def _sign_on_steps(start_index: int = 0) -> list[Step]:
    i = start_index
    rec = [_maintenance()]
    return [
        Step(
            id="open",
            index=i,
            action=ActionType.NAVIGATE,
            value=ValueRef.of_literal(ENTRY_URL),
            description="Open MERIDIAN CORE sign-on.",
            timeout_ms=30_000,
        ),
        Step(
            id="type_operator",
            index=i + 1,
            action=ActionType.TYPE,
            target=_target(
                "the Operator ID field",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="textbox",
                        name="Operator ID",
                        name_inferred=True,
                        confidence=0.9,
                    ),
                    TargetCandidate(strategy=Strategy.LABEL, label="Operator ID", confidence=0.85),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[name='operator']", confidence=0.35
                    ),
                ],
                role="textbox",
                name="Operator ID",
                html_name="operator",
            ),
            value=ValueRef.of_param("operator_id"),
        ),
        Step(
            id="type_password",
            index=i + 2,
            action=ActionType.TYPE,
            target=_target(
                "the Password field",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="textbox",
                        name="Password",
                        name_inferred=True,
                        confidence=0.9,
                    ),
                    TargetCandidate(strategy=Strategy.LABEL, label="Password", confidence=0.85),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[name='password']", confidence=0.35
                    ),
                ],
                role="textbox",
                name="Password",
                html_type="password",
            ),
            value=ValueRef.of_param("password"),
        ),
        Step(
            id="submit_signon",
            index=i + 3,
            action=ActionType.CLICK,
            target=_target(
                "the Sign On button",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="button", name="Sign On", confidence=0.95
                    ),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[type='submit']", confidence=0.35
                    ),
                ],
                role="button",
                name="Sign On",
                tag="input",
                html_type="submit",
            ),
            checkpoint=Checkpoint(
                description="signed on to the main menu",
                assertions=[
                    Assertion(kind="text_present", value="MAIN MENU"),
                    Assertion(kind="text_present", value="Signed on as"),
                ],
            ),
            recoverables=rec,
        ),
    ]


def _search_and_select(start_index: int, *, next_hint: str | None = None) -> list[Step]:
    """Member inquiry search by number, then Select in the matching row."""
    rec = [_maintenance()]
    menu_name = {
        "transfer": "Funds Transfer",
        "hold": "Place Account Hold",
        "open-share": "Open New Share",
        "update": "Update Member Information",
        None: "Member Inquiry / Selection",
    }[next_hint]
    return [
        Step(
            id="open_inquiry",
            index=start_index,
            action=ActionType.CLICK,
            target=_target(
                f"the {menu_name} menu item",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="link", name=menu_name, confidence=0.95
                    ),
                ],
                role="link",
                name=menu_name,
                tag="a",
            ),
            checkpoint=Checkpoint(
                description="member inquiry / selection is on screen",
                assertions=[
                    # Nav always contains "Member Inquiry"; the heading and the
                    # Search-by caption are unique to this form. A 503 maintenance
                    # interstitial keeps the chrome, so a looser check would pass
                    # and skip the declared recoverable.
                    Assertion(kind="text_present", value="MEMBER INQUIRY / SELECTION"),
                    Assertion(kind="text_present", value="Search by:"),
                ],
            ),
            recoverables=rec,
        ),
        Step(
            id="type_query",
            index=start_index + 1,
            action=ActionType.TYPE,
            target=_target(
                "the search Value field",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="textbox",
                        name="Value",
                        name_inferred=True,
                        confidence=0.9,
                    ),
                    TargetCandidate(strategy=Strategy.LABEL, label="Value", confidence=0.85),
                    TargetCandidate(strategy=Strategy.DOM_PATH, raw="input[name='q']", confidence=0.35),
                ],
                role="textbox",
                name="Value",
                html_name="q",
            ),
            value=ValueRef.of_param("member_number"),
        ),
        Step(
            id="search",
            index=start_index + 2,
            action=ActionType.CLICK,
            target=_target(
                "the Search button",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="button", name="Search", confidence=0.95
                    ),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[value='Search']", confidence=0.35
                    ),
                ],
                role="button",
                name="Search",
                tag="input",
            ),
            recoverables=rec,
        ),
        Step(
            id="select_member",
            index=start_index + 3,
            action=ActionType.CLICK,
            target=_target(
                "the Select link in the row for {{member_number}}",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="link", name="Select", confidence=0.6
                    ),
                    TargetCandidate(
                        strategy=Strategy.STRUCTURAL,
                        role="link",
                        name="Select",
                        anchor={"kind": "row_where", "column": "Member No.", "equals": "{{member_number}}"},
                        confidence=0.75,
                    ),
                ],
                role="link",
                name="Select",
                tag="a",
            ),
            recoverables=rec,
        ),
    ]


def _search_by_last_name(start_index: int) -> list[Step]:
    """Member inquiry search by last name, then Select in the matching row."""
    rec = [_maintenance()]
    return [
        Step(
            id="open_inquiry",
            index=start_index,
            action=ActionType.CLICK,
            target=_target(
                "the Member Inquiry / Selection menu item",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="link",
                        name="Member Inquiry / Selection",
                        confidence=0.95,
                    ),
                ],
                role="link",
                name="Member Inquiry / Selection",
                tag="a",
            ),
            checkpoint=Checkpoint(
                description="member inquiry / selection is on screen",
                assertions=[
                    Assertion(kind="text_present", value="MEMBER INQUIRY / SELECTION"),
                    Assertion(kind="text_present", value="Search by:"),
                ],
            ),
            recoverables=rec,
        ),
        Step(
            id="select_search_by",
            index=start_index + 1,
            action=ActionType.SELECT,
            target=_target(
                "the Search by dropdown",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="combobox",
                        name="Search by",
                        name_inferred=True,
                        confidence=0.9,
                    ),
                    TargetCandidate(strategy=Strategy.LABEL, label="Search by", confidence=0.85),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="select[name='by']", confidence=0.35
                    ),
                ],
                role="combobox",
                name="Search by",
                tag="select",
                html_name="by",
            ),
            value=ValueRef.of_literal("Last Name"),
        ),
        Step(
            id="type_query",
            index=start_index + 2,
            action=ActionType.TYPE,
            target=_target(
                "the search Value field",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME,
                        role="textbox",
                        name="Value",
                        name_inferred=True,
                        confidence=0.9,
                    ),
                    TargetCandidate(strategy=Strategy.LABEL, label="Value", confidence=0.85),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[name='q']", confidence=0.35
                    ),
                ],
                role="textbox",
                name="Value",
                html_name="q",
            ),
            value=ValueRef.of_param("last_name"),
        ),
        Step(
            id="search",
            index=start_index + 3,
            action=ActionType.CLICK,
            target=_target(
                "the Search button",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="button", name="Search", confidence=0.95
                    ),
                    TargetCandidate(
                        strategy=Strategy.DOM_PATH, raw="input[value='Search']", confidence=0.35
                    ),
                ],
                role="button",
                name="Search",
                tag="input",
            ),
            recoverables=rec,
        ),
        Step(
            id="select_member",
            index=start_index + 4,
            action=ActionType.CLICK,
            target=_target(
                "the Select link in the row for last name {{last_name}}",
                [
                    TargetCandidate(
                        strategy=Strategy.ROLE_NAME, role="link", name="Select", confidence=0.6
                    ),
                    TargetCandidate(
                        strategy=Strategy.STRUCTURAL,
                        role="link",
                        name="Select",
                        anchor={"kind": "row_where", "column": "Name", "equals": "{{last_name}}"},
                        confidence=0.75,
                    ),
                ],
                role="link",
                name="Select",
                tag="a",
            ),
            recoverables=rec,
        ),
    ]


def _token_read(step_id: str, index: int) -> Step:
    return Step(
        id=step_id,
        index=index,
        action=ActionType.READ,
        target=_target(
            "the hidden per-transaction token",
            [
                TargetCandidate(
                    strategy=Strategy.DOM_PATH, raw="input[name='_token']", confidence=0.35
                ),
            ],
            role="hidden",
            name=None,
            tag="input",
            html_type="hidden",
            html_name="_token",
        ),
        description="Read the per-transaction token into run context. The value is never stored on the artifact.",
    )


def _token_fill(step_id: str, index: int, context_key: str) -> Step:
    return Step(
        id=step_id,
        index=index,
        action=ActionType.TYPE,
        target=_target(
            "the hidden per-transaction token field",
            [
                TargetCandidate(
                    strategy=Strategy.DOM_PATH, raw="input[name='_token']", confidence=0.35
                ),
            ],
            role="hidden",
            name=None,
            tag="input",
            html_type="hidden",
            html_name="_token",
        ),
        value=ValueRef.of_context(context_key),
        description="Write the token just read. The artifact stores how, not the value.",
    )


def _outcomes_common() -> list[BusinessOutcome]:
    return [
        BusinessOutcome(
            code="INVALID_CREDENTIALS",
            description="Operator ID or password was not accepted.",
            detect=[Assertion(kind="text_present", value="Invalid operator ID or password")],
        ),
        BusinessOutcome(
            code="MEMBER_NOT_FOUND",
            description="No member matched the search, or the record could not be located.",
            detect=[
                Assertion(kind="text_present", value="No member records matched"),
            ],
        ),
    ]


def _outcomes_update() -> list[BusinessOutcome]:
    return _outcomes_common() + [
        BusinessOutcome(
            code="VALIDATION_REJECTED",
            description="The host rejected a field value (email, phone, or address).",
            detect=[Assertion(kind="text_present", value="Please correct the following")],
            terminal=True,
        )
    ]


def check_member_balance() -> Artifact:
    steps = _sign_on_steps() + _search_and_select(4)
    # After Select we are on the member record. Search step can already have shown not-found.
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the member record for {{member_number}} is on screen",
                assertions=[
                    Assertion(kind="text_present", value="MEMBER RECORD"),
                    Assertion(kind="text_present", value="{{member_number}}"),
                ],
            )
        }
    )
    return Artifact(
        capability_id="meridian.check_member_balance",
        version=1,
        name="Check member balance",
        description=(
            "Sign on, search a member by number, and read the first share's id, balance, "
            "and status from the member record."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(
                name="member_number",
                type="string",
                description="Member number to look up.",
                pattern=r"\d{4,8}",
            )
        ],
        outputs=[
            OutputSpec(
                name="member_name",
                type="string",
                description="Member name as shown on the record.",
                extract=_target(
                    "the Name value on the member record",
                    [
                        TargetCandidate(strategy=Strategy.LABEL, label="Name", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "Name:"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
            ),
            OutputSpec(
                name="share_id",
                type="string",
                description="Share ID of the first row in SHARES / BALANCES.",
                extract=_target(
                    "the Share ID cell in the first data row",
                    [
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            role="cell",
                            anchor={"kind": "row_where", "column": "Share ID"},
                            nth=0,
                            confidence=0.7,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
            ),
            OutputSpec(
                name="balance",
                type="currency",
                description="Balance of the first share row.",
                extract=_target(
                    "the Balance cell in the first data row",
                    [
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            role="cell",
                            anchor={"kind": "row_where", "column": "Balance"},
                            nth=0,
                            confidence=0.7,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
                transform="currency",
            ),
            OutputSpec(
                name="status",
                type="string",
                description="Status of the first share row (OPEN or HOLD).",
                extract=_target(
                    "the Status cell in the first data row",
                    [
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            role="cell",
                            anchor={"kind": "row_where", "column": "Status"},
                            nth=0,
                            confidence=0.7,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
                required=False,
            ),
        ],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="member {{member_number}} is shown with a shares table",
            assertions=[
                Assertion(kind="text_present", value="MEMBER RECORD"),
                Assertion(kind="text_present", value="SHARES / BALANCES"),
                Assertion(kind="text_present", value="{{member_number}}"),
            ],
        ),
        known_outcomes=_outcomes_common(),
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-001",
            goal="Check the balance for a seed member",
            notes="Hand-authored from a live walk of MERIDIAN CORE. See adapters/meridian/notes.md.",
        ),
        approval="draft",
    )


def transfer_funds() -> Artifact:
    rec = [_maintenance()]
    steps = _sign_on_steps() + _search_and_select(4, next_hint="transfer")
    # After Select we should be on the transfer form (next=transfer).
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the funds transfer form is on screen",
                assertions=[
                    Assertion(kind="text_present", value="FUNDS TRANSFER"),
                    Assertion(kind="text_present", value="{{member_number}}"),
                ],
            )
        }
    )
    n = len(steps)
    steps.extend(
        [
            Step(
                id="select_from",
                index=n,
                action=ActionType.SELECT,
                target=_target(
                    "the From Share dropdown",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="combobox",
                            name="From Share",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="From Share", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="select[name='from']", confidence=0.35
                        ),
                    ],
                    role="combobox",
                    name="From Share",
                    tag="select",
                    html_name="from",
                ),
                value=ValueRef.of_param("from_share"),
            ),
            Step(
                id="select_to",
                index=n + 1,
                action=ActionType.SELECT,
                target=_target(
                    "the To Share dropdown",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="combobox",
                            name="To Share",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="To Share", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="select[name='to']", confidence=0.35
                        ),
                    ],
                    role="combobox",
                    name="To Share",
                    tag="select",
                    html_name="to",
                ),
                value=ValueRef.of_param("to_share"),
            ),
            Step(
                id="type_amount",
                index=n + 2,
                action=ActionType.TYPE,
                target=_target(
                    "the Amount field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Amount",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Amount", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='amount']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Amount",
                    html_name="amount",
                ),
                value=ValueRef.of_param("amount"),
            ),
            Step(
                id="type_memo",
                index=n + 3,
                action=ActionType.TYPE,
                target=_target(
                    "the Memo field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Memo",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Memo", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='memo']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Memo",
                    html_name="memo",
                ),
                value=ValueRef.of_param("memo"),
            ),
            _token_read("txn_token", n + 4),
            _token_fill("fill_txn_token", n + 5, "txn_token"),
            Step(
                id="continue_review",
                index=n + 6,
                action=ActionType.CLICK,
                target=_target(
                    "the Continue button on the transfer form",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME, role="button", name="Continue", confidence=0.95
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[value='Continue']", confidence=0.35
                        ),
                    ],
                    role="button",
                    name="Continue",
                    tag="input",
                ),
                risk=RiskLevel.SAFE,
                checkpoint=Checkpoint(
                    description="the review screen is showing the transfer to post",
                    assertions=[Assertion(kind="text_present", value="CONFIRM FUNDS TRANSFER")],
                ),
                recoverables=rec,
            ),
            _token_read("txn_token_post", n + 7),
            _token_fill("fill_txn_token_post", n + 8, "txn_token_post"),
            Step(
                id="post_transfer",
                index=n + 9,
                action=ActionType.CLICK,
                target=_target(
                    "the Post Transfer button",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="button",
                            name="Post Transfer",
                            confidence=0.95,
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH,
                            raw="input[value='Post Transfer']",
                            confidence=0.35,
                        ),
                    ],
                    role="button",
                    name="Post Transfer",
                    tag="input",
                ),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="the transfer posted and a confirmation is on screen",
                    assertions=[
                        Assertion(kind="text_present", value="{{member_number}}"),
                    ],
                ),
                recoverables=rec,
            ),
        ]
    )
    return Artifact(
        capability_id="meridian.transfer_funds",
        version=1,
        name="Transfer funds",
        description=(
            "Sign on, select a member, fill from-share / to-share / amount / memo, "
            "read the per-transaction token, review, and post."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(name="member_number", type="string", description="Member number.", pattern=r"\d{4,8}"),
            ParamSpec(name="from_share", type="string", description="Source share id (option value)."),
            ParamSpec(name="to_share", type="string", description="Destination share id (option value)."),
            ParamSpec(name="amount", type="string", description="Amount to transfer."),
            ParamSpec(
                name="memo",
                type="string",
                required=False,
                default="capability replay",
                description="Optional memo.",
            ),
        ],
        outputs=[
            OutputSpec(
                name="confirmation",
                type="string",
                description="Confirmation text or number from the post-confirmation screen.",
                extract=_target(
                    "the confirmation heading or number",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="heading",
                            name="TRANSFER COMPLETE",
                            name_match="contains",
                            confidence=0.7,
                        ),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            role="heading",
                            nth=0,
                            confidence=0.4,
                        ),
                    ],
                    role="heading",
                    name="TRANSFER COMPLETE",
                    tag="h1",
                ),
                required=False,
            )
        ],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="the transfer left a confirmation or the posted amount on screen",
            assertions=[
                Assertion(kind="text_absent", value="CONFIRM FUNDS TRANSFER"),
                Assertion(kind="text_absent", value="TRANSACTION REJECTED"),
            ],
        ),
        known_outcomes=_outcomes_common()
        + [
            BusinessOutcome(
                code="INSUFFICIENT_FUNDS",
                description="The source share does not have enough available balance.",
                detect=[Assertion(kind="text_present", value="Insufficient available balance")],
            ),
        ],
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-002",
            goal="Transfer funds between two shares of a member",
            notes="Token is read into run context (ValueRef kind=context), never frozen.",
        ),
        approval="draft",
    )


def place_account_hold() -> Artifact:
    rec = [_maintenance()]
    steps = _sign_on_steps() + _search_and_select(4, next_hint="hold")
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the place-hold form is on screen",
                assertions=[
                    Assertion(kind="text_present", value="PLACE ACCOUNT HOLD"),
                    Assertion(kind="text_present", value="{{member_number}}"),
                ],
            )
        }
    )
    n = len(steps)
    steps.extend(
        [
            Step(
                id="select_share",
                index=n,
                action=ActionType.SELECT,
                target=_target(
                    "the Share dropdown",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="combobox",
                            name="Share",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Share", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="select[name='share']", confidence=0.35
                        ),
                    ],
                    role="combobox",
                    name="Share",
                    tag="select",
                    html_name="share",
                ),
                value=ValueRef.of_param("share_id"),
            ),
            Step(
                id="select_reason",
                index=n + 1,
                action=ActionType.SELECT,
                target=_target(
                    "the Reason Code dropdown",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="combobox",
                            name="Reason Code",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Reason Code", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="select[name='reason']", confidence=0.35
                        ),
                    ],
                    role="combobox",
                    name="Reason Code",
                    tag="select",
                    html_name="reason",
                ),
                value=ValueRef.of_param("reason"),
            ),
            Step(
                id="type_notes",
                index=n + 2,
                action=ActionType.TYPE,
                target=_target(
                    "the Notes field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Notes",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Notes", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='notes']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Notes",
                    html_name="notes",
                ),
                value=ValueRef.of_param("notes"),
            ),
            _token_read("txn_token", n + 3),
            _token_fill("fill_txn_token", n + 4, "txn_token"),
            Step(
                id="continue_review",
                index=n + 5,
                action=ActionType.CLICK,
                target=_target(
                    "the Continue button on the place-hold form",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME, role="button", name="Continue", confidence=0.95
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[value='Continue']", confidence=0.35
                        ),
                    ],
                    role="button",
                    name="Continue",
                    tag="input",
                ),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="the hold review screen is showing",
                    assertions=[Assertion(kind="text_present", value="CONFIRM ACCOUNT HOLD")],
                ),
                recoverables=rec,
            ),
            _token_read("txn_token_post", n + 6),
            _token_fill("fill_txn_token_post", n + 7, "txn_token_post"),
            Step(
                id="apply_hold",
                index=n + 8,
                action=ActionType.CLICK,
                target=_target(
                    "the Apply Hold button",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="button",
                            name="Apply Hold",
                            confidence=0.95,
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[value='Apply Hold']", confidence=0.35
                        ),
                    ],
                    role="button",
                    name="Apply Hold",
                    tag="input",
                ),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="the hold was applied",
                    assertions=[Assertion(kind="text_present", value="{{member_number}}")],
                ),
                recoverables=rec,
            ),
        ]
    )
    return Artifact(
        capability_id="meridian.place_account_hold",
        version=1,
        name="Place account hold",
        description=(
            "Supervisor-gated. Sign on, select a member and share, reason and notes, "
            "read the token, review, and apply. A teller invocation is blocked before "
            "the click and escalates."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(name="member_number", type="string", description="Member number.", pattern=r"\d{4,8}"),
            ParamSpec(name="share_id", type="string", description="Share id to hold (option value)."),
            ParamSpec(
                name="reason",
                type="string",
                required=False,
                default="FRAUD",
                description="Reason code: FRAUD, LEGAL, or DECEASED.",
            ),
            ParamSpec(
                name="notes",
                type="string",
                required=False,
                default="capability replay",
                description="Hold notes.",
            ),
            ParamSpec(
                name="operator_role",
                type="string",
                required=False,
                default="",
                description="Optional override: teller or supervisor. Derived from operator_id if omitted.",
            ),
        ],
        outputs=[],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="the hold left a confirmation on screen",
            assertions=[
                Assertion(kind="text_absent", value="CONFIRM ACCOUNT HOLD"),
                Assertion(kind="text_absent", value="SUPERVISOR OVERRIDE REQUIRED"),
            ],
        ),
        known_outcomes=_outcomes_common(),
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-003",
            goal="Place a hold on a member share (supervisor only)",
            notes="Teller is refused by RoleGate before Continue. Supervisor completes in attended mode.",
        ),
        approval="draft",
    )


def open_new_share() -> Artifact:
    rec = [_maintenance()]
    steps = _sign_on_steps() + _search_and_select(4, next_hint="open-share")
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the open-new-share form is on screen",
                assertions=[
                    Assertion(kind="text_present", value="OPEN NEW SHARE"),
                    Assertion(kind="text_present", value="{{member_number}}"),
                    Assertion(kind="text_present", value="Share Type:"),
                ],
            )
        }
    )
    n = len(steps)
    steps.extend(
        [
            Step(
                id="select_type",
                index=n,
                action=ActionType.SELECT,
                target=_target(
                    "the Share Type dropdown",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="combobox",
                            name="Share Type",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Share Type", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="select[name='type']", confidence=0.35
                        ),
                    ],
                    role="combobox",
                    name="Share Type",
                    tag="select",
                    html_name="type",
                ),
                value=ValueRef.of_param("share_type"),
            ),
            Step(
                id="type_deposit",
                index=n + 1,
                action=ActionType.TYPE,
                target=_target(
                    "the Initial Deposit field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Initial Deposit",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Initial Deposit", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='deposit']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Initial Deposit",
                    html_name="deposit",
                ),
                value=ValueRef.of_param("deposit"),
            ),
            _token_read("txn_token", n + 2),
            _token_fill("fill_txn_token", n + 3, "txn_token"),
            Step(
                id="continue_review",
                index=n + 4,
                action=ActionType.CLICK,
                target=_target(
                    "the Continue button on the open-share form",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME, role="button", name="Continue", confidence=0.95
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[value='Continue']", confidence=0.35
                        ),
                    ],
                    role="button",
                    name="Continue",
                    tag="input",
                ),
                risk=RiskLevel.SAFE,
                checkpoint=Checkpoint(
                    description="the review screen is showing the new share to open",
                    assertions=[Assertion(kind="text_present", value="CONFIRM NEW SHARE")],
                ),
                recoverables=rec,
            ),
            _token_read("txn_token_post", n + 5),
            _token_fill("fill_txn_token_post", n + 6, "txn_token_post"),
            Step(
                id="open_share",
                index=n + 7,
                action=ActionType.CLICK,
                target=_target(
                    "the Open Share button",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="button",
                            name="Open Share",
                            confidence=0.95,
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[value='Open Share']", confidence=0.35
                        ),
                    ],
                    role="button",
                    name="Open Share",
                    tag="input",
                ),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="the share opened and a confirmation is on screen",
                    assertions=[
                        Assertion(kind="text_present", value="SHARE OPENED"),
                        Assertion(kind="text_present", value="{{member_number}}"),
                    ],
                ),
                recoverables=rec,
            ),
        ]
    )
    return Artifact(
        capability_id="meridian.open_new_share",
        version=1,
        name="Open new share",
        description=(
            "Sign on, select a member, choose share type and initial deposit, "
            "read the per-transaction token, review, and open the share."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(name="member_number", type="string", description="Member number.", pattern=r"\d{4,8}"),
            ParamSpec(
                name="share_type",
                type="string",
                description="Share type option value: S0001, S0070, MMKT, or CERT.",
            ),
            ParamSpec(name="deposit", type="string", description="Initial deposit amount."),
        ],
        outputs=[
            OutputSpec(
                name="confirmation",
                type="string",
                description="Confirmation number from the SHARE OPENED screen.",
                extract=_target(
                    "the Confirmation value",
                    [
                        TargetCandidate(strategy=Strategy.LABEL, label="Confirmation", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "Confirmation:"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
                required=False,
            ),
            OutputSpec(
                name="share_id",
                type="string",
                description="The newly opened share id.",
                extract=_target(
                    "the New Share ID value",
                    [
                        TargetCandidate(strategy=Strategy.LABEL, label="New Share ID", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "New Share ID:"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
                required=False,
            ),
        ],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="a new share was established",
            assertions=[
                Assertion(kind="text_present", value="NEW SHARE ESTABLISHED"),
                Assertion(kind="text_absent", value="CONFIRM NEW SHARE"),
            ],
        ),
        known_outcomes=_outcomes_common(),
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-004",
            goal="Open a new share with an initial deposit",
            notes="Token is read into run context, never frozen. Posting step is risky.",
        ),
        approval="draft",
    )


def member_inquiry() -> Artifact:
    steps = _sign_on_steps() + _search_by_last_name(4)
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the member record for last name {{last_name}} is on screen",
                assertions=[
                    Assertion(kind="text_present", value="MEMBER RECORD"),
                    Assertion(kind="text_present", value="{{last_name}}"),
                ],
            )
        }
    )
    return Artifact(
        capability_id="meridian.member_inquiry",
        version=1,
        name="Member inquiry by last name",
        description=(
            "Sign on, search MEMBER INQUIRY / SELECTION by last name, select the "
            "matching row, and read the member number and name from the record."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(
                name="last_name",
                type="string",
                description="Member last name to search (e.g. Johnson, Lovelace, Turing).",
                pattern=r"[A-Za-z][A-Za-z'-]*",
            )
        ],
        outputs=[
            OutputSpec(
                name="member_number",
                type="string",
                description="Member number as shown on the record.",
                extract=_target(
                    "the Member No. value on the member record",
                    [
                        TargetCandidate(strategy=Strategy.LABEL, label="Member No.", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "Member No.:"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
            ),
            OutputSpec(
                name="member_name",
                type="string",
                description="Member name as shown on the record.",
                extract=_target(
                    "the Name value on the member record",
                    [
                        TargetCandidate(strategy=Strategy.LABEL, label="Name", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "Name:"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
            ),
        ],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="member last name {{last_name}} is on the record",
            assertions=[
                Assertion(kind="text_present", value="MEMBER RECORD"),
                Assertion(kind="text_present", value="{{last_name}}"),
                Assertion(kind="text_present", value="SHARES / BALANCES"),
            ],
        ),
        known_outcomes=_outcomes_common(),
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-005",
            goal="Find a seed member by last name",
            notes="Search by is a select (number|name), not radios. Hand-authored from a live walk.",
        ),
        approval="draft",
    )


def update_member_info() -> Artifact:
    rec = [_maintenance()]
    steps = _sign_on_steps() + _search_and_select(4, next_hint="update")
    steps[-1] = steps[-1].model_copy(
        update={
            "checkpoint": Checkpoint(
                description="the update member form is on screen",
                assertions=[
                    Assertion(kind="text_present", value="UPDATE MEMBER INFORMATION"),
                    Assertion(kind="text_present", value="{{member_number}}"),
                ],
            )
        }
    )
    n = len(steps)
    steps.extend(
        [
            Step(
                id="type_email",
                index=n,
                action=ActionType.TYPE,
                target=_target(
                    "the E-mail field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="E-mail",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="E-mail", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='email']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="E-mail",
                    html_name="email",
                ),
                value=ValueRef.of_param("email"),
            ),
            Step(
                id="type_phone",
                index=n + 1,
                action=ActionType.TYPE,
                target=_target(
                    "the Phone field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Phone",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Phone", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='phone']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Phone",
                    html_name="phone",
                ),
                value=ValueRef.of_param("phone"),
            ),
            Step(
                id="type_address",
                index=n + 2,
                action=ActionType.TYPE,
                target=_target(
                    "the Mailing Address field",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="textbox",
                            name="Mailing Address",
                            name_inferred=True,
                            confidence=0.9,
                        ),
                        TargetCandidate(strategy=Strategy.LABEL, label="Mailing Address", confidence=0.85),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH, raw="input[name='address']", confidence=0.35
                        ),
                    ],
                    role="textbox",
                    name="Mailing Address",
                    html_name="address",
                ),
                value=ValueRef.of_param("address"),
            ),
            _token_read("txn_token", n + 3),
            _token_fill("fill_txn_token", n + 4, "txn_token"),
            Step(
                id="save_changes",
                index=n + 5,
                action=ActionType.CLICK,
                target=_target(
                    "the Save Changes button on the update form",
                    [
                        TargetCandidate(
                            strategy=Strategy.ROLE_NAME,
                            role="button",
                            name="Save Changes",
                            confidence=0.95,
                        ),
                        TargetCandidate(
                            strategy=Strategy.DOM_PATH,
                            raw="input[value='Save Changes']",
                            confidence=0.35,
                        ),
                    ],
                    role="button",
                    name="Save Changes",
                    tag="input",
                ),
                risk=RiskLevel.RISKY,
                checkpoint=Checkpoint(
                    description="the host confirmed the contact update",
                    assertions=[
                        Assertion(kind="text_present", value="MEMBER INFORMATION UPDATED"),
                        Assertion(kind="text_present", value="CHANGES SAVED"),
                    ],
                ),
                recoverables=rec,
            ),
        ]
    )
    return Artifact(
        capability_id="meridian.update_member_info",
        version=1,
        name="Update member information",
        description=(
            "Sign on, select a member, overwrite email, phone, and mailing address, "
            "read the per-transaction token, and save. There is no review screen; "
            "Save Changes posts immediately."
        ),
        surface=SurfaceSpec(kind=SurfaceKind.WEB, entry_url=ENTRY_URL, app_fingerprint=APP_FP),
        params=_sign_on_params()
        + [
            ParamSpec(
                name="member_number",
                type="string",
                description="Member number.",
                pattern=r"\d{4,8}",
            ),
            ParamSpec(name="email", type="string", description="New e-mail address."),
            ParamSpec(name="phone", type="string", description="New phone number."),
            ParamSpec(name="address", type="string", description="New mailing address."),
        ],
        outputs=[
            OutputSpec(
                name="confirmation",
                type="string",
                description="Confirmation line from the CHANGES SAVED screen.",
                extract=_target(
                    "the CHANGES SAVED heading",
                    [
                        TargetCandidate(
                            strategy=Strategy.STRUCTURAL,
                            anchor={"kind": "after_label", "text": "CHANGES SAVED"},
                            confidence=0.6,
                        ),
                    ],
                    role="cell",
                    name=None,
                    tag="td",
                ),
                required=False,
            ),
        ],
        steps=steps,
        final_checkpoint=Checkpoint(
            description="contact information was saved",
            assertions=[
                Assertion(kind="text_present", value="CHANGES SAVED"),
                Assertion(kind="text_absent", value="Please correct the following"),
            ],
        ),
        known_outcomes=_outcomes_update(),
        provenance=Provenance(
            recorded_at=datetime(2026, 8, 27, tzinfo=timezone.utc),
            run_id="meridian-hand-006",
            goal="Update a seed member's contact fields",
            notes="Host posts on Save Changes with no review step. Token is context, never frozen.",
        ),
        approval="draft",
    )


def all_artifacts() -> list[Artifact]:
    return [
        check_member_balance(),
        transfer_funds(),
        place_account_hold(),
        open_new_share(),
        member_inquiry(),
        update_member_info(),
    ]


def write_all(*, overwrite: bool = True) -> list:
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    for artifact in all_artifacts():
        written.append(save_artifact(artifact, ARTIFACTS_DIR, overwrite=overwrite))
    return written


if __name__ == "__main__":
    for path in write_all():
        print(path)
