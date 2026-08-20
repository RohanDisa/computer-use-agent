"""Escalation: stopping safely and handing over the session that is already open.

Escalation is treated here as a normal outcome rather than an error path. A run that
stops at the point it stopped being sure, describes what it saw, and hands a working
session to a person is a run that behaved correctly. A run that guessed is not.
"""

from .control import ControlGate, ControlToken
from .escalator import (
    AbortingEscalator,
    BaseEscalator,
    ConsoleEscalator,
    Handoff,
    ScriptedEscalator,
)
from .operator import OperatorSession, SessionView, attach, attach_in_thread

__all__ = [
    "AbortingEscalator",
    "BaseEscalator",
    "ConsoleEscalator",
    "ControlGate",
    "ControlToken",
    "Handoff",
    "OperatorSession",
    "ScriptedEscalator",
    "SessionView",
    "attach",
    "attach_in_thread",
]


def gates_for(escalator) -> list:
    """The control gate belonging to an escalator, if it has one.

    Installed on the driver by ``replay`` and ``discover`` so that the token is not
    merely bookkeeping: while a human holds the session, the automation's next action
    raises instead of racing them.
    """
    token = getattr(escalator, "token", None)
    return [ControlGate(token)] if token is not None else []
