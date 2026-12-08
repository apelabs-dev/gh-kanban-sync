"""Single-flight lock for the due-review pass.

Three callers can run the due pass at the same time, each in its own process:
the router tail (a webhook delivery), the 15-minute reconcile and the
every-minute ``gh-sync due-reviews`` cron. One due row must never be dispatched
twice, so the pass runs under a non-blocking exclusive ``flock`` on
``<state dir>/due-reviews.lock``. A caller that finds the lock held skips its
pass: the holder is already dispatching, and whatever it missed is picked up by
the next tick.

``flock`` is released by the kernel when the holder exits or dies, so a crashed
pass can never leave a stale lock behind.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

try:  # POSIX only; the deployment target is macOS.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

LOCK_NAME = "due-reviews.lock"


def lock_path(ctx) -> Path:
    return Path(ctx.config.state_dir) / LOCK_NAME


@contextlib.contextmanager
def try_hold(ctx):
    """Yield ``True`` while holding the lock, ``False`` if another pass has it.

    Never blocks. If the lock file cannot be opened at all, the pass proceeds
    unlocked (yield ``True``) rather than going silent: a missed review is the
    worse failure.
    """
    handle = None
    if fcntl is not None:
        try:
            path = lock_path(ctx)
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a+")
        except Exception:
            handle = None
    if handle is None:
        yield True
        return
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
