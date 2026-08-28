# Adapting the core to MERIDIAN CORE

Someone types into chat, a recorded capability replays against
`https://web-sample.interface-hiring.com`, a structured result comes back, and an
exceptional path (including escalation) is reported cleanly. This is what that took.

## 1. What adapting actually took

Almost all of it was an adapter, YAML, and six hand-authored artifacts. The replay
loop, resolver ladder, classifier taxonomy, and control-token machine were not
rewritten.

**CORE-CHANGE NOTE 1 — `ValueRef.kind: "context"` (additive, schema 1.0 kept).**
Posting forms carry a hidden per-transaction `input[name=_token]`. That value is
minted mid-run. `ValueRef` only had `literal` (would freeze the token) and `param`
(would make the caller supply UI). Read steps logged text and discarded it. The
smallest change: `kind: "context"` names a prior `read` step; replay stores
`_context[step.id]`; `_value_of` resolves it; missing key is a hard failure; the
token is redacted and never written to the run log. Coupling this reveals: the step
model assumed every typed value was a constant or a caller argument. A CSRF token
is neither.

**CORE-CHANGE NOTE 2 — none for role.** `RoleGate` is an `ActionGate` on the existing
driver choke point. It raises `RiskBlocked`, which the classifier already maps to
ESCALATE. Teller Place Hold is refused *before* Continue, not after a 403.

Grey-area driver help (same `SurfaceDriver` signatures): `dom_path` keeps hidden
inputs; TYPE on `type=hidden` sets `el.value` via `evaluate` (Playwright `fill()`
refuses them); `tableMeta` treats `<tr class="lbl">` as headers; SELECT matches a
share id as a prefix of `100987-S0001 - Regular Shares ($14.00)`.

## 2. Capabilities as an API

Each artifact is one MCP tool (`meridian.check_member_balance` →
`meridian_check_member_balance`). `tools/list` is generated from typed `params`;
selectors and `_token` never appear in the schema. `tools/call` is `invoke()` →
`replay()`. The result is structured content, not a stack trace:

`status`, `ok`, `outputs`, `outcome`, `failure`, `run_id`, `evidence_dir`,
`intervention_ref`, `summary`.

`success` and `business_outcome` are both tool results (`ok` true / outcome set).
`escalated` and `failed` carry `failure` plus evidence. `list_capabilities` is the
catalog (id, version, params, outputs, risky steps, required role).

MCP is the agent contract. The dashboard is a thin HTML client: `POST /api/chat`
chooses a tool (Groq, else regex) and calls the same `invoke()`. `GET /api/runs`
reads evidence. Neither wrapper opens a browser or installs its own guardrails.

## 3. Driving the legacy UI, and exceptional states

Caption inference (cell to the left) names Operator ID, Value, Amount, Memo. The
token is `read` into context (`txn_token`) and typed back before Continue and
before Post. Checkpoints assert confirmation text (`FUNDS TRANSFER`, `CONFIRM
ACCOUNT HOLD`, `Search by:`), not that a click happened. Inquiry checkpoints use
`MEMBER INQUIRY / SELECTION` plus `Search by:` so the chrome nav “Member Inquiry”
cannot pass on a 503 page.

The four-class taxonomy did not change:

| live signal | class |
|---|---|
| 999999 / “No member records matched” | BUSINESS_OUTCOME `MEMBER_NOT_FOUND` |
| bad email / “Please correct” | BUSINESS_OUTCOME `VALIDATION_REJECTED` |
| overdraw | BUSINESS_OUTCOME `INSUFFICIENT_FUNDS` |
| `?inject=maintenance` (one-shot) | RECOVERABLE: dismiss Continue, retry, succeed |
| `?inject=server` | HARD_FAILURE |
| teller Place Hold | ESCALATE via RoleGate, before the click |

`QueryInjector` adds `?inject=` on the first `/members` document only. A retry must
not re-inject, or the recoverable budget looks like a crash.

## 4. Safety, evidence, escalation on the new path

Every action still goes through `SurfaceDriver.guarded`: control token, allowlist,
risk policy, RoleGate. Allowlist is `web-sample.interface-hiring.com` only; `/settings`
is denied. Passwords, `_token`, and inject query values are redacted on every text
path to disk. Screenshots still show the screen; evidence directories are treated
as carrying PII.

Each run writes `run.jsonl` (append-only events), `result.json` (the verdict, every
finished run), `steps/*.png`, and `trace.zip`. Escalation writes
`intervention_request.json` with `session_ref`. Dashboard chat is attended by default
(teller hold stops; transfers post). Check **Ask me before irreversible clicks** to
run unattended with an on-page Resume/Abort (same as CLI `r`). After Resume, the live
risk gate treats that click as attended so Post Transfer can fire. Do not click the
paused button yourself. Wrappers still only call `replay()`.

## 5. Cuts, and what is next

Not built: 440 idle re-login; a composed `sign_on` capability (sign-on is embedded
opening steps); Groq discovery of these artifacts (hand-walked; 429s already showed
up on ParaBank); chat history back to Groq.

Next, in order: compose sign-on so a 440 is a recoverable re-login rather than
ladder exhaustion; overlay merge so a second credit-union skin is params plus labels,
not six new artifacts.

```
python -m capability.dashboard.app          # http://127.0.0.1:8765/
python -m capability.mcp.server
python -m capability.adapters.meridian.live_check balance
```

Demo lines: check balance `100234`; not found `999999`; last name Johnson; transfer
`1 from 100987-S0001 to 100987-MMKT-3 for 100987`; open share `102777`; update
`103001`; teller hold `101555`; hold as `super1`.
