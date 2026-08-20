"""Where the automation is permitted to go.

Fail closed: a URL is permitted only if its origin is listed, its path matches an
allow pattern, and it matches no deny pattern. Anything not explicitly permitted is
denied, which is the only default that stays correct as an application grows pages
nobody thought about.

The allowlist is installed in two places, and both are necessary:

* as an :class:`ActionGate` on the driver, so an explicit ``navigate`` is checked
  before it happens;
* as a **route guard** on the browser, so a redirect, a form post or a script-issued
  request is checked too.

Only doing the first would be theatre. The first time the application answered a
login with a 302 to somewhere unlisted, the automation would follow it, and the
check that "passed" would have been asked about a URL nobody ended up at.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import re
from typing import Any, Iterable
from urllib.parse import urlsplit

import yaml

from ..errors import AllowlistDenied
from ..drivers.base import ActionRequest

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "allowlist.yaml"

DEFAULT_PORTS = {"http": 80, "https": 443}

#: Schemes that never touch a network and carry no data out of the process. A
#: blank tab is where every browser starts, and denying it would mean the driver
#: could not open. ``chrome-error`` is what Chromium navigates to after a blocked
#: request; it is inert, but landing there is a sign the allowlist refused a
#: navigation the application needed -- fix the path match, do not treat the error
#: page as a destination.
INERT_SCHEMES = frozenset({"about", "blob", "data", "chrome-error"})

#: Java EE / Tomcat put the session id in the path as ``;jsessionid=...``. That is
#: not a different page. Matching the raw path against ``login.htm$`` therefore
#: denies the login the allowlist explicitly permits, the browser lands on
#: ``chrome-error://``, and discovery looks like the model failed. Strip matrix
#: parameters before matching; they are session plumbing, not location.
_MATRIX = re.compile(r";[^/]*")


def _path_for_policy(path: str) -> str:
    """The path a policy should see: no matrix parameters, empty becomes ``/``."""
    return _MATRIX.sub("", path) or "/"


@dataclass(frozen=True)
class Origin:
    host: str
    ports: frozenset[int]
    schemes: frozenset[str]

    def accepts(self, scheme: str, host: str, port: int | None) -> bool:
        if host.lower() != self.host.lower() or scheme not in self.schemes:
            return False
        return (port if port is not None else DEFAULT_PORTS.get(scheme, 0)) in self.ports


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.allowed


ALLOWED = Decision(True)


@dataclass(frozen=True)
class Allowlist:
    """Policy over URLs and action types. Immutable; widening returns a new one."""

    origins: tuple[Origin, ...]
    allow_paths: tuple[Any, ...]
    deny_paths: tuple[Any, ...]
    allow_actions: frozenset[str]
    notes: tuple[str, ...] = ()

    name = "allowlist"

    # -- construction ------------------------------------------------------

    @classmethod
    def load(cls, path: str | Path = DEFAULT_CONFIG) -> "Allowlist":
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        origins = tuple(
            Origin(
                host=str(entry["host"]),
                ports=frozenset(int(p) for p in entry.get("ports", [80, 443])),
                schemes=frozenset(str(s).lower() for s in entry.get("schemes", ["https"])),
            )
            for entry in data.get("domains", [])
        )
        paths = data.get("paths") or {}
        return cls(
            origins=origins,
            allow_paths=tuple(re.compile(p) for p in paths.get("allow", [])),
            deny_paths=tuple(re.compile(p) for p in paths.get("deny", [])),
            allow_actions=frozenset((data.get("actions") or {}).get("allow", [])),
        )

    def widen(self, base_url: str, reason: str) -> "Allowlist":
        """Permit one extra origin, keeping every path and action rule intact.

        This exists because the same capability is meant to run against a local
        Docker instance, an offline fixture on an ephemeral port, and a hosted
        tenant. Widening is deliberately narrow: it adds an origin an operator named
        on the command line, and it does not relax the deny list, the path rules or
        the action rules, which is where most of the protection lives. Every use is
        logged with its reason.
        """
        parts = urlsplit(base_url)
        if not parts.hostname:
            return self
        port = parts.port or DEFAULT_PORTS.get(parts.scheme, 80)
        origin = Origin(parts.hostname, frozenset({port}), frozenset({parts.scheme or "http"}))
        return replace(
            self,
            origins=self.origins + (origin,),
            notes=self.notes + (f"{parts.scheme}://{parts.hostname}:{port} added: {reason}",),
        )

    # -- questions ---------------------------------------------------------

    def check_url(self, url: str) -> Decision:
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()

        if scheme in INERT_SCHEMES or not url:
            return ALLOWED
        if not parts.hostname:
            return Decision(False, f"{url!r} has no host")

        if not any(o.accepts(scheme, parts.hostname, parts.port) for o in self.origins):
            shown = parts.port or DEFAULT_PORTS.get(scheme, "?")
            return Decision(False, f"origin {scheme}://{parts.hostname}:{shown} is not on the allowlist")

        path = _path_for_policy(parts.path or "/")
        for pattern in self.deny_paths:
            if pattern.search(path):
                return Decision(False, f"path {path!r} is explicitly denied by /{pattern.pattern}/")
        if not any(pattern.search(path) for pattern in self.allow_paths):
            return Decision(False, f"path {path!r} matches no allowed pattern")
        return ALLOWED

    def check_action(self, action: str) -> Decision:
        if action in self.allow_actions:
            return ALLOWED
        return Decision(False, f"action type {action!r} is not permitted")

    def permits(self, url: str) -> bool:
        return bool(self.check_url(url))

    # -- as a gate ---------------------------------------------------------

    def check(self, request: ActionRequest) -> None:
        """ActionGate protocol. Raises to deny."""
        action = request.action.value if hasattr(request.action, "value") else str(request.action)
        decision = self.check_action(action)
        if not decision:
            raise AllowlistDenied(request.url or request.location, decision.reason)

        target = request.url or request.location
        decision = self.check_url(target)
        if not decision:
            raise AllowlistDenied(target, decision.reason)

    def route_guard(self):
        """Predicate for ``WebPlaywrightDriver.add_route_guard``.

        Returns a denial reason to block the request, or None to let it through.
        """

        def guard(url: str, resource_type: str) -> str | None:
            decision = self.check_url(url)
            return None if decision else decision.reason

        return guard

    def describe(self) -> str:
        origins = ", ".join(
            f"{'/'.join(sorted(o.schemes))}://{o.host}:{','.join(str(p) for p in sorted(o.ports))}"
            for o in self.origins
        )
        return f"{len(self.origins)} origin(s) [{origins}], {len(self.allow_paths)} allowed paths, {len(self.deny_paths)} denied"


class BlockLog:
    """Collects denials so a run can report what it refused to do.

    A guard that silently drops requests is indistinguishable from a broken network,
    and whoever debugs it will spend an hour finding that out.
    """

    def __init__(self) -> None:
        self.blocked: list[tuple[str, str]] = []

    def guard_for(self, allowlist: Allowlist, on_block=None):
        def guard(url: str, resource_type: str) -> str | None:
            decision = allowlist.check_url(url)
            if decision:
                return None
            self.blocked.append((url, decision.reason))
            if on_block is not None:
                on_block(url, decision.reason, resource_type)
            return decision.reason

        return guard
