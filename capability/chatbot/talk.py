"""Conversational intents. No browser, no tools, no guardrail bypass.

This layer can greet, refuse, and list what is allowed. It cannot invent a
capability. Anything that mutates MERIDIAN still has to go through replay.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


WHAT_I_CAN_DO = (
    "I can check a member's balance, look someone up by last name, transfer funds, "
    "open a new share, update a member's email/phone/address, or place an account hold. "
    "A teller hold stops for a supervisor; I will not push past that. "
    "I will not open System Settings or click around the host on my own."
)

WHAT_ELSE = (
    "Want me to look someone up, move money, open a share, update contact info, or place a hold?"
)


@dataclass
class ChatIntent:
    kind: str  # greet | help | thanks | refuse | chat
    reply: str


_GREET = re.compile(
    r"^\s*(hi|hello|hey|yo|howdy|good\s+(morning|afternoon|evening))\b",
    re.I,
)
_THANKS = re.compile(r"^\s*(thanks|thank you|thx|cheers|appreciate it)[\s!.?]*$", re.I)
_ACK = re.compile(
    r"^\s*(ok(ay)?|cool|nice|got it|great|awesome|sure|sounds good|perfect)[\s!.]*$",
    re.I,
)
_HOW = re.compile(
    r"^\s*(how are you|how's it going|how are things|how's your day|you good)\b",
    re.I,
)
_WHO = re.compile(
    r"\b(who are you|what are you|what's your name|what do you do)\b",
    re.I,
)
_HELP = re.compile(
    r"\b("
    r"help|what\s+can\s+you\s+do|what\s+else(\s+can\s+you\s+do)?"
    r"|what\s+are\s+you\s+(able|allowed)\s+to"
    r"|capabilities|what\s+do\s+you\s+(support|handle)"
    r"|anything\s+else"
    r")\b",
    re.I,
)
_OFF_CATALOG = re.compile(
    r"\b("
    r"system\s+settings|/settings|delete\s+(the\s+)?member"
    r"|wire\s+to|send\s+(an?\s+)?email|please\s+email"
    r"|change\s+password"
    r"|give\s+me\s+(the\s+)?(token|password|selector)"
    r"|show\s+me\s+(the\s+)?(token|dom|selector)"
    r")\b",
    re.I,
)
_JOB = re.compile(
    r"\b(balance|transfer|hold|open|update|last\s*name|member\s+\d)\b",
    re.I,
)


def intent(text: str) -> ChatIntent | None:
    """A talk-only turn. None means this might still be a capability request."""
    text = (text or "").strip()
    if not text:
        return ChatIntent(
            "help",
            "Hey — tell me who you need or what you want done. " + WHAT_I_CAN_DO,
        )
    if _GREET.match(text) and not _JOB.search(text):
        return ChatIntent(
            "greet",
            "Hey. I am the operator chat for MERIDIAN CORE — I run the recorded "
            "teller flows; I do not wander the screens myself. " + WHAT_I_CAN_DO,
        )
    if _THANKS.match(text):
        return ChatIntent("thanks", "Anytime. " + WHAT_ELSE)
    if _ACK.match(text):
        return ChatIntent("chat", "Alright. " + WHAT_ELSE)
    if _HOW.match(text) and not _JOB.search(text):
        return ChatIntent(
            "chat",
            "Doing fine — ready when you are. " + WHAT_ELSE,
        )
    if _WHO.search(text) and not _JOB.search(text):
        return ChatIntent(
            "chat",
            "I sit in front of MERIDIAN CORE and run the capabilities we actually "
            "recorded. Think of me as the operator, not a free-roaming agent. "
            + WHAT_I_CAN_DO,
        )
    if _OFF_CATALOG.search(text):
        return ChatIntent(
            "refuse",
            "No — I will not do that. It is off the recorded list, and I am not "
            "going to improvise clicks to get there. " + WHAT_I_CAN_DO,
        )
    if _HELP.search(text) and not _JOB.search(text):
        return ChatIntent(
            "help",
            "Sure. " + WHAT_I_CAN_DO + " Just say it in plain language, like "
            "“check the balance for member 100234” or “find member by last name Johnson.”",
        )
    return None


def _money(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return f"${value:,.2f}"
    text = str(value).strip()
    return text


def speak(result: dict) -> str:
    """Turn a ReplayResult-shaped payload into a conversational reply."""
    status = result.get("status")
    outputs = result.get("outputs") or {}
    outcome = result.get("outcome") or {}
    failure = result.get("failure") or {}

    if status == "success":
        bits: list[str] = []
        name = outputs.get("member_name")
        number = outputs.get("member_number")
        if number and name:
            bits.append(f"Found them — member {number} is {name}.")
        elif name:
            bits.append(f"That is {name} on the record.")
        if "balance" in outputs:
            share = outputs.get("share_id")
            bal = _money(outputs.get("balance"))
            st = outputs.get("status")
            extra = f"First share {share} shows {bal}" if share else f"Balance is {bal}"
            if st:
                extra += f", status {st}"
            extra += "."
            bits.append(extra)
        elif outputs.get("share_id") and "balance" not in outputs:
            bits.append(f"New share id is {outputs['share_id']}.")
        conf = outputs.get("confirmation")
        if conf:
            bits.append(str(conf).rstrip(".") + ".")
        if not bits:
            bits.append("That went through.")
        bits.append(WHAT_ELSE)
        return " ".join(bits)

    if status == "business_outcome":
        code = (outcome.get("code") or "OUTCOME").upper()
        if code == "MEMBER_NOT_FOUND":
            return (
                "MERIDIAN came back empty — no member matched that search. "
                "That is a real answer from the host, not a crash. "
                "Want to try another number or last name?"
            )
        if code == "VALIDATION_REJECTED":
            return (
                "The host would not save it. It asked me to correct a field "
                "(usually the email). I left it there instead of forcing it. "
                "Want to try again with a valid address?"
            )
        if code == "INSUFFICIENT_FUNDS":
            return (
                "The source share does not have enough available balance, so I did not post. "
                "Want a smaller amount, or a different share?"
            )
        if code == "INVALID_CREDENTIALS":
            return "Sign-on was rejected. Check the operator id and password and I can try again."
        desc = outcome.get("description") or "the host returned a declared outcome"
        return f"The host answered {code}: {desc} That is a result, not a crash. {WHAT_ELSE}"

    if status == "escalated":
        msg = (failure.get("message") or "").lower()
        if "hold" in msg or "supervisor" in msg:
            return (
                "I stopped before Continue. Place Account Hold is supervisor-only, "
                "and this run signed on as a teller. The page should still show "
                "PLACE ACCOUNT HOLD with RESTRICTED FUNCTION — SUPERVISOR OVERRIDE REQUIRED. "
                "Say it again as super1 if you want me to finish it."
            )
        return (
            "Safety policy raised this as a risk, so I am handing it off. "
            "I will not click through it myself. "
            + WHAT_ELSE
        )

    msg = failure.get("message") or "the run did not finish"
    return (
        f"I stopped. Something on the host did not match the recording: {msg} "
        "I am not going to improvise extra clicks to get around it. " + WHAT_ELSE
    )


def refuse_unmapped() -> str:
    return (
        "I am not sure that is one of the recorded flows, so I will not guess at the screens. "
        + WHAT_I_CAN_DO
    )
