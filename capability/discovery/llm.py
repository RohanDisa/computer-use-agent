"""The decision model, behind an interface narrow enough to be worth having.

The model's entire vocabulary is one JSON object per turn, and the most important
thing about it is what it *cannot* say. There is no field for a selector, an XPath
or a coordinate. The model picks an ``element_index`` out of the list it was shown,
and the recorder turns that index into a portable candidate ladder afterwards.

That is the seam that makes the artifact reusable. If the model were allowed to
answer with ``#loginPanel > form > table tr:nth-child(2) input``, the recording
would inherit the model's guess about the DOM, and the artifact would break on the
next tenant. Restricting the vocabulary to indices means the model contributes the
thing it is good at -- deciding what to do next by reading the screen -- and
contributes nothing to the thing it is bad at, which is durable addressing.

Three implementations: OpenAI, Anthropic, and a scripted one. The scripted client
exists because the discovery loop needs to be demonstrable and testable without a
key or a network, and because a deterministic model makes the *loop* debuggable
separately from the model's judgement.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

DecisionVerb = Literal[
    "click", "type", "select", "navigate", "read", "wait_for", "done", "give_up"
]


class Decision(BaseModel):
    """One turn of the loop, as the model is required to express it."""

    model_config = ConfigDict(extra="ignore")

    thought: str = Field(default="", description="Brief reasoning. Recorded, never executed.")
    action: DecisionVerb
    element_index: int | None = Field(
        default=None, description="Index from the ELEMENTS list. Never a selector."
    )
    value: str | None = Field(default=None, description="Text to type, option to select, or URL.")
    param_name: str | None = Field(
        default=None,
        description=(
            "If this value came from the goal rather than being a constant of the flow, "
            "the parameter it should be bound to. This is what makes the artifact reusable."
        ),
    )
    expected_after: str = Field(
        default="",
        description="What should be visibly true once this works. Becomes the step checkpoint.",
    )

    @field_validator("expected_after", mode="before")
    @classmethod
    def _none_is_blank(cls, value: Any) -> Any:
        # Groq (and others) emit null for unused fields. That is not a malformed
        # decision; treating it as one burns a turn and, on a live site, a login.
        return "" if value is None else value
    outcome_code: str | None = Field(
        default=None,
        description="On 'done' or 'give_up', a SCREAMING_SNAKE code if the app gave a business answer.",
    )
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)

    @property
    def is_terminal(self) -> bool:
        return self.action in ("done", "give_up")

    @property
    def needs_element(self) -> bool:
        return self.action in ("click", "type", "select", "read", "wait_for")

    def describe(self) -> str:
        bits = [self.action]
        if self.element_index is not None:
            bits.append(f"[{self.element_index}]")
        if self.value:
            bits.append(f"= {self.value!r}")
        if self.param_name:
            bits.append(f"(param {self.param_name})")
        return " ".join(bits)


class LLMError(RuntimeError):
    pass


class LLMClient(Protocol):
    name: str

    def decide(self, system: str, user: str) -> Decision: ...


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _objects(text: str) -> Iterator[str]:
    """Yield each balanced ``{...}`` span in the text, outermost and in order.

    Deliberately not "first brace to last brace". Reasoning models emit prose around
    their answer, and that prose contains braces -- a sentence like "click {the login
    button}" ahead of the JSON, or a second speculative object after it. Spanning from
    the first ``{`` to the last ``}`` swallows all of it and yields something that
    parses as nothing at all.

    Strings are tracked so that a brace inside a value cannot unbalance the count,
    which matters here because ``thought`` and ``expected_after`` are free text.
    """
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0:
                    yield text[start : i + 1]


def parse_decision(raw: str) -> Decision:
    """Read a decision out of a model response, tolerating the usual packaging.

    Models wrap JSON in fences and prose more or less at random, and reasoning models
    are worse: depending on the serving stack, analysis text leaks into the content
    alongside the answer. Being lenient here is not sloppiness -- it is the difference
    between a loop that survives a chatty response and one that aborts a live browser
    session over a code fence.

    Every balanced object in the response is tried, and the first one that satisfies
    the schema wins. Trying them all rather than assuming the answer comes first is
    what lets a model narrate before it answers.
    """
    text = (raw or "").strip()
    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()

    candidates = list(_objects(text))
    if not candidates:
        raise LLMError(f"no JSON object in model response: {raw[:200]!r}")

    first_error: Exception | None = None
    for candidate in candidates:
        try:
            return Decision.model_validate_json(candidate)
        except (ValidationError, ValueError) as exc:
            first_error = first_error or exc

    raise LLMError(
        f"no JSON object in the model response matched the decision schema: {first_error}"
    ) from first_error


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------


@dataclass
class OpenAIClient:
    """Any endpoint that speaks the OpenAI chat-completions API.

    That includes Groq, vLLM, Ollama and the rest, which is why ``base_url`` exists
    here rather than in a near-identical copy of this class per vendor. The only thing
    that genuinely differs between them is how well they honour ``response_format``,
    and that is handled by falling back rather than by branching on the vendor.
    """

    model: str = "gpt-4o"
    temperature: float = 0.0
    api_key: str | None = None
    base_url: str | None = None
    env_key: str = "OPENAI_API_KEY"
    label: str = "openai"
    #: Ask the endpoint to constrain output to JSON. Turned off automatically and
    #: permanently for this client if the endpoint rejects or ignores it.
    json_mode: bool = True
    name: str = field(init=False)

    def __post_init__(self) -> None:
        self.name = f"{self.label}/{self.model}"
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LLMError("openai is not installed. `pip install -e .[llm]`") from exc
        key = self.api_key or os.environ.get(self.env_key)
        if not key:
            raise LLMError(f"{self.env_key} is not set")
        self._client = OpenAI(api_key=key, base_url=self.base_url) if self.base_url else OpenAI(api_key=key)

    def decide(self, system: str, user: str) -> Decision:
        content = self._complete(system, user)
        if not content.strip() and self.json_mode:
            # Some servers answer a json_object request from a reasoning model with an
            # empty body rather than an error, because the grammar was applied to the
            # reasoning channel and nothing survived into the final one. Silence is a
            # rejection; treat it as one instead of reporting an unparseable reply.
            self.json_mode = False
            content = self._complete(system, user)
        return parse_decision(content)

    def _complete(self, system: str, user: str) -> str:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        kwargs: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": messages,
        }
        if self.json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            response = self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            if self.json_mode and _rejects_json_mode(exc):
                self.json_mode = False
                return self._complete(system, user)
            raise LLMError(f"{self.name} request failed: {exc}{self._key_hint(exc)}") from exc
        return response.choices[0].message.content or ""

    def _key_hint(self, exc: Exception) -> str:
        """On a rejected key, say which one was actually sent.

        A ``.env`` never overrides an exported variable, which is the correct
        precedence and an genuinely confusing one to debug: the file you just edited is
        not the file being used, and the error says only "invalid API key".
        """
        if "401" not in str(exc) and "api key" not in str(exc).lower():
            return ""
        shadowed = self.api_key is None and os.environ.get(self.env_key)
        if not shadowed:
            return ""
        return (
            f"\n  the key came from the environment ({self.env_key}={shadowed[:8]}...), "
            "which takes precedence over .env. Unset it if you meant to use the file."
        )


def _rejects_json_mode(exc: Exception) -> bool:
    """Did the endpoint refuse the request specifically over ``response_format``?

    Worth distinguishing from a general failure: retrying without the constraint is
    right when the server cannot honour it, and wrong when the key is bad or the model
    name does not exist. The prompt already demands a bare JSON object, so dropping the
    constraint costs strictness, not correctness -- the parser and the schema still
    have the final say.
    """
    text = str(exc).lower()
    return "response_format" in text or "json_object" in text or "json mode" in text


@dataclass
class AnthropicClient:
    model: str = "claude-3-5-sonnet-latest"
    temperature: float = 0.0
    max_tokens: int = 1024
    api_key: str | None = None
    name: str = field(init=False)

    def __post_init__(self) -> None:
        self.name = f"anthropic/{self.model}"
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LLMError("anthropic is not installed. `pip install -e .[llm]`") from exc
        key = self.api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self._client = anthropic.Anthropic(api_key=key)

    def decide(self, system: str, user: str) -> Decision:
        response = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return parse_decision("".join(block.text for block in response.content if block.type == "text"))


@dataclass
class ScriptedLLM:
    """A fixed sequence of decisions. Not a mock of a model -- a model substitute.

    Two uses, both real. It makes the discovery loop testable without a key or a
    network, which matters because the loop has far more edge cases than the model
    does. And it separates two questions that are otherwise tangled: "is the graph
    correct" and "did the model choose well". A failing test against this client is
    always the former.

    ``resolver`` lets a script adapt to the page instead of being a blind replay:
    it is handed the rendered observation text and returns the next decision.
    """

    decisions: list[Decision] = field(default_factory=list)
    resolver: Callable[[str, int], Decision] | None = None
    name: str = "scripted"
    calls: list[str] = field(default_factory=list, init=False)

    def decide(self, system: str, user: str) -> Decision:
        turn = len(self.calls)
        self.calls.append(user)
        if self.resolver is not None:
            return self.resolver(user, turn)
        if turn >= len(self.decisions):
            return Decision(
                action="give_up",
                thought="the script ran out of decisions",
                expected_after="",
            )
        return self.decisions[turn]


# --------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------

def GroqClient(**kwargs: Any) -> OpenAIClient:
    """Groq, which serves open models behind the OpenAI chat-completions API.

    Defaults to gpt-oss-120b, the plain model rather than ``groq/compound``. Compound
    adds server-side web search and code execution, and this loop wants neither: the
    model is told that only the elements printed on the current screen exist, and a
    tool that can go and read about the application elsewhere works against that.
    """
    kwargs.setdefault("model", "openai/gpt-oss-120b")
    return OpenAIClient(
        base_url="https://api.groq.com/openai/v1",
        env_key="GROQ_API_KEY",
        label="groq",
        **kwargs,
    )


PROVIDERS: dict[str, Any] = {
    "openai": OpenAIClient,
    "anthropic": AnthropicClient,
    "groq": GroqClient,
}

#: Checked in this order when no provider is named. Ordered by how well the resulting
#: artifact tends to come out, not by price: discovery runs once per capability and
#: replay never calls a model at all, so this is the one place where the better model
#: is close to free.
KEY_FOR = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "groq": "GROQ_API_KEY"}


def available_providers() -> list[str]:
    """Providers with a key in the environment, in preference order."""
    return [name for name, env in KEY_FOR.items() if os.environ.get(env)]


def build_client(provider: str | None = None, model: str | None = None) -> LLMClient:
    """Pick a client, failing with an actionable message rather than a stack trace."""
    provider = provider or os.environ.get("LLM_PROVIDER") or (available_providers() or [None])[0]
    if provider is None:
        raise LLMError(
            "no LLM provider configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY in the "
            "environment or in a .env file. Discovery is the only command that needs a "
            "key; `replay` never reads one. To see the whole system run with no key at "
            "all, use `python scripts/demo.py`."
        )
    if provider not in PROVIDERS:
        raise LLMError(f"unknown provider {provider!r}. Available: {', '.join(PROVIDERS)}")
    cls = PROVIDERS[provider]
    model = model or os.environ.get("LLM_MODEL")
    return cls(model=model) if model else cls()
