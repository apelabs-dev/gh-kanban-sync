"""Webhook forwarder health for ``gh-sync status``.

The launchd job ``com.hermes.gh-webhook-forward`` runs ``gh webhook forward``.
Nothing outside this module may signal or restart it: the probe is read-only.

Only a genuine ``gh webhook forward`` process for the configured org and the
local route URL counts as alive.  Liveness is the *only* evidence used for the
cron alert: a quiet event stream with a running forwarder is not a problem, and
``pushed_at``/``updated_at`` on a repository moves for things the forwarder does
not subscribe to.  Event age is reported for humans, never alerted on.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from datetime import datetime
from typing import Optional

FORWARDER_PATTERN = "gh webhook forward"
LAUNCHD_LABEL = "com.hermes.gh-webhook-forward"
TARGET_URL = "http://localhost:8644/webhooks/gh-kanban-sync"
STATE_KEY = "forwarder_state"
STATE_UP = "up"
STATE_DOWN = "down"

_SHELL_PREFIXES = {
    "-lc",
    "-c",
    "-l",
    "bash",
    "zsh",
    "sh",
    "/bin/bash",
    "/bin/zsh",
    "/bin/sh",
}


def _format_age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "never"
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return "never"
    if value < 0:
        value = 0
    if value < 60:
        return "%ds" % value
    minutes = value // 60
    if minutes < 60:
        return "%dm" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return "%dh%dm" % (hours, minutes)
    days, hours = divmod(hours, 24)
    return "%dd%dh" % (days, hours)


def format_age(seconds: Optional[int]) -> str:
    """Public alias used by the CLI status line."""
    return _format_age(seconds)


def _parse_iso(value) -> Optional[float]:
    if not value or not isinstance(value, str):
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def _tokens(command: str) -> list:
    try:
        raw = shlex.split(command)
    except ValueError:
        raw = command.split()
    flat = []
    for token in raw:
        # ``ps`` may render ``bash -lc "gh webhook forward ..."`` as one arg.
        if any(char.isspace() for char in token):
            flat.extend(token.split())
        else:
            flat.append(token)
    return flat


def _flag_value(tokens: list, flag: str, expected: str) -> bool:
    prefix = "--%s=" % flag
    for index, token in enumerate(tokens):
        if token == prefix + expected:
            return True
        if (
            token == "--%s" % flag
            and index + 1 < len(tokens)
            and tokens[index + 1] == expected
        ):
            return True
    return False


def _matches_forwarder_command(command: str, org: Optional[str], url: Optional[str]) -> bool:
    tokens = _tokens(command or "")
    for index, token in enumerate(tokens):
        if os.path.basename(token) != "gh":
            continue
        if tokens[index + 1:index + 3] != ["webhook", "forward"]:
            continue
        if index > 0 and tokens[index - 1] not in _SHELL_PREFIXES:
            # Reject wrappers such as ``bash -c echo gh webhook forward ...``.
            continue
        rest = tokens[index + 3:]
        if org is not None and not _flag_value(rest, "org", str(org)):
            continue
        if url is not None and not _flag_value(rest, "url", str(url)):
            continue
        return True
    return False


def forwarder_pids(
    pattern: str = FORWARDER_PATTERN,
    ps_output: Optional[str] = None,
    *,
    org: Optional[str] = None,
    url: Optional[str] = None,
) -> list:
    """Return genuine forwarder PIDs. Never signals and never prints argv."""
    if ps_output is None:
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            ps_output = proc.stdout or ""
        except Exception:
            ps_output = ""

    pids = []
    for line in (ps_output or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid_text, command = parts
        if pattern and pattern not in command:
            continue
        if not _matches_forwarder_command(command, org, url):
            continue
        try:
            pids.append(int(pid_text))
        except ValueError:
            continue
    return pids


def _down_line() -> str:
    return (
        "gh-sync: webhook forwarder is not running (launchd job %s has no "
        "process)" % LAUNCHD_LABEL
    )


def _recovered_line(pids: list) -> str:
    pid_text = ", ".join(str(pid) for pid in pids)
    return "gh-sync: webhook forwarder is running again (pid %s)" % pid_text


def _read_state(ctx) -> tuple:
    """Return ``(stored, read_ok)``; never raises.

    ``read_ok`` is False when the meta table could not be read.  In that case
    the caller stays silent: a broken state read must not become a false alarm.
    """
    try:
        return ctx.state.meta_get(STATE_KEY), True
    except Exception:
        return None, False


def _write_state(ctx, value: str) -> bool:
    """Persist the edge state; return False instead of raising."""
    try:
        ctx.state.meta_set(STATE_KEY, value)
        return True
    except Exception:
        return False


def health(
    ctx,
    *,
    now: Optional[float] = None,
    stale_after: int = 1800,
    ps_output: Optional[str] = None,
    record_state: bool = False,
) -> dict:
    """Report forwarder liveness and event age.

    ``record_state=True`` (the reconcile/cron path only) turns liveness into an
    edge-triggered alert persisted in the ``meta`` table: one line on a
    down transition, one on recovery, silence otherwise.  The default is
    read-only so a human running ``gh-sync status`` never consumes the cron's
    transition and never writes state.

    Makes no GitHub API calls at all.
    """
    current = time.time() if now is None else float(now)
    org = getattr(getattr(ctx, "config", None), "org", None)
    pids = forwarder_pids(
        ps_output=ps_output, org=org, url=TARGET_URL
    )
    alive = bool(pids)

    last = None
    try:
        last = ctx.state.last_delivery()
    except Exception:
        last = None

    last_event_at = last.get("received_at") if last else None
    received_ts = _parse_iso(last_event_at)
    last_event_age_seconds = (
        int(current - received_ts) if received_ts is not None else None
    )
    if last_event_age_seconds is not None and last_event_age_seconds < 0:
        last_event_age_seconds = 0
    stale = last_event_age_seconds is None or last_event_age_seconds > stale_after

    line = None
    if record_state:
        stored, read_ok = _read_state(ctx)
        if read_ok:
            if not alive:
                if stored != STATE_DOWN:
                    # Emit only once the down edge is persisted, so a write
                    # failure can never turn into a repeating false alarm.
                    if _write_state(ctx, STATE_DOWN):
                        line = _down_line()
            elif stored == STATE_DOWN:
                if _write_state(ctx, STATE_UP):
                    line = _recovered_line(pids)
            elif stored != STATE_UP:
                # First run ever, forwarder alive: remember it silently so a
                # later down transition can alert.
                _write_state(ctx, STATE_UP)

    return {
        "alive": alive,
        "pids": pids,
        "last_event_at": last_event_at,
        "last_event_age_seconds": last_event_age_seconds,
        "stale": bool(stale),
        "line": line,
    }


def report_lines(health_dict: dict) -> list:
    """Three short human lines for ``gh-sync status``."""
    pids = health_dict.get("pids") or []
    if health_dict.get("alive"):
        first = "forwarder: alive (pid %s)" % ", ".join(str(pid) for pid in pids)
    else:
        first = "forwarder: dead"

    last_event_at = health_dict.get("last_event_at")
    if last_event_at:
        second = "last event: %s (%s ago)" % (
            last_event_at,
            _format_age(health_dict.get("last_event_age_seconds")),
        )
    else:
        second = "last event: none"

    if health_dict.get("line"):
        third = health_dict["line"]
    elif not health_dict.get("last_event_at"):
        third = "webhook: no events yet"
    elif health_dict.get("stale"):
        third = "webhook: stale"
    else:
        third = "webhook: ok"
    return [first, second, third]
