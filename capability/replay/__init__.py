"""The production path: deterministic execution of a recorded capability.

No LLM import may appear anywhere under this package. Replay is resolve-target-and-act;
introducing a model into the decision loop here would undermine the whole determinism
claim. A test enforces it (``tests/test_replay.py::test_replay_package_imports_no_llm``).
"""

from .resolver import Resolution, compare_fingerprint, resolve_via_ladder

__all__ = ["Resolution", "compare_fingerprint", "resolve_via_ladder"]
