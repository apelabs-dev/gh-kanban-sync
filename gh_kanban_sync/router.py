"""Event router with delivery-id idempotency.

C2-C5 register handlers; they never edit this module.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Callable

Handler = Callable[[object, dict], None]


class SkipEvent(Exception):
    """Raised by a handler to say "nothing to do"; not an error."""


@dataclass
class Outcome:
    status: str
    handlers_run: int = 0
    errors: list = field(default_factory=list)


_exact: dict[str, list[tuple[int, int, Handler]]] = {}
_prefix: dict[str, list[tuple[int, int, Handler]]] = {}
_tails: list[Handler] = []
_counter = itertools.count()


def register(event: str, handler: Handler, *, priority: int = 0) -> None:
    _exact.setdefault(event, []).append((int(priority), next(_counter), handler))


def register_prefix(prefix: str, handler: Handler) -> None:
    _prefix.setdefault(prefix, []).append((0, next(_counter), handler))


def register_tail(handler: Handler) -> None:
    """Run *handler* once after a handled event's handlers.

    Tails are the sweep hooks: every handled event (pull_request, issues,
    check_run, ...) runs them, duplicates and ignored events do not.
    """
    _tails.append(handler)


def registered_tails() -> list[Handler]:
    return list(_tails)


def registered() -> dict[str, list[Handler]]:
    result: dict[str, list[Handler]] = {}
    for event, entries in _exact.items():
        result[event] = [entry[2] for entry in entries]
    for prefix, entries in _prefix.items():
        result.setdefault(prefix, []).extend(entry[2] for entry in entries)
    return result


def reset_registry() -> None:
    global _counter
    _exact.clear()
    _prefix.clear()
    _tails.clear()
    _counter = itertools.count()


def _ordered(entries):
    return [entry[2] for entry in sorted(entries, key=lambda e: (-e[0], e[1]))]


def handle_event(ctx, event: str, payload: dict, delivery_id: str) -> Outcome:
    try:
        first = ctx.state.mark_delivery(delivery_id, event)
    except Exception as exc:
        ctx.logger.exception("delivery bookkeeping failed", extra={"event": "router.error"})
        return Outcome("error", 0, ["delivery bookkeeping failed: %s" % exc])

    if not first:
        return Outcome("duplicate", 0, [])

    handlers = _ordered(_exact.get(event, []))
    for prefix, entries in _prefix.items():
        if event.startswith(prefix):
            handlers.extend(_ordered(entries))

    if not handlers:
        ctx.logger.debug(
            "unknown event %s" % event, extra={"event": "router.ignored"}
        )
        ctx.state.finish_delivery(delivery_id, "ignored")
        return Outcome("ignored", 0, [])

    errors = []
    handlers_run = 0
    for handler in handlers:
        handlers_run += 1
        try:
            handler(ctx, payload)
        except SkipEvent:
            continue
        except Exception as exc:
            ctx.logger.exception(
                "handler %s failed for %s" % (getattr(handler, "__name__", handler), event),
                extra={"event": "router.error"},
            )
            errors.append(
                "%s: %s: %s"
                % (getattr(handler, "__name__", "handler"), type(exc).__name__, exc)
            )

    for tail in _tails:
        try:
            tail(ctx, payload)
        except SkipEvent:
            continue
        except Exception as exc:
            ctx.logger.exception(
                "tail %s failed for %s" % (getattr(tail, "__name__", tail), event),
                extra={"event": "router.error"},
            )
            errors.append(
                "%s: %s: %s"
                % (getattr(tail, "__name__", "tail"), type(exc).__name__, exc)
            )

    status = "error" if errors else "handled"
    try:
        ctx.state.finish_delivery(delivery_id, status)
    except Exception as exc:
        errors.append("finish_delivery failed: %s" % exc)
        status = "error"
    return Outcome(status, handlers_run, errors)
