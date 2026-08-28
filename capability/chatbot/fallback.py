"""Keyword/regex router. Safety net when Groq 429s."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass
class Route:
    tool: str
    arguments: dict[str, Any]
    reason: str


_BALANCE = re.compile(
    r"\b(?:check|show|get|read)\b.*\b(?:balance|shares?|record)\b.*\b(?:member\s*)?(\d{4,8})\b"
    r"|\bmember\s+(\d{4,8})\b.*\b(?:balance|shares?)\b",
    re.I,
)
_BALANCE_SHORT = re.compile(r"\bbalance\b.*\b(\d{4,8})\b|\b(\d{4,8})\b.*\bbalance\b", re.I)
_NOTFOUND = re.compile(r"\b(?:999999|no such member|not found)\b", re.I)
_TRANSFER = re.compile(
    r"\btransfer\s+(\d+(?:\.\d+)?)\s+from\s+(\S+)\s+to\s+(\S+)\s+for\s+(\d{4,8})\b",
    re.I,
)
_TRANSFER_LOOSE = re.compile(
    r"\btransfer\b.*\b(?:member\s*)?(\d{4,8})\b",
    re.I,
)
_HOLD = re.compile(
    r"\b(?:place|put|apply)\b.*\bhold\b.*\b(?:member\s*)?(\d{4,8})\b"
    r"|\bhold\b.*\b(?:on\s+)?(?:member\s*)?(\d{4,8})\b",
    re.I,
)
_OPEN = re.compile(
    r"\bopen\s+(?:a\s+)?(?:new\s+)?share\b.*\b(?:member\s*)?(\d{4,8})\b"
    r"|\b(?:member\s*)?(\d{4,8})\b.*\bopen\s+(?:a\s+)?(?:new\s+)?share",
    re.I,
)
_SHARE_TYPE = re.compile(r"\b(S0001|S0070|MMKT|CERT)\b", re.I)
_DEPOSIT = re.compile(r"\b(?:deposit|with)\s+\$?(\d+(?:\.\d+)?)\b", re.I)
_SERVER = re.compile(r"\b(?:server error|inject server|500)\b", re.I)
_MAINT = re.compile(r"\b(?:maintenance|inject maintenance|503)\b", re.I)
_SUPER = re.compile(r"\b(?:super|supervisor|super1)\b", re.I)
_TELLER = re.compile(r"\b(?:teller|teller1)\b", re.I)
_LASTNAME = re.compile(
    r"\blast\s*name\s+(\w+)\b"
    r"|\b(?:find|search|look\s*up|inquiry)\b.*\bname\s+(\w+)\b",
    re.I,
)
_UPDATE = re.compile(
    r"\bupdate\b.*\bmember(?:\s+number)?(?:\s+is)?\s*(\d{4,8})\b"
    r"|\bmember(?:\s+number)?(?:\s+is)?\s*(\d{4,8})\b.*\bupdate\b",
    re.I,
)
_MEMBER_NO = re.compile(r"\bmember(?:\s+number|\s+no\.?)?(?:\s+is)?\s*(\d{4,8})\b", re.I)
_EMAIL = re.compile(r"([\w.+-]+@[\w.-]+\.\w+)")
_PHONE = re.compile(
    r"(?:\+?1[\s.-]*)?(\d{3})[\s.-]*(\d{3})[\s.-]*(\d{4})"
    r"|(?:\+?1[\s.-]*)?(\d{3})[\s.-]*(\d{7})"
)


def _phone_of(text: str) -> str | None:
    m = _PHONE.search(text or "")
    if not m:
        return None
    if m.group(1) and m.group(2) and m.group(3):
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    area, rest = m.group(4), m.group(5)
    if area and rest and len(rest) == 7:
        return f"{area}-{rest[:3]}-{rest[3:]}"
    return None


CONTACT_DEFAULTS = {
    "100234": ("ada.lovelace@example.com", "555-0177", "10 Analytical Way, Springfield"),
    "103001": ("dorothy.vaughan+replay@example.com", "555-0133", "58 Fortran Ave, Newport"),
}


def complete_update_args(args: dict[str, Any], text: str = "") -> dict[str, Any]:
    """Fill email/phone/address the operator omitted. Member number stays required."""
    out = dict(args)
    member = str(out.get("member_number") or "").strip()
    email_d, phone_d, addr_d = CONTACT_DEFAULTS.get(
        member, (f"member{member or 'unknown'}@example.com", "555-0100", "12 Example St, Springfield")
    )
    mail = _EMAIL.search(text or "")
    phone = _phone_of(text or "")
    if not str(out.get("email") or "").strip():
        out["email"] = mail.group(1) if mail else email_d
    if not str(out.get("phone") or "").strip():
        out["phone"] = phone or phone_d
    if not str(out.get("address") or "").strip():
        out["address"] = addr_d
    out.setdefault("operator_id", "teller1")
    out.setdefault("password", "password")
    return out


def _creds(text: str) -> dict[str, str]:
    if _SUPER.search(text):
        return {"operator_id": "super1", "password": "password", "operator_role": "supervisor"}
    return {"operator_id": "teller1", "password": "password"}


def route(text: str) -> Route | None:
    """Map a known phrasing to a tool name and typed args.

    Returns None when the utterance is not one of the staged lines. The chatbot
    then either asks the model or says it did not understand.
    """
    text = (text or "").strip()
    if not text:
        return None
    creds = _creds(text)

    if _LASTNAME.search(text):
        m = _LASTNAME.search(text)
        last_name = next(g for g in m.groups() if g)
        args = {**creds, "last_name": last_name}
        return Route("meridian_member_inquiry", args, "fallback: last name inquiry")

    mail = _EMAIL.search(text)
    member_hit = _UPDATE.search(text) or _MEMBER_NO.search(text)
    if member_hit and (mail or _UPDATE.search(text) or re.search(r"\b(phone|address|e-?mail|mail)\b", text, re.I)):
        member = next(g for g in member_hit.groups() if g)
        args = complete_update_args(
            {**creds, "member_number": member},
            text,
        )
        return Route("meridian_update_member_info", args, "fallback: update member")

    if _HOLD.search(text):
        m = _HOLD.search(text)
        member = next(g for g in m.groups() if g)
        args = {
            **creds,
            "member_number": member,
            "share_id": "101555-S0001-3" if member == "101555" else f"{member}-S0001",
            "reason": "FRAUD",
            "notes": "place hold",
        }
        return Route("meridian_place_account_hold", args, "fallback: place hold")

    if _OPEN.search(text):
        m = _OPEN.search(text)
        member = next(g for g in m.groups() if g and g.isdigit())
        kind = _SHARE_TYPE.search(text)
        dep = _DEPOSIT.search(text)
        args = {
            **creds,
            "member_number": member,
            "share_type": kind.group(1).upper() if kind else "MMKT",
            "deposit": dep.group(1) if dep else "5",
        }
        return Route("meridian_open_new_share", args, "fallback: open share")

    if _TRANSFER.search(text) or (text.lower().startswith("transfer") and _TRANSFER_LOOSE.search(text)):
        m = _TRANSFER.search(text)
        if m:
            amount, src, dst, member = m.group(1), m.group(2), m.group(3), m.group(4)
        else:
            member = _TRANSFER_LOOSE.search(text).group(1)
            amount, src, dst = "1", f"{member}-S0001", f"{member}-MMKT-3"
        args = {
            **creds,
            "member_number": member,
            "from_share": src,
            "to_share": dst,
            "amount": amount,
            "memo": "funds transfer",
        }
        return Route("meridian_transfer_funds", args, "fallback: transfer")

    if _NOTFOUND.search(text) and re.search(r"\b(?:check|balance|member)\b", text, re.I):
        args = {**creds, "member_number": "999999"}
        if _MAINT.search(text):
            args["inject"] = "maintenance"
        if _SERVER.search(text):
            args["inject"] = "server"
        return Route("meridian_check_member_balance", args, "fallback: member not found")

    m = _BALANCE.search(text) or _BALANCE_SHORT.search(text)
    if m:
        member = next(g for g in m.groups() if g)
        args = {**creds, "member_number": member}
        if _MAINT.search(text):
            args["inject"] = "maintenance"
        if _SERVER.search(text):
            args["inject"] = "server"
        return Route("meridian_check_member_balance", args, "fallback: check balance")

    return None
