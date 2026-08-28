# MERIDIAN CORE adapter notes
#
# This file is the coupling log the write-up quotes. Adapter + config unless a
# CORE-CHANGE NOTE says otherwise.

## CORE-CHANGE NOTE 1 — `ValueRef.kind: "context"`

**What in the core is insufficient, and why this target exposes it**

A MERIDIAN CORE posting form carries a hidden per-transaction token (`input[name=_token]`)
that must be read off the page and submitted with the form. That is a value produced
mid-run and consumed later in the same run. The artifact schema's `ValueRef` only
had `kind: "literal"` and `kind: "param"`. A literal would freeze the token (wrong:
it changes every run). A param would make the caller supply it (wrong: the caller
must never see the UI). Read steps logged the text and discarded it. There was no
run-context map.

**Smallest possible change**

Additive, schema 1.0 kept:

1. `ValueRef.kind` gains `"context"` with field `context: str` (the id of a prior
   `read` step). Old artifacts that only use `literal`/`param` still parse.
2. Replay stores each `read` result in `ReplayEngine._context[step.id]`.
3. `_value_of` resolves `kind: "context"` from that dict. Missing key is a hard
   failure (the read did not happen).
4. Artifact validation: a context key must be the id of a prior read step.
5. The token is registered with the redactor and never written to the run log.

No change to replay control flow beyond "read now writes a dict the next step can
read". No change to the resolver ladder, `SurfaceDriver`, classifier taxonomy, or
the control-token machine.

**Additive or breaking**

Additive. `extra="forbid"` artifacts without a `context` field are unchanged.

**Coupling this reveals**

The step model assumed every typed value was either a constant of the flow or a
caller argument. A value that the *application* mints during the run did not have
a home. Legacy-host CSRF/transaction tokens are exactly that. The core was one
value-source kind away from expressing it; the alternative (special-casing tokens
in the engine) would have been a worse coupling.

## CORE-CHANGE NOTE 2 — none for role gating

Role is **not** a core change. `RoleGate` is a new `ActionGate` installed on the
existing driver choke point. It raises the existing `RiskBlocked`, which the
classifier already maps to ESCALATE. Risk policy YAML gained a `role_gates:` list
that `RiskPolicy.load` ignores (unknown top-level keys). Teller Place Hold is
refused before the click.

## Grey area (driver, no interface change)

1. **Hidden inputs.** `_visible` dropped `input[type=hidden]`, so a `dom_path` of
   `input[name='_token']` resolved to nothing. `find_candidates` for `dom_path` now
   keeps hidden inputs. `SurfaceDriver` signatures are unchanged.
2. **Legacy table headers.** MERIDIAN share tables use `<tr class="lbl"><td>` not
   `<th>`. Perception `tableMeta` now treats that row as headers so column-based
   structural rungs work. Same methods, same signatures.
3. **Caption inference** was already in the web driver (cell to the left / preceding
   block). Operator ID, Value, Amount, Memo all depend on it.
4. **TYPE on hidden inputs.** Playwright's `Locator.fill()` refuses `type=hidden`
   even with `force=True`. Token TYPE still goes through `act()`; the driver sets
   `el.value` via `evaluate` for hidden inputs only. No new interface method.
5. **SELECT by share-id prefix.** MERIDIAN share `<option>` text is
   `100987-S0001 - Regular Shares ($14.00)` (id + product + live balance). Recorded
   params are the id. Exact `select_option(label=)` / `(value=)` each wait the
   full timeout and miss. SELECT still goes through `act()`; after a short exact
   try the driver picks the option whose value or label starts with the id.

## Not core changes

- `capability/adapters/meridian/*` allowlist, risk, outcomes, RoleGate, one-shot
  `?inject=` QueryInjector.
- `replay()` optional `allowlist` / `risk_policy` / `injector` kwargs (the engine
  loop is the same; the wrapper passes different config objects).
- MCP server, chatbot, dashboard.
- Hand-authored artifacts under `artifacts/meridian/`.
- Inquiry-form checkpoint is `MEMBER INQUIRY / SELECTION` plus `Search by:`, not
  `MEMBER INQUIRY`. Visible-text checks are case-insensitive; the chrome nav
  "Member Inquiry" is on every signed-on page, including the 503 interstitial.
  A looser check would pass on maintenance and skip the declared recoverable.

## Seams (named, intentional)

- Artifacts are hand-authored from a live walk, not Groq-discovered. Same schema.
- Chatbot tool-selection uses Groq when it answers; the regex fallback is always
  wired (`--fallback` or `MERIDIAN_FALLBACK=1`) when the model is unavailable.
- Dashboard is static HTML over `runs.json` + evidence dirs.
- Sign-on is embedded opening steps, not a composed capability.
- Supervisor Place Hold in attended mode proceeds (a watching human is the confirm).
  Teller is actually blocked and escalated.
- One-shot query inject (`QueryInjector`) so a 503 maintenance retry is not doomed
  to re-inject. The *fault* is still the target's `?inject=`.
- `/settings` is denylisted. Capabilities do not reconfigure the host.

## Cuts

- Session-timeout re-login is not implemented; a 440 leaves the next step to
  escalate on an exhausted ladder or fail the checkpoint.
- No composed `sign_on` capability.
- Chatbot is the left pane at `http://127.0.0.1:8765/` (`POST /api/chat` ->
  `turn()` -> `invoke()`). The CLI client still exists. The page does not
  bypass replay; it only chooses the tool.
- Discovery against MERIDIAN CORE was not re-run (Groq 429s).
