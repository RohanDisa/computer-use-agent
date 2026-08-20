"""Redaction, applied on the way to disk rather than at each call site.

The design decision worth defending: redaction lives inside :class:`RunLogger`,
:class:`EvidenceCapture` and the artifact writer, not in the code that calls them.
"Remember to redact before you log" is not a security control -- it is a convention,
and conventions lose to a hurried patch on a Friday. Making it structurally
impossible to write to disk without passing through the redactor is a control.

Two mechanisms, in order:

1. **Registered secrets.** Any parameter declared ``sensitive`` has its literal
   value registered at run start and replaced wherever it appears, including places
   nobody anticipated -- a URL query string, an error message quoting the field.
2. **Patterns.** Regexes for things that were never declared: card numbers, tokens,
   session cookies. These catch data the application volunteered.

What this does *not* cover is stated plainly because it is a real hole:
**screenshots are pixels and are not redacted.** A password field renders as dots so
that case is fine, but an account number on screen is visible in the PNG. Mitigated
by keeping evidence local and out of version control; see REPORT.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "redaction.yaml"

#: Secrets at or above this length are replaced anywhere they appear, including
#: inside longer strings, because a long random-looking string is not going to be a
#: coincidence.
MIN_SUBSTRING_LEN = 12

#: Shorter secrets are replaced only at word boundaries. A four-character password
#: is a real secret and must be redacted, but blanket substring replacement of
#: ``demo`` would rewrite ``democracy`` and quietly corrupt the log it is meant to
#: make safe. Below this, a value is too short to distinguish from noise at all.
MIN_TOKEN_LEN = 3

#: A string is treated as a URL only if the whole thing is one.
#:
#: Testing for ``"://" in value`` instead was a real bug and an instructive one: an
#: LLM prompt contains a URL, so the entire prompt was handed to ``urlsplit``, which
#: cheerfully parsed ``GOAL:`` as a scheme and rebuilt the transcript as a query
#: string. Redaction failures are quiet by nature -- nothing raises, the output is
#: just wrong -- so the predicate has to be exact rather than approximate.
URL_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://\S+$", re.IGNORECASE)

#: Dict keys whose values are treated as URLs and get query-string scrubbing.
URL_KEYS = frozenset({"url", "location", "entry_url", "observed_state", "session_ref", "href"})

#: Dict keys whose values are always replaced outright, whatever they contain.
ALWAYS_REDACT_KEYS = frozenset({"password", "passwd", "pwd", "secret", "api_key", "token"})


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern[str]
    replacement: str


@dataclass
class Redactor:
    patterns: tuple[Pattern, ...] = ()
    attr_denylist: frozenset[str] = frozenset()
    url_param_denylist: frozenset[str] = frozenset()
    _secrets: list[tuple[re.Pattern[str], str]] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path = DEFAULT_CONFIG) -> "Redactor":
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(
            patterns=tuple(
                Pattern(
                    name=entry["name"],
                    regex=re.compile(entry["regex"]),
                    replacement=entry.get("replacement", f"[REDACTED:{entry['name']}]"),
                )
                for entry in data.get("patterns", [])
            ),
            attr_denylist=frozenset(data.get("fingerprint_attr_denylist", [])),
            url_param_denylist=frozenset(data.get("url_param_denylist", [])),
        )

    @classmethod
    def disabled(cls) -> "Redactor":
        """A redactor that does nothing, for tests that assert on raw content."""
        return cls()

    # -- registration ------------------------------------------------------

    def register_secret(self, value: Any, label: str) -> None:
        text = str(value or "")
        if len(text) < MIN_TOKEN_LEN:
            return
        escaped = re.escape(text)
        if len(text) < MIN_SUBSTRING_LEN:
            escaped = rf"(?<![\w@.-]){escaped}(?![\w@.-])"
        self._secrets.append((re.compile(escaped), f"[REDACTED:{label}]"))
        # Longest first, so a secret that contains another does not get half-replaced.
        self._secrets.sort(key=lambda pair: -len(pair[0].pattern))

    def register_params(self, artifact: Any, bound: dict[str, Any]) -> None:
        """Register every value the artifact declared sensitive."""
        for spec in getattr(artifact, "params", []):
            if getattr(spec, "sensitive", False) and spec.name in bound:
                self.register_secret(bound[spec.name], spec.name)

    @property
    def secret_count(self) -> int:
        return len(self._secrets)

    # -- application -------------------------------------------------------

    def text(self, value: str) -> str:
        if not value:
            return value
        for secret, replacement in self._secrets:
            value = secret.sub(replacement, value)
        for pattern in self.patterns:
            value = pattern.regex.sub(pattern.replacement, value)
        return value

    def url(self, value: str) -> str:
        """Strip denylisted query parameters, keeping the URL readable.

        The path is left alone deliberately: knowing the run went to
        ``/parabank/activity.htm`` is most of the diagnostic value of a log line, and
        the identifying part is in the query string.
        """
        if not value or not URL_RE.match(value):
            return self.text(value)
        parts = urlsplit(value)
        if not parts.query:
            return self.text(value)
        query = [
            (k, "[REDACTED:%s]" % k if k in self.url_param_denylist else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, safe="[]:"), parts.fragment))
        return self.text(rebuilt)

    def attrs(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """Drop element attributes that routinely carry session or customer data."""
        return {k: v for k, v in (attrs or {}).items() if k.lower() not in self.attr_denylist}

    def scrub(self, obj: Any) -> Any:
        """Recursively redact any structure on its way to disk."""
        if isinstance(obj, str):
            return self.url(obj) if URL_RE.match(obj) else self.text(obj)
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                lowered = str(key).lower()
                if lowered in ALWAYS_REDACT_KEYS and value not in (None, ""):
                    out[key] = f"[REDACTED:{lowered}]"
                elif lowered == "attrs" and isinstance(value, dict):
                    out[key] = self.attrs(self.scrub(value))
                elif lowered in URL_KEYS and isinstance(value, str):
                    out[key] = self.url(value) if URL_RE.match(value) else self.text(value)
                else:
                    out[key] = self.scrub(value)
            return out
        if isinstance(obj, (list, tuple)):
            return [self.scrub(v) for v in obj]
        return obj
