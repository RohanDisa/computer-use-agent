"""Schema contract: round-trip, version gating, ladder ordering, param binding."""

from __future__ import annotations

import ast
import io
import json
import re
import tokenize
from pathlib import Path

import pytest
from pydantic import ValidationError

from capability.errors import ParamValidationError, SchemaVersionError
from capability.params import bind_params
from capability.schema.artifact import (
    ActionType,
    Artifact,
    Assertion,
    Checkpoint,
    Fingerprint,
    ParamSpec,
    Step,
    Strategy,
    Target,
    TargetCandidate,
    ValueRef,
    render_template,
    rung,
)
from capability.store import parse_artifact, save_artifact, load_artifact, next_version

from conftest import make_artifact, make_fingerprint, make_target


# -- round trip -------------------------------------------------------------


def test_round_trip_is_lossless(artifact: Artifact) -> None:
    payload = json.loads(artifact.model_dump_json(exclude_none=True))
    again = parse_artifact(payload)
    assert again == artifact


def test_round_trip_through_disk(tmp_path: Path, artifact: Artifact) -> None:
    path = save_artifact(artifact, tmp_path)
    assert path.name == "parabank.test_capability.v1.json"
    assert load_artifact(path) == artifact


def test_save_refuses_to_clobber_a_recorded_version(tmp_path: Path, artifact: Artifact) -> None:
    save_artifact(artifact, tmp_path)
    with pytest.raises(Exception, match="Bump `version`"):
        save_artifact(artifact, tmp_path)
    assert next_version(tmp_path, artifact.capability_id) == 2


# -- version gating ---------------------------------------------------------


@pytest.mark.parametrize("bad", ["2.0", "1.1", "0.9", None, 1.0, ""])
def test_unknown_schema_version_raises_rather_than_best_effort_parse(bad, artifact: Artifact) -> None:
    payload = json.loads(artifact.model_dump_json(exclude_none=True))
    if bad is None:
        payload.pop("schema_version")
    else:
        payload["schema_version"] = bad

    with pytest.raises(SchemaVersionError) as exc:
        parse_artifact(payload)
    assert "Refusing to parse" in str(exc.value)


def test_version_gate_fires_before_field_validation(artifact: Artifact) -> None:
    """A future artifact should report the version, not a wall of unknown-field errors."""
    payload = json.loads(artifact.model_dump_json(exclude_none=True))
    payload["schema_version"] = "2.0"
    payload["some_future_field"] = {"nested": True}
    payload.pop("steps")

    with pytest.raises(SchemaVersionError):
        parse_artifact(payload)


# -- the candidate ladder ---------------------------------------------------


def test_rung_order_is_most_portable_first() -> None:
    order = [
        Strategy.ROLE_NAME,
        Strategy.LABEL,
        Strategy.STRUCTURAL,
        Strategy.DOM_PATH,
        Strategy.COORDINATES,
    ]
    assert [rung(s) for s in order] == [1, 2, 3, 4, 5]


def test_candidates_must_be_sorted_by_rung() -> None:
    with pytest.raises(ValidationError, match="ordered by rung"):
        Target(
            description="out of order",
            candidates=[
                TargetCandidate(strategy=Strategy.DOM_PATH, raw="form>button", confidence=0.3),
                TargetCandidate(strategy=Strategy.ROLE_NAME, role="button", name="Go", confidence=0.9),
            ],
            fingerprint=make_fingerprint(),
        )


def test_candidates_must_be_non_empty() -> None:
    with pytest.raises(ValidationError):
        Target(description="nothing", candidates=[], fingerprint=make_fingerprint())


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"strategy": Strategy.ROLE_NAME, "role": "button"}, "requires both role and name"),
        ({"strategy": Strategy.LABEL}, "requires label"),
        ({"strategy": Strategy.STRUCTURAL}, "requires anchor, within, or nth"),
        ({"strategy": Strategy.DOM_PATH}, "requires raw"),
    ],
)
def test_candidate_must_carry_enough_to_locate(kwargs, message) -> None:
    with pytest.raises(ValidationError, match=message):
        TargetCandidate(confidence=0.5, **kwargs)


# -- step shape -------------------------------------------------------------


def test_navigate_carries_a_url_and_no_target() -> None:
    with pytest.raises(ValidationError, match="must not carry a target"):
        Step(
            id="s", index=0, action=ActionType.NAVIGATE,
            target=make_target(), value=ValueRef.of_literal("http://x/"),
        )
    with pytest.raises(ValidationError, match="requires a value holding the URL"):
        Step(id="s", index=0, action=ActionType.NAVIGATE)


def test_type_requires_a_value_and_click_forbids_one() -> None:
    with pytest.raises(ValidationError, match="type step requires a value"):
        Step(id="s", index=0, action=ActionType.TYPE, target=make_target())
    with pytest.raises(ValidationError, match="click step must not carry a value"):
        Step(
            id="s", index=0, action=ActionType.CLICK,
            target=make_target(), value=ValueRef.of_literal("x"),
        )


def test_value_ref_is_exactly_one_of_literal_param_or_context() -> None:
    with pytest.raises(ValidationError, match="forbids param"):
        ValueRef(kind="literal", literal="a", param="b")
    with pytest.raises(ValidationError, match="requires param"):
        ValueRef(kind="param")
    with pytest.raises(ValidationError, match="requires context"):
        ValueRef(kind="context")
    assert ValueRef.of_context("txn_token").kind == "context"


def test_context_value_must_name_a_prior_read_step() -> None:
    with pytest.raises(ValidationError, match="not the id of a prior read step"):
        make_artifact(
            steps=[
                Step(
                    id="type_token",
                    index=0,
                    action=ActionType.TYPE,
                    target=make_target("the token field", role="textbox", name="Token"),
                    value=ValueRef.of_context("txn_token"),
                )
            ]
        )


def test_a_read_step_id_may_be_consumed_as_context_later() -> None:
    artifact = make_artifact(
        steps=[
            Step(
                id="txn_token",
                index=0,
                action=ActionType.READ,
                target=make_target("the hidden token", role="textbox", name="Token"),
            ),
            Step(
                id="fill_token",
                index=1,
                action=ActionType.TYPE,
                target=make_target("the hidden token", role="textbox", name="Token"),
                value=ValueRef.of_context("txn_token"),
            ),
        ]
    )
    assert artifact.steps[1].value.kind == "context"
    assert artifact.steps[1].context_refs() == {"txn_token"}


# -- artifact-level consistency --------------------------------------------


def test_steps_referencing_undeclared_params_are_rejected() -> None:
    with pytest.raises(ValidationError, match=r"undeclared params: \['nowhere'\]"):
        make_artifact(
            steps=[
                Step(
                    id="s0", index=0, action=ActionType.TYPE,
                    target=make_target("a field", role="textbox", name="Amount"),
                    value=ValueRef.of_param("nowhere"),
                )
            ]
        )


def test_param_refs_inside_anchors_and_assertions_are_checked() -> None:
    """`{{param}}` is reachable from anchors and assertions, so both must be scanned."""
    target = Target(
        description="the Transfer link in the row for {{missing_id}}",
        candidates=[
            TargetCandidate(
                strategy=Strategy.STRUCTURAL,
                anchor={"kind": "row_where", "column": "Account", "equals": "{{missing_id}}"},
                confidence=0.7,
            )
        ],
        fingerprint=make_fingerprint("link", "Transfer"),
    )
    with pytest.raises(ValidationError, match="missing_id"):
        make_artifact(
            steps=[Step(id="s0", index=0, action=ActionType.CLICK, target=target)]
        )


def test_step_indices_must_be_contiguous() -> None:
    with pytest.raises(ValidationError, match="contiguous from 0"):
        make_artifact(
            steps=[
                Step(id="a", index=0, action=ActionType.NAVIGATE, value=ValueRef.of_literal("http://x/")),
                Step(id="b", index=2, action=ActionType.CLICK, target=make_target()),
            ]
        )


def test_duplicate_step_ids_rejected() -> None:
    with pytest.raises(ValidationError, match="step ids must be unique"):
        make_artifact(
            steps=[
                Step(id="dup", index=0, action=ActionType.NAVIGATE, value=ValueRef.of_literal("http://x/")),
                Step(id="dup", index=1, action=ActionType.CLICK, target=make_target()),
            ]
        )


def test_overrides_require_a_base_capability() -> None:
    with pytest.raises(ValidationError, match="overrides require base_capability_id"):
        make_artifact(overrides={"steps.s1.target": "..."})


def test_capability_id_must_be_a_slug() -> None:
    with pytest.raises(ValidationError, match="lowercase dotted slug"):
        make_artifact(capability_id="ParaBank Open Account")


def test_business_outcome_codes_are_screaming_snake() -> None:
    with pytest.raises(ValidationError, match="SCREAMING_SNAKE_CASE"):
        make_artifact(
            known_outcomes=[
                {
                    "code": "account not found",
                    "description": "x",
                    "detect": [{"kind": "text_present", "value": "y"}],
                }
            ]
        )


def test_unknown_field_is_rejected_not_ignored(artifact: Artifact) -> None:
    """Artifacts are hand-edited; a silently dropped typo is a wrong capability."""
    payload = json.loads(artifact.model_dump_json(exclude_none=True))
    payload["steps"][1]["targett"] = {}
    with pytest.raises(Exception):
        parse_artifact(payload)


# -- params -----------------------------------------------------------------


def test_param_coercion_by_declared_type() -> None:
    art = make_artifact(
        params=[
            ParamSpec(name="count", type="integer", description="n"),
            ParamSpec(name="amount", type="number", description="x"),
            ParamSpec(name="flag", type="boolean", description="b"),
            ParamSpec(name="when", type="date", description="d"),
            ParamSpec(name="who", type="string", description="s"),
        ],
        steps=[
            Step(id="s0", index=0, action=ActionType.NAVIGATE, value=ValueRef.of_literal("http://x/")),
        ],
        outputs=[],
        final_checkpoint=Checkpoint(
            description="done", assertions=[Assertion(kind="url_matches", value="x")]
        ),
    )
    bound = bind_params(
        art,
        {"count": "42", "amount": "1,234.50", "flag": "yes", "when": "2026-03-01", "who": 7},
    )
    assert bound == {
        "count": 42,
        "amount": 1234.5,
        "flag": True,
        "when": "2026-03-01",
        "who": "7",
    }


def test_param_violations_are_reported_together(artifact: Artifact) -> None:
    with pytest.raises(ParamValidationError) as exc:
        bind_params(artifact, {"account_id": "abc", "nonsense": 1})
    problems = exc.value.problems
    assert any("does not match" in p for p in problems)
    assert any("not a parameter" in p for p in problems)
    assert any("required" in p and "password" in p for p in problems)


def test_param_regex_violation_message_hides_sensitive_values() -> None:
    art = make_artifact(
        params=[
            ParamSpec(name="pin", type="string", description="pin", sensitive=True, pattern=r"\d{4}"),
            ParamSpec(name="account_id", type="string", description="a", required=False),
            ParamSpec(name="password", type="string", description="p", required=False, sensitive=True),
        ]
    )
    with pytest.raises(ParamValidationError) as exc:
        bind_params(art, {"pin": "hunter2000000"})
    joined = "\n".join(exc.value.problems)
    assert "hunter2" not in joined
    assert "[redacted]" in joined


def test_missing_required_param_fails_before_anything_else(artifact: Artifact) -> None:
    with pytest.raises(ParamValidationError, match="account_id"):
        bind_params(artifact, {})


# -- templating -------------------------------------------------------------


def test_render_template_substitutes_and_preserves_unknown_refs() -> None:
    assert render_template("id={{a}} and {{b}}", {"a": 5}) == "id=5 and {{b}}"


# -- the hard rule ----------------------------------------------------------

_BANNED = re.compile(
    r"\bplaywright\b|querySelector|query_selector|\bxpath\b|get_by_role\(|\.locator\(|css=",
    re.IGNORECASE,
)


def _code_tokens(source: str) -> list[tuple[int, str]]:
    """Source with comments and docstrings removed.

    Prose is allowed to name the thing it forbids -- the rule has to be written down
    somewhere -- so the scan looks at code and at ordinary string literals, which is
    where a real selector leak would actually live.
    """
    tree = ast.parse(source)
    docstrings: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            if isinstance(body[0].value.value, str):
                docstrings.add((body[0].lineno, body[0].col_offset))

    out: list[tuple[int, str]] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            continue
        if tok.type == tokenize.STRING and tok.start in docstrings:
            continue
        out.append((tok.start[0], tok.string))
    return out


def test_schema_package_is_mechanism_free(repo_root: Path) -> None:
    """No Playwright type, selector string, or import may appear anywhere in schema/.

    The artifact stores intent; the driver supplies mechanism. If a CSS selector
    leaks in here, desktop portability and cross-tenant reuse are both dead.
    """
    offences: list[str] = []
    for path in (repo_root / "capability" / "schema").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for lineno, text in _code_tokens(source):
            m = _BANNED.search(text)
            if m:
                offences.append(f"{path.name}:{lineno}: {m.group(0)!r}")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            for mod in mods:
                root = mod.split(".")[0]
                if root in {"playwright", "selenium", "pywinauto", "uiautomation"}:
                    offences.append(f"{path.name}:{node.lineno}: imports {mod}")
    assert not offences, "mechanism leaked into schema/:\n" + "\n".join(offences)
