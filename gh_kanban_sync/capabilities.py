"""Runtime capability detection for the installed Hermes build.

The plugin must run on a stock Hermes that lacks newer Kanban primitives
(``reopen``, ``link-ref``, ``reclaim``) and on this machine where they exist.
Detection is best effort and never raises: an unreadable/failing
``hermes kanban --help`` means "not available", and the caller uses its
documented fallback.

``GH_SYNC_CAPABILITIES`` overrides detection (``none`` disables all of them; a
comma/space list enables exactly the named primitives). A process probes at
most once per ``(home, override)`` pair.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .kanban import scrubbed_env

REOPEN = "reopen"
LINK_REF = "link-ref"
RECLAIM = "reclaim"

_CHOICE_RE = re.compile(r"\{([^{}]*)\}")
_CACHE: dict[tuple[str, Optional[str]], "Capabilities"] = {}


@dataclass(frozen=True)
class Capabilities:
    reopen: bool = False
    link_ref: bool = False
    reclaim: bool = False
    source: str = "unknown"  # "probe" | "env" | "assumed"

    def missing(self) -> tuple[str, ...]:
        names = []
        if not self.reopen:
            names.append(REOPEN)
        if not self.link_ref:
            names.append(LINK_REF)
        if not self.reclaim:
            names.append(RECLAIM)
        return tuple(names)


def reset_cache() -> None:
    """Forget the memoised probe (tests call this around every test)."""
    _CACHE.clear()


def _parse_verbs(text: str) -> set[str]:
    """Return the subcommand names from the usage ``{...}`` choice set.

    The usage block may be wrapped over several lines, so the whole output is
    scanned rather than a single line. The first block that contains both
    ``create`` and ``show`` is trusted; anything else is ignored.
    """
    for match in _CHOICE_RE.finditer(text or ""):
        tokens = []
        for part in match.group(1).split(","):
            cleaned = " ".join(part.split())
            if cleaned:
                tokens.append(cleaned.split(" ")[0])
        names = set(tokens)
        if "create" in names and "show" in names:
            return names
    return set()


def _probe_verbs(adapter) -> tuple[set[str], bool]:
    """One ``hermes kanban --help`` call, returning ``(verbs, trusted)``.

    ``trusted`` is true only when a real usage choice set was parsed. A
    non-zero rc, garbage output or an exception yields ``(set(), False)`` and
    never raises; callers treat that as "cannot prove anything" rather than
    "the primitive is missing".
    """
    try:
        env = scrubbed_env(adapter.home, adapter.env)
        proc = adapter.runner(["hermes", "kanban", "--help"], env)
        rc = getattr(proc, "returncode", 0)
        if rc != 0:
            return set(), False
        verbs = _parse_verbs(getattr(proc, "stdout", "") or "")
        return verbs, bool(verbs)
    except Exception:
        return set(), False


def probe_kanban_verbs(adapter) -> set[str]:
    """The installed CLI's Kanban subcommands (empty set on any failure)."""
    return _probe_verbs(adapter)[0]


def _from_override(value: str) -> Capabilities:
    if value.strip().lower() == "none":
        return Capabilities(
            reopen=False, link_ref=False, reclaim=False, source="env"
        )
    tokens = {
        token.strip().lower()
        for token in re.split(r"[,\s]+", value)
        if token.strip()
    }
    return Capabilities(
        reopen=REOPEN in tokens,
        link_ref=LINK_REF in tokens or "link_ref" in tokens,
        reclaim=RECLAIM in tokens,
        source="env",
    )


def detect(adapter, env=None) -> Capabilities:
    """Detect the available primitives for *adapter*'s Hermes home.

    ``env`` defaults to ``os.environ``. A blank ``GH_SYNC_CAPABILITIES`` is
    treated as unset. Results are memoised per ``(home, override)``.
    """
    source_env = os.environ if env is None else env
    raw_override = (source_env or {}).get("GH_SYNC_CAPABILITIES")
    override = (
        str(raw_override).strip() if raw_override is not None else ""
    ) or None

    home = str(Path(adapter.home).expanduser())
    key = (home, override)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    if override is not None:
        caps = _from_override(override)
    else:
        verbs, trusted = _probe_verbs(adapter)
        caps = Capabilities(
            reopen=REOPEN in verbs,
            link_ref=LINK_REF in verbs,
            reclaim=RECLAIM in verbs,
            source="probe" if trusted else "assumed",
        )
    _CACHE[key] = caps
    return caps


def note_missing(ctx, cap: str, fallback: str) -> None:
    """Send one operator note per missing primitive, ever.

    The meta key is written even in dry-run (that state store is a throwaway),
    so a preview followed by a live run still notes it exactly once. A failed
    notification never fails the event.
    """
    key = "capability_notice:%s" % cap
    try:
        if ctx.state.meta_get(key):
            return
    except Exception:
        pass

    try:
        ctx.state.meta_set(key, "1")
    except Exception as exc:
        ctx.logger.debug(
            "could not record capability notice %s: %s" % (key, exc),
            extra={"event": "capabilities.notice_meta_failed"},
        )

    try:
        ctx.notify(
            "dev",
            "gh-sync: Hermes here has no %s primitive; falling back to %s."
            % (cap, fallback),
        )
    except Exception as exc:
        ctx.logger.debug(
            "could not send capability notice for %s: %s" % (cap, exc),
            extra={"event": "capabilities.notice_failed"},
        )


def router_env(env=None) -> tuple[Optional[str], Optional[str]]:
    """Read the H1 transport metadata ``(event, delivery)`` from the env.

    Blanks are rejected (treated as missing). Both are returned verbatim; the
    delivery id is never hashed or shortened.
    """
    data = os.environ if env is None else env
    raw_event = (data or {}).get("HERMES_WEBHOOK_EVENT_TYPE")
    raw_delivery = (data or {}).get("HERMES_WEBHOOK_DELIVERY_ID")
    event = str(raw_event).strip() if raw_event is not None else ""
    delivery = (
        str(raw_delivery).strip() if raw_delivery is not None else ""
    )
    return (event or None, delivery or None)
