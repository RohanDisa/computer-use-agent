"""Conversational front door. MCP-shaped tools, no browser, no guardrails of its own."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from ..adapters.meridian import ARTIFACTS_DIR
from ..cli import _load_env
from ..mcp.invoke import invoke, result_as_tool_content
from ..mcp.tools import catalog
from ..store import latest_by_id
from .fallback import complete_update_args
from .fallback import route as fallback_route
from .talk import intent as chat_intent
from .talk import refuse_unmapped, speak


def _fallback_forced(prefer_fallback: bool) -> bool:
    if prefer_fallback:
        return True
    return os.environ.get("MERIDIAN_FALLBACK", "").lower() in {"1", "true", "yes"}


def _parse_object(raw: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < 0:
            return None
        try:
            payload = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _groq() -> Any | None:
    try:
        from ..discovery.llm import GroqClient
    except Exception:
        return None
    try:
        return GroqClient()
    except Exception:
        return None


def _model_decide(text: str, tools: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Ask the model to talk, or to pick a recorded tool. None on 429 / missing key."""
    client = _groq()
    if client is None:
        return None
    names = [t["name"] for t in tools]
    system = (
        "You are a friendly MERIDIAN CORE operator chat. Talk like a helpful coworker "
        "at a credit-union teller window, not a log file. Short sentences, contractions ok. "
        "You may ONLY run a tool from this list: "
        + ", ".join(names)
        + ". Reply with JSON only, one of:\n"
        '{"talk": "<a conversational reply>"}\n'
        '{"tool": "<name>", "arguments": {..}}\n'
        "Use talk for greetings, small talk, what-can-you-do, and polite refusals. "
        "Use a tool only when they clearly want a member lookup, transfer, new share, "
        "contact update, or hold. Default operator_id=teller1 password=password unless "
        "If they name super1. Never invent a tool, selector, token, or extra click. "
        "If it is off the list, talk and refuse — do not guess. "
        "For update_member_info, member_number is enough. email, phone, and address "
        "are optional: use whatever the operator gave and omit the rest. Do NOT ask "
        "follow-up questions for missing contact fields."
    )
    user = "TOOLS:\n" + json.dumps(tools, indent=2) + "\n\nOPERATOR:\n" + text
    try:
        raw = client._complete(system, user)  # noqa: SLF001 — same provider, one key
    except Exception:
        return None
    payload = _parse_object(raw)
    if not payload:
        return None
    talk = payload.get("talk") or payload.get("reply")
    if talk and not payload.get("tool"):
        return {"kind": "talk", "reply": str(talk).strip()}
    name = payload.get("tool") or payload.get("name")
    if not name or name in {"null", "none"}:
        if talk:
            return {"kind": "talk", "reply": str(talk).strip()}
        return None
    args = payload.get("arguments") or payload.get("args") or {}
    if not isinstance(args, dict):
        return None
    if "update_member_info" in str(name):
        args = complete_update_args(args, text)
    return {"kind": "tool", "tool": str(name), "arguments": args}


def _model_narrate(text: str, payload: dict[str, Any]) -> str | None:
    """Phrase a finished run in plain language. None if the model is unavailable."""
    client = _groq()
    if client is None:
        return None
    system = (
        "You already ran a recorded MERIDIAN CORE capability. Tell the operator what "
        "happened in 2-4 friendly sentences. Use only facts in RESULT. Do not invent "
        "balances, names, or extra steps. Do not suggest clicking around the host. "
        "If status is escalated, explain you stopped on purpose. "
        "If status is business_outcome, treat it as a real host answer, not a crash. "
        "JSON only: {\"talk\": \"...\"}"
    )
    user = "OPERATOR ASKED:\n" + text + "\n\nRESULT:\n" + json.dumps(payload, default=str)
    try:
        raw = client._complete(system, user)  # noqa: SLF001
    except Exception:
        return None
    parsed = _parse_object(raw) or {}
    talk = parsed.get("talk") or parsed.get("reply")
    return str(talk).strip() if talk else None


def _talk(kind: str, reply: str) -> dict[str, Any]:
    return {
        "ok": True,
        "reply": reply,
        "tool": None,
        "reason": kind,
        "result": None,
        "invoked": False,
    }


def turn(
    text: str,
    *,
    prefer_fallback: bool = False,
    headed: bool = False,
    unattended: bool = False,
    operator: Any | None = None,
) -> dict[str, Any]:
    """One conversational turn. Replay only runs when a recorded tool is chosen.

    Groq is the default path. Local canned talk and the regex router are used when
    fallback is on, or when Groq is unavailable. Off-catalog asks never reach Groq
    or the browser.
    """
    artifacts = list(latest_by_id(ARTIFACTS_DIR).values())
    tools = catalog(artifacts)
    allowed = {t["name"] for t in tools}

    talked = chat_intent(text)
    if talked is not None and talked.kind == "refuse":
        return _talk(talked.kind, talked.reply)

    force_fallback = _fallback_forced(prefer_fallback)
    fb = fallback_route(text)
    tool: str | None = None
    arguments: dict[str, Any] = {}
    reason = "unmapped"

    if force_fallback:
        if talked is not None:
            return _talk(talked.kind, talked.reply)
        if fb is None:
            return _talk("refuse", refuse_unmapped())
        tool, arguments, reason = fb.tool, fb.arguments, fb.reason
    else:
        decided = _model_decide(text, tools)
        if decided and decided.get("kind") == "talk":
            if fb is not None:
                tool, arguments, reason = fb.tool, fb.arguments, fb.reason + " (model asked follow-up)"
            else:
                return _talk("model", decided["reply"])
        elif decided and decided.get("kind") == "tool":
            tool, arguments, reason = decided["tool"], decided["arguments"], "model"
        elif talked is not None:
            return _talk(talked.kind, talked.reply)
        elif fb is not None:
            tool, arguments, reason = fb.tool, fb.arguments, fb.reason + " (model unavailable)"
        else:
            return _talk("refuse", refuse_unmapped())

    if tool not in allowed:
        return _talk(
            "refuse",
            "No. That is not one of the recorded capabilities, so I will not call it. "
            "Ask what I can do if you want the list.",
        )

    arguments = dict(arguments)
    arguments.setdefault("headed", headed)
    if unattended:
        arguments["mode"] = "unattended"
    result = invoke(tool, arguments, headed=headed, escalator=operator)
    payload = result_as_tool_content(result)
    reply = speak(payload)
    if not force_fallback:
        narrated = _model_narrate(text, payload)
        if narrated:
            reply = narrated
    return {
        "ok": True,
        "reply": reply,
        "tool": tool,
        "reason": reason,
        "result": payload,
        "invoked": True,
    }


def handle_utterance(text: str, *, prefer_fallback: bool = False, headed: bool = False) -> str:
    payload = turn(text, prefer_fallback=prefer_fallback, headed=headed)
    if payload.get("tool"):
        return f"[{payload['reason']} -> {payload['tool']}]\n{payload['reply']}"
    return str(payload["reply"])


def main(argv: list[str] | None = None) -> int:
    _load_env()
    argv = list(sys.argv[1:] if argv is None else argv)
    prefer_fallback = "--fallback" in argv
    headed = "--headed" in argv
    argv = [a for a in argv if a not in {"--fallback", "--headed"}]
    print("MERIDIAN CORE chat. Ask in plain language; I will talk, or run a recorded flow.")
    print("Ask what I can do. Ctrl-c to stop.")
    if argv:
        print(handle_utterance(" ".join(argv), prefer_fallback=prefer_fallback, headed=headed))
        return 0
    while True:
        try:
            line = input("meridian> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line or line in {"q", "quit", "exit"}:
            return 0
        print(handle_utterance(line, prefer_fallback=prefer_fallback, headed=headed))
        print()


if __name__ == "__main__":
    raise SystemExit(main())
