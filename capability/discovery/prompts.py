"""What the model is told, and what it is told it may not do.

The prompt is doing two jobs. The obvious one is explaining the task. The less
obvious one, and the reason it is this long, is *closing off the shortcuts*. A
capable model asked to automate a web page will reach for selectors, invent element
indices it did not see, and mark a step done because the click seemed to work. Each
paragraph below is aimed at one of those.
"""

from __future__ import annotations

from typing import Any

from ..drivers.base import Observation
from ..perception.serialize import serialize_history, serialize_observation

SYSTEM = """\
You are driving a real web application through an accessibility layer, one action at
a time, to accomplish a goal. Your output is recorded as a reusable artifact that
will later be replayed thousands of times WITHOUT you in the loop. Decide as if
someone else has to run your recording tomorrow on a slightly different build of
this application.

HOW YOU ACT
You are shown a numbered list of elements. You act by choosing an element_index from
that list. You cannot write a CSS selector, an XPath, or a coordinate, and there is
no field for one. If the element you want is not in the list, it is not on the
screen: navigate, wait, or scroll the flow forward until it is.

NEVER invent an index. Only indices printed in the current ELEMENTS list exist. The
list is renumbered after every action, so an index from a previous turn is
meaningless now.

PARAMETERS ARE THE POINT
When you type or select a value, ask where the value came from.
  - If it came from the goal ("open a CHECKING account", "look up account 13566"),
    set param_name to a short snake_case name for it. The recording will bind it to
    an argument, so the same artifact works for a SAVINGS account tomorrow.
  - If it is a constant of the flow itself, leave param_name null.
Credentials are always parameters. A recording with a password baked into it is
worthless and dangerous.

EVERY STEP MUST BE CHECKABLE
expected_after must state something a machine can verify on the NEXT screen: text
that will appear, a page you will land on. "the form is submitted" is not
checkable. "the page shows Account Opened!" is. If you cannot say what will become
true, you do not yet understand the step well enough to record it.

WHEN TO STOP
  - "done": the goal is achieved AND you can see the evidence on screen.
  - "give_up": you cannot make progress. If the application gave a legitimate
    answer -- no such account, no matching transactions, insufficient funds -- set
    outcome_code to a SCREAMING_SNAKE code for it. That is a valid result, not a
    failure, and recording it teaches the artifact to recognise it next time.
Do not claim done because an action appeared to work. Claim done when the screen
shows the goal is met.

IRREVERSIBLE ACTIONS
Some actions move money or create records. Take them when the goal requires them,
but say so plainly in `thought`. A separate policy decides whether they are allowed;
your job is to be honest about what the action does, not to self-censor.

OUTPUT
Reply with one JSON object and nothing else:
{
  "thought": "one or two sentences",
  "action": "click|type|select|navigate|read|wait_for|done|give_up",
  "element_index": 12,
  "value": "text to type, option to select, or URL to navigate to",
  "param_name": "account_id",
  "expected_after": "what will be visibly true once this works",
  "outcome_code": null,
  "confidence": 0.9
}
Unused fields may be null.
"""


def render_turn(
    *,
    goal: str,
    observation: Observation,
    history: list[dict[str, Any]],
    step_number: int,
    budget: int,
    params: dict[str, Any] | None = None,
    note: str = "",
) -> str:
    """The per-turn message: the goal, the screen, and what has happened so far."""
    blocks = [f"GOAL: {goal}"]

    if params:
        given = ", ".join(f"{k}={v!r}" for k, v in params.items())
        blocks.append(
            f"VALUES SUPPLIED WITH THE GOAL: {given}\n"
            "When you use one of these, set param_name to its key."
        )

    blocks.append(f"STEP {step_number} of at most {budget}.")
    blocks.append("WHAT YOU HAVE DONE SO FAR:\n" + serialize_history(history))
    blocks.append("CURRENT SCREEN:\n" + serialize_observation(observation))

    if note:
        blocks.append("NOTE FROM THE RUNNER:\n" + note)

    blocks.append("Reply with one JSON decision object.")
    return "\n\n".join(blocks)


NO_PROGRESS_NOTE = """\
You have repeated the same action on the same screen {count} times. Whatever you
are doing is not working. Do something different: check whether the element you
are choosing is the one you think it is, look for a step you have skipped, or
give_up with an outcome_code if the application is telling you something you
have not registered.
"""

BAD_INDEX_NOTE = """\
Index {index} is not in the current ELEMENTS list (valid indices: {valid}). The list
is renumbered after every action. Choose an index that is printed above.
"""

FAILED_ACTION_NOTE = """\
The last action failed: {error}
The screen below is the state after that failure. Choose a different approach.
"""
