"""Turning a surface into something a model, or a resolver, can reason about."""

from .elements import INTERACTIVE_ROLES, READABLE_ROLES, build_indexed_elements, diff_observations
from .serialize import serialize_element, serialize_history, serialize_observation

__all__ = [
    "INTERACTIVE_ROLES",
    "READABLE_ROLES",
    "build_indexed_elements",
    "diff_observations",
    "serialize_element",
    "serialize_history",
    "serialize_observation",
]
