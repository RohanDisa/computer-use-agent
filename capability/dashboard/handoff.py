"""Operator channel for the dashboard: block the run until Resume or Abort."""

from __future__ import annotations

import threading
from typing import Any

from capability.escalation.escalator import BaseEscalator
from capability.schema.control import InterventionRequest


class DashboardEscalator(BaseEscalator):
    """Same protocol as ConsoleEscalator; the human answers in the web UI, not stdin."""

    def __init__(self) -> None:
        super().__init__(actor="dashboard")
        self._lock = threading.Lock()
        self._waiting = threading.Event()
        self._answered = threading.Event()
        self._request: InterventionRequest | None = None
        self._resume = False
        self._note = ""

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            req = self._request
            waiting = self._waiting.is_set() and req is not None
            if not waiting or req is None:
                return {"waiting": False}
            return {
                "waiting": True,
                "reason": req.reason,
                "goal": req.goal,
                "step_index": req.step_index,
                "step": req.step_description,
                "why": req.suggested_action or req.reason,
                "now_at": req.observed_state,
                "expected": req.expected_state,
            }

    def resolve(self, resume: bool, note: str = "") -> bool:
        with self._lock:
            if self._request is None:
                return False
            self._resume = bool(resume)
            self._note = (note or "").strip() or (
                "approved in the dashboard" if resume else "aborted in the dashboard"
            )
        self._answered.set()
        return True

    def hold(self, request: InterventionRequest, driver: Any) -> tuple[bool, str]:
        with self._lock:
            self._request = request
            self._resume = False
            self._note = ""
            self._answered.clear()
            self._waiting.set()
        try:
            self._answered.wait()
        finally:
            with self._lock:
                self._waiting.clear()
                resume, note = self._resume, self._note
                self._request = None
        return resume, note
