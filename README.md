# Computer-Use Automation System

A model explores an application once and writes down what it did. What it wrote down is a
typed, versioned **capability artifact**. From then on the capability runs from that
artifact with no model in the decision loop, and when it cannot proceed it stops and hands
the same live browser session to a human.

Three ideas hold the system up:

- **The model discovers.** Exploration is the only place an LLM appears. It reads a
  numbered list of what is on screen and answers with one action at a time.
- **The artifact is the capability.** Not a transcript, not a script. A reviewable JSON
  document with declared parameters, declared outputs, per-step risk, a machine-checkable
  checkpoint on every step that changes something, and one on the run as a whole.
- **Replay is deterministic.** The replay engine imports no LLM client, and a test
  enforces that. The same artifact and the same parameters do the same thing.

## Submitted run

The recorded capability is **log in as john, stay on Accounts Overview, and read the
account number and Balance of the first 3 rows**.

| | |
| --- | --- |
| Artifact | `artifacts/parabank.log_as_member_accounts.v1.json` |
| Parameters | `params-login.json` (`username` / `password` only) |
| Discovery | `evidence/discovery-20260819T233525-8169b3` — Groq `openai/gpt-oss-120b`, live ParaBank, 9 steps, status `recorded` |
| Replay | `evidence/replay-success-20260819T233946-17582a` — same artifact, no model, 9/9 steps |

Replay outputs (names are messy; the **values** are the first three overview rows):

| Row | Account | Balance |
| --- | --- | --- |
| 1 | `12345` | `-$2300.00` |
| 2 | `12456` | `$10.45` |
| 3 | `12567` | `$100.00` |

Do not ship `.venv` or `.env` (the Groq key lives in `.env`).

## Quick start

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows; use bin/activate elsewhere
pip install -e ".[dev,llm]"          # drop `llm` if you only want replay
playwright install chromium
```

Replay the submitted artifact against live ParaBank. Prefer `--params-file`; PowerShell
strips the quotes out of inline JSON.

```bash
capability replay --artifact artifacts/parabank.log_as_member_accounts.v1.json --params-file params-login.json --verbose
```

```
SUCCESS | parabank.log_as_member_accounts v1 | 9/9 steps
  output   : account_balance_available_amount = 12345
  output   : balance = -2300.0
  output   : 12345_2300_00_0_00 = 12456
  output   : balance_2 = 10.45
  output   : 12456_10_45_10_45 = 12567
  output   : balance_3 = 100.0
  evidence : evidence/replay-success-...
```

Validate without opening a browser:

```bash
capability validate --artifact artifacts/parabank.log_as_member_accounts.v1.json
```

Re-discover the same goal (needs a key in `.env`; unset any exported `GROQ_API_KEY` first,
or it beats the file):

```bash
capability discover --url https://parabank.parasoft.com/parabank/index.htm --params-file params-login.json --goal "Log in as the member. On Accounts Overview, stay on that page and read only the first 3 rows of the accounts table: for each of those 3 rows, read the account number and the Balance. Do not click into an account. Do not read more than 3 accounts. Then done."
```

## Offline suite

Everything except live `discover` / live `replay` runs with no network, no Docker, and no
API key. The bundled ParaBank stand-in is `fixtures/parabank/`. Pytest and `scripts/demo.py`
use `tests/fixtures/parabank.read_account_activity.v1.json` — a fixture-only artifact with
an `account_id` parameter, not the submitted live flow.

```bash
pytest                            # 241 tests, all offline
python scripts/demo.py            # writes examples/offline-demo/ (not part of the submission)
```

`--inject` still works against the fixture artifact, because an error path nobody has
executed is a claim. That artifact also declares `account_id`; the submitted live one
does not, and extra keys are rejected.

## Configuration

There is almost none, deliberately. `replay`, `validate`, `attach` and `fixture` read no
environment at all, and `scripts/demo.py` runs the entire system — discovery included —
with nothing configured.

The only environment that matters is a key for `discover`, and only when you want a real
model rather than the offline decision script. Copy `.env.example` to `.env` and set one
key; the `.env` is read from the working directory, and **anything already exported wins
over it**. `LLM_PROVIDER` and `LLM_MODEL` are optional overrides for the same choices as
`--provider` and `--model`.

| provider | key | default model |
| --- | --- | --- |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-3-5-sonnet-latest` |
| `openai` | `OPENAI_API_KEY` | `gpt-4o` |
| `groq` | `GROQ_API_KEY` | `openai/gpt-oss-120b` |

`groq` reaches any OpenAI-compatible endpoint through the same client, so vLLM, Ollama and
the rest are a `base_url` away. Name a plain model rather than `groq/compound`: Compound
adds server-side web search and code execution, and discovery wants neither — the model is
told that only the elements on the current screen exist, and a tool that can go read about
the application elsewhere works directly against that.

Pick the strongest model you have rather than the cheapest. Discovery runs **once per
capability** and replay never calls a model at all, so the model cost is paid once while
its judgment — particularly the checkpoint it writes for each step — is frozen into an
artifact that then runs unattended thousands of times.

Behaviour lives in `config/*.yaml` and on the command line, not in environment variables,
so that "what policy was this run under?" is answerable from the artifact, the config and
the run log rather than from someone's shell.

## The four commands

| command | what it does | needs a model |
| --- | --- | --- |
| `discover` | explores an application and records an artifact | yes |
| `replay` | executes a recorded artifact | no |
| `validate` | checks an artifact without opening a browser | no |
| `attach` | joins the live session of a run that asked for help | no |

`fixture` serves the offline stand-in so all four can be exercised with nothing installed.

Exit codes are meaningful, because a capability is invoked by software, not only by
people: `0` success, `2` business outcome, `3` escalated, `1` hard failure, `4` bad
invocation. `0` and `2` are both successes — the difference is whether the answer was
"here it is" or "there is nothing to return", and a caller can branch on it without
parsing text.

## What an artifact looks like

```jsonc
{
  "id": "type_username",
  "index": 1,
  "action": "type",
  "target": {
    "description": "the Username field in the login form",
    "candidates": [                       // tried in order, most portable first
      {"strategy": "role_name", "role": "textbox", "name": "Username", "confidence": 0.95},
      {"strategy": "label",     "label": "Username",                   "confidence": 0.85},
      {"strategy": "dom_path",  "raw": "input[name='username']",       "confidence": 0.4}
    ],
    "fingerprint": {"role": "textbox", "name": "Username", "tag": "input"}
  },
  "value": {"kind": "param", "param": "username"},  // never a literal from a parameter
  "risk": "safe"
}
```

The candidate ladder is the durability story. Rung one is how a person refers to the
control ("the textbox labelled Username"); the last rung is a CSS path, recorded only as a
fallback and reported as drift when it is the rung that wins. Fingerprints let a run notice
that it landed on something different from what was recorded even when a selector still
matches.

Checkpoints hang off the steps that change something, and say what must become true rather
than that the click happened:

```jsonc
"checkpoint": {
  "description": "the member is logged in and looking at their accounts",
  "assertions": [{"kind": "text_present", "value": "Accounts Overview"}]
}
```

### Where a target's name comes from

Rung one leans on an element's accessible name, and legacy applications frequently publish
none. Live ParaBank labels its login fields like this — no `<label>`, no `for`, no
`aria-label`, no placeholder:

```html
<p><b>Username</b></p>
<div class="login"><input type="text" name="username"></div>
```

The driver reads the caption a person plainly sees, from the preceding block or from the
table cell to the left. Without that the field has no name at all, the model has to guess
which unlabelled box is the password, and the ladder drops straight to the brittle rung.

But that name is not one the application ever declared — a screen reader announces the same
control as unlabelled — so the artifact says so rather than presenting it as published:

```jsonc
{"strategy": "role_name", "role": "textbox", "name": "Username", "name_inferred": true}
```

It is advisory and changes no matching behaviour. `capability validate` warns on any step
that leads with an inferred name, next to the warning for one that leads with a CSS path.

## How the pieces fit

```
                    discovery (LLM)                    replay (no LLM)
                    ───────────────                    ───────────────
  goal ──▶ perceive ──▶ decide ──▶ act ──┐         params ──▶ bind ──▶ step loop
              ▲                          │                              │
              └──────────────────────────┘                     resolve ladder
                          │                                            │
                     recorder ──▶ artifact.json ──────────────▶  act + checkpoint
                                                                       │
                                                              classify outcome
                                                                       │
                              ┌────────────────────────────────────────┤
                     BUSINESS_OUTCOME   RECOVERABLE   ESCALATE   HARD_FAILURE
                                                          │
                                                     handoff ──▶ human, same session
```

Both threads reach the browser through one interface, `SurfaceDriver`, and every action
passes a single choke point where the allowlist, the risk policy and the control token get
their say. `desktop_stub.py` implements that interface against Windows UIA in comments
only — it exists to prove the seam is real, since nothing above it mentions Playwright.
A test scans the schema package for mechanism words and fails if any appear.

## The four things that can happen

Classification order is fixed, and the order is the design:

1. **BUSINESS_OUTCOME** — the application said no, and the artifact declared that answer
   in advance. "No transactions in range" is not a bug. Checked first, so a declared
   answer can never be reported as a failure.
2. **RECOVERABLE** — a known nuisance the artifact knows how to clear, like an
   interstitial over the target. Retried up to twice per step (five per run), then
   reclassified.
3. **ESCALATE** — the run is safe but stuck: an ambiguous target, a risky step in
   unattended mode, a blocked action. Stop and ask.
4. **HARD_FAILURE** — everything else. Fail loudly with evidence.

`--inject` takes `interstitial`, `session_timeout`, `slow_load`, `server_error` or
`element_missing`, and is repeatable.

## Guardrails

- **Allowlist** — domains, URL path patterns and action types, enforced at the driver's
  choke point *and* as a browser route guard, so an in-page redirect cannot leave the
  permitted origin either. Fails closed: nothing is permitted unless it is listed.
- **Risk policy** — every step carries a risk level. Anything submit-shaped that no rule
  matched defaults to risky. A risky step in `--mode unattended` escalates rather than
  proceeding.
- **Redaction** — declared-sensitive parameters are redacted structurally, by identity,
  before anything is written; regex patterns catch what was never declared. It applies to
  every text path to disk: the run log, the result, the model transcript. It does **not**
  reach pixels — a screenshot of a page showing an account number contains that account
  number, so treat evidence directories as carrying whatever was on the screen.

Configuration lives in `config/` as three YAML files a reviewer can read without reading
any Python.

## Escalation

A run that stops does not die. It writes an intervention request, releases a control token,
and waits. The human attaches to **the same live browser session** over CDP:

```bash
capability attach --session ws://127.0.0.1:9222/devtools/browser/...
```

The control token is a state machine, not a flag: while a human holds it, automation
attempting an action raises rather than racing them for the keyboard. On resume, the engine
re-perceives, retries the step once, and carries on — the run continues rather than
restarting.

Default `--operator none` writes the intervention and exits `escalated`. Pass
`--operator console` to block in the replay terminal until a human types `r`.

## Layout

```
capability/     schema, drivers, perception, discovery, replay, safety, escalation, evidence
config/         allowlist.yaml, risk_policy.yaml, redaction.yaml
artifacts/      parabank.log_as_member_accounts.v1.json   (the submitted capability)
evidence/       live Groq discovery + deterministic replay of that capability
params-login.json  john / demo for the submitted artifact
fixtures/       offline ParaBank stand-in
tests/          241 offline tests; fixtures/ holds the pytest-only artifact
scripts/demo.py regenerates examples/offline-demo/ (not submitted)
```

`REPORT.md` covers the design decisions, what was verified, and where the limits are.
