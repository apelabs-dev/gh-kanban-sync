"""Notification routing.

Two mutually exclusive paths per call:

* ``direct=False`` (cron / no-agent): print ``[#dev] text`` to stdout in live
  mode. Under DRY_RUN, print nothing and append a ``discord.send`` record with
  ``mode="stdout"`` instead (cron delivers stdout, so printing would be a real
  send). Empty text does nothing in both modes.
* ``direct=True`` (webhook): send through ``hermes send -t discord:#dev -f -``
  inside :func:`actions.act`, so DRY_RUN logs it instead of sending it.

Never both.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from . import actions, notify_lines
from .kanban import scrubbed_env

CHANNEL_DIRECTORY_FILE = "channel_directory.json"


class NotifyError(Exception):
    pass


def _comparison_key(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except OSError:
        return path.expanduser()


def channel_directory_homes(config) -> list:
    """Ordered, de-duplicated homes that may hold ``channel_directory.json``.

    The invoking home is tried first (profile-local arrangement), then the
    explicit shared Kanban root, then the main home a profile is nested under.
    """
    home = Path(config.hermes_home).expanduser()
    candidates = [home]
    shared = getattr(config, "shared_kanban_home", None)
    if shared is not None:
        candidates.append(Path(shared).expanduser())
    if home.parent.name == "profiles":
        candidates.append(home.parent.parent)
    candidates.append(home.parent)

    homes = []
    seen = set()
    for candidate in candidates:
        key = _comparison_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        homes.append(candidate)
    return homes


def resolve_channel_home(ctx) -> Path:
    """The home whose ``channel_directory.json`` resolves channel names.

    Falls back from the invoking profile home to the shared root and the main
    home. A fallback logs one warning per context; no candidate at all is a
    hard :class:`NotifyError` that names every path tried.
    """
    invoking = Path(ctx.config.hermes_home).expanduser()
    homes = channel_directory_homes(ctx.config)
    for candidate in homes:
        if (Path(candidate) / CHANNEL_DIRECTORY_FILE).is_file():
            chosen = Path(candidate).expanduser()
            break
    else:
        tried = [
            Path(candidate) / CHANNEL_DIRECTORY_FILE
            for candidate in homes
        ]
        raise NotifyError(
            "cannot resolve the Discord channel directory: %s not found. "
            "Tried: %s. Run the gateway once from the main home so it writes "
            "%s, or set kanban.shared_home to the shared Kanban root."
            % (
                CHANNEL_DIRECTORY_FILE,
                ", ".join(str(path) for path in tried),
                CHANNEL_DIRECTORY_FILE,
            )
        )

    if _comparison_key(chosen) != _comparison_key(invoking):
        if not getattr(ctx, "_channel_dir_fallback_logged", False):
            ctx.logger.warning(
                "channel directory not found under %s; using %s instead"
                % (invoking, chosen),
                extra={
                    "event": "notify.channel_directory_fallback",
                    "fields": {
                        "invoking_home": str(invoking),
                        "channel_home": str(chosen),
                    },
                },
            )
            try:
                ctx._channel_dir_fallback_logged = True
            except AttributeError:
                pass
    return chosen


def resolve_target(ctx, kind: str) -> str:
    targets = ctx.config.discord.targets or {}
    if kind not in targets:
        raise NotifyError(
            "unknown notification kind %r; configured: %s"
            % (kind, ", ".join(sorted(targets)))
        )
    return targets[kind]


def _send_direct(home, target: str, text: str):
    argv = ["hermes", "send", "-t", "discord:%s" % target, "-f", "-"]
    proc = subprocess.run(
        argv,
        input=text,
        env=scrubbed_env(home),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise NotifyError(
            "hermes send failed with rc=%s: %s"
            % (proc.returncode, (proc.stderr or "").strip()[:300])
        )
    return proc


def notify(
    ctx,
    kind: str,
    text: str,
    *,
    direct: bool = False,
    repo: Optional[str] = None,
) -> Optional[str]:
    text = notify_lines.strip_marker(text)
    target = resolve_target(ctx, kind)
    if not text:
        return None
    line = "[%s] %s" % (target, text)

    if direct:
        def _fn():
            return _send_direct(resolve_channel_home(ctx), target, text)

        ctx.act(
            "discord.send",
            repo=repo,
            summary="send %s notification" % kind,
            payload={"target": "discord:%s" % target, "text": text},
            fn=_fn,
        )
        return line

    if ctx.dry_run:
        actions.apply_gate(
            True,
            ctx.config.state_dir,
            "discord.send",
            repo=repo,
            summary="send %s notification via stdout" % kind,
            payload={
                "target": "discord:%s" % target,
                "text": text,
                "mode": "stdout",
            },
            fn=lambda: None,
        )
        ctx.logger.debug(
            "dry-run: suppressed stdout notification", extra={"event": "notify.dry_run"}
        )
        return line

    print(line)
    return line
