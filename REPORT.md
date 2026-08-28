# Report

## Architecture

A model explores an application once. Everything after that runs without a model. Exploration writes a typed, versioned artifact; the artifact is the capability; replay executes it deterministically; when replay cannot proceed it hands the same live browser session to a human rather than guessing or dying.

The submitted capability is live. Groq (`openai/gpt-oss-120b`) discovered `parabank.log_as_member_accounts` against `https://parabank.parasoft.com` in nine steps: log in, stay on Accounts Overview, read the first three account numbers and balances. Replay then ran that artifact with no model. Live replay was 9/9 steps, app-fingerprint similarity 1.0, values matching those three rows. Artifact plus discovery and replay evidence under `artifacts/` and `evidence/` are the only runs kept.

The rest is still demonstrable offline. `python scripts/demo.py` regenerates thirteen scenarios against a bundled ParaBank stand-in (no network, no Docker, no API key). That output is generated, not submitted. 241 tests pass, all offline.

Discovery is perceive (numbered accessibility list), decide one action, act, record. The recorder turns indices into a portable ladder and writes the artifact. Replay binds parameters, walks steps, resolves targets, checks checkpoints, and classifies the outcome. Both threads reach the UI through `SurfaceDriver`. Every action passes one choke point (control token, allowlist, risk policy), which Safety details.

## Artifact schema

A trace that you replay is unreviewable and works once. The recorder emits a document: declared parameters, declared outputs, per-step risk, a checkpoint after every action that changes something. You can read it, diff it, review it, and refuse it. `approval` starts at `draft`; nothing in the system promotes it.

The recorder must parameterise, not memorise. If discovery ran with `account_id=13566`, the artifact says `{"param": "account_id"}` everywhere that value appeared (typed values, target names, URLs). The offline runner discovers against 13566 and replays against 13788 with no model. A recording would have replayed 13566 twice and looked like it worked.

Every step carries an ordered list of ways to find its element, most portable first:

```
role_name  →  label  →  structural  →  dom_path  →  coordinates
```

Rung one is how a person would describe the control. Lower rungs are fallbacks; when one wins, the run succeeds and reports drift. Tests break rung one and assert a fall-through warning; break enough rungs and it fails cleanly. Element fingerprints (role, name, region) are compared to whatever resolved, so a still-matching selector that now points at something else is visible. Fingerprints are never used to locate.

An ambiguous rung (two matches) escalates rather than picking the first, which is how automation clicks the wrong "Delete". An exhausted ladder escalates too: the control is gone, and a person on the live session may still find it. With nobody on call the run writes an intervention request and stops, same as a risky step.

Checkpoints state what must become true (text present, URL matches), not that the click happened. A checkpoint is recorded only if it was true on the following screen.

## Determinism & error handling

`capability/replay/` imports no LLM client. A test walks that package's imports to prove it. Without the test, the boundary decays the first time someone adds a "just ask the model" fallback. A production caller must get the same behaviour every time; a model in the loop is a different system. Same artifact and parameters produce the same steps, rungs and outputs. A discovered fixture artifact is validated, then executed against a different parameter with no model in the process.

Four outcome classes, in a fixed order:

| class | meaning | example |
| --- | --- | --- |
| `BUSINESS_OUTCOME` | the application said no, and the artifact predicted this answer | no transactions in range |
| `RECOVERABLE` | a known nuisance the artifact knows how to clear | interstitial over the target |
| `ESCALATE` | safe but stuck | ambiguous target, risky step unattended |
| `HARD_FAILURE` | everything else | session expired, application 500 |

Business outcomes are first so a declared answer is never a failure. "No transactions" is the correct output of a working capability; calling it an error pages someone at 3am for a customer who has none. Exit codes `0` and `2` are therefore distinct and both successes. Recoverable errors retry up to twice per step and five times per run, then reclassify. Each class is reached by an injected fault, because an unexecuted error path is a claim.

## Heterogeneity & multi-tenant

The artifact stores intent (role, name, region, row/column), not a Playwright script. A test scans `capability/schema/` for mechanism words and fails if "Playwright", "XPath" or "CSS" appear. The driver below `SurfaceDriver` supplies the mechanism. One perception model (accessibility tree: role plus accessible name) and a driver swap is the web-to-desktop story.

`drivers/desktop_stub.py` maps that interface onto Windows UI Automation in comments only. `ControlType` is role, `Name` is accessible name, `AutomationId` is a stable handle with no web equivalent, control patterns are the verbs. The ladder and resolver are reused; only rung implementations change. Coordinates are a last-rung pixel fallback for surfaces with no accessibility tree (canvas, iframe contents, custom widgets). The web driver refuses that rung rather than clicking a point. The stub would honour it via `ElementFromPoint`. Neither a pixel driver nor a working UIA driver is built. The seam is the interface plus the mechanism-free test.

Multi-tenant reuse is the same vendor product under many customer skins (renamed buttons, extra columns, a different login label), not a different application. The design is a base capability plus a thin overlay that patches only the targets and labels that differ, not a re-record of the flow. The schema already has `base_capability_id` and `overrides`; overrides without a base are rejected. Replay does not load the base and apply the patch. There is no catalog that stores or composes them. That merge is design, not built. Until it is, portable rungs (`role_name`, `label`, `row_where`) plus parameters (`{{account_id}}`) are how one artifact is meant to travel. A tenant whose "Log In" is "Sign in" still needs a re-record or an overlay that does not yet execute.

Per-tenant and per-version drift is detected, not guessed. Before any step, replay compares the live `app_fingerprint` (title and landmark names) to the one on the surface; a mismatch is a warning, or a hard refusal under `--strict-fingerprint`. During the run, each resolved element is checked against its recorded fingerprint, and falling to a lower rung is itself a warning. The run continues unless `--strict-fingerprint` is set. Warnings live on that run's evidence. They do not accumulate against the artifact.

## Escalation & handoff

A stuck run does not die and does not restart. It writes an intervention request, releases a control token, and either blocks (`--operator console`) or exits escalated (`--operator none`, the default). The human runs `capability attach --session ws://...` and gets Chrome's DevTools protocol connection to the same browser: same cookies, same half-filled form, same session. They fix it and hand control back. The engine re-perceives, retries the paused step once, and continues.

Control is a state machine with explicit transitions, not a boolean. While a human holds the token, an automation action raises `NotHoldingControl`. That prevents both parties typing into the same field, which is worse than either failing alone.

Two details showed up only in a live handoff. The route guard must suspend, or the operator is blocked by the automation's allowlist while the automation is paused and cannot lift it. `current_location()` must read `document.location.href`; Playwright's cached `page.url` does not see navigation a human performed.

## Safety

Every action, discovery or replay, goes through `SurfaceDriver.guarded`: control token, then allowlist, then risk policy.

The allowlist is domains, URL path patterns and action types, enforced at that choke point and as a browser route guard (an in-page redirect or form post is a navigation nobody called `navigate()` for). It fails closed. Live ParaBank is an allowed origin; `admin.htm` and `db.htm` are denied.

Risk comes from `config/risk_policy.yaml`, not the model. A submit-shaped action that no rule matched defaults to risky. A risky step in `--mode unattended` escalates rather than proceeding.

Declared-sensitive parameters are redacted structurally, by identity, before anything is written; regexes catch what was never declared. That covers every text path to disk (run log, result, model transcript). Tests grep evidence for the password. Redaction does not reach pixels. A screenshot of an account number contains that account number. Treat evidence as carrying whatever the screen carried.

## Cuts

- **The live artifact is still identity-shaped.** Balances are located by column and row (`Balance*`, nth 0/1/2), which survives the amount changing. Account numbers are located first by the literal accessible name (`12345`, `12456`, `12567`) because the recorder treats a unique non-currency name as an identity, the same way it treats "Log In". Replay therefore follows those three accounts, not whoever is in the first three rows if the table reorders. Output names are slugged from leftover cell labels (`12345_2300_00_0_00`), not `account_1` / `balance_1`.
- **Live discovery is rate-limited.** Groq 429s during a longer walk made the loop look stuck and escalate. The submitted run is the short goal (top 3 rows) that finished in nine steps. The public site is also flaky on first navigation.
- **Discovery is only as good as the perception layer.** The model sees a numbered list from the accessibility tree. Canvas UIs, custom widgets with no roles, and anything inside an iframe are invisible. It would not fail loudly. It would explore a page it cannot see and give up.
- **Accessibility tree first is partly aspirational.** Legacy pages often declare no label, so the driver reads the caption a person sees (preceding block, cell to the left). A screen reader on that control would announce nothing. Without the inference those fields have no name and the ladder falls to a CSS path. The name is the driver's, not the application's. Candidates carry `name_inferred`; `validate` warns.
- **Recovery is bounded, not single-shot.** Retries cap at twice per step and five per run (`MAX_RETRIES_PER_STEP` / `MAX_RETRIES_PER_RUN`). Nothing backs off. A nuisance that keeps returning fails loud.
- **Redaction does not reach pixels.** Text is scrubbed on every path to disk. A screenshot still shows whatever was on the screen.
- **The desktop driver is a stub.** The seam is the interface and the mechanism-free test, not a working UIA implementation.
- **No catalog.** Artifacts are files. `base_capability_id` / `overrides` are schema fields without a merge engine. There is no versioning policy beyond the `v1` in the filename, and no migration story when the schema version changes beyond refusing to load it.

What I would do next, in order:

1. Make table cells generic: skip `role_name` of the cell text, lead with `row_where` plus `nth`, and name outputs from column and row. Then "first three accounts" survives reordering; "account `{{account_id}}`" stays a parameter when that is the goal.
2. Make drift actionable. A warning today is a line in a log. It should accumulate against the artifact so "this capability is decaying" is a query, not archaeology.
3. Re-discovery on hard failure: when an artifact fails the same way twice, hand the goal back to a model with the failure as context and propose `v2` as a diff for review.
4. Recovery with backoff on top of the existing per-step and per-run caps.
5. Implement overlay merge: load the base, apply per-tenant `overrides` to named steps, and keep the catalog that makes that the default way a second tenant is onboarded.
