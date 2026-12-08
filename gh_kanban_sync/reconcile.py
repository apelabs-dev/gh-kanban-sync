"""Catch-up reconciliation skeleton.

C1 only discovers active repos and dispatches to registered reconcilers.
Reconciliation is read-only in C1: this module never creates or mutates cards.

Two registration shapes:

* :func:`register_reconciler` — one call per active org repo, ``fn(ctx, repo)``.
* :func:`register_global_reconciler` — one call per pass, ``fn(ctx)``, for
  cross-repo work that is not scoped to an org repo (C4's outside-repo
  pr-watch). Added by C4; a global reconciler does not need ``ctx.gh``.
"""

from __future__ import annotations

from typing import Any, Callable

Reconciler = Callable[[object, str], None]
GlobalReconciler = Callable[[object], Any]

_reconcilers: dict[str, list[Reconciler]] = {}
_global_reconcilers: list[GlobalReconciler] = []


def register_reconciler(kind: str, fn: Reconciler) -> None:
    if kind not in ("issue", "pr"):
        raise ValueError("reconciler kind must be 'issue' or 'pr', got %r" % (kind,))
    _reconcilers.setdefault(kind, []).append(fn)


def register_global_reconciler(fn: GlobalReconciler) -> None:
    """Register a cross-repo reconciler that runs once per pass.

    Idempotent: re-registering the same callable (or a callable with the same
    qualified name) is a no-op, so a second ``plugins.load_all()`` cannot make
    the pass run everything twice.
    """
    name = _global_name(fn)
    for existing in _global_reconcilers:
        if _global_name(existing) == name:
            return
    _global_reconcilers.append(fn)


def _global_name(fn) -> str:
    module = getattr(fn, "__module__", "") or ""
    return "%s.%s" % (module, getattr(fn, "__name__", str(fn)))


def reset_reconcilers() -> None:
    _reconcilers.clear()
    _global_reconcilers.clear()


def registered_reconcilers() -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {kind: list(fns) for kind, fns in _reconcilers.items()}
    if _global_reconcilers:
        result["global"] = list(_global_reconcilers)
    return result


def _note_processed(summary, repo_name, kind, result) -> None:
    """Count one completed call and surface a partial failure as a warning."""
    summary["processed"] += 1
    if not isinstance(result, dict):
        return
    # Only a reconciler that reports a row COUNT belongs here. pr-watch, for
    # example, returns its failures as a list under the same key and already
    # alerts on them; turning that into a "N row(s) failed" line would print a
    # list repr at the logs channel.
    count = result.get("errors")
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return
    summary["warnings"].append(
        "%s %s: %s row(s) failed; first: %s"
        % (repo_name, kind, count, result.get("first_error"))
    )


def run_reconcile(ctx) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "repos": 0,
        "kinds": {kind: {"calls": 0, "errors": 0} for kind in sorted(_reconcilers)},
        "errors": [],
        "warnings": [],
        "processed": 0,
    }

    # Global (cross-repo) reconcilers run once per pass and do not need the App
    # client, so they go before the ctx.gh check.
    if _global_reconcilers:
        summary["globals"] = []
        for fn in list(_global_reconcilers):
            name = _global_name(fn)
            try:
                result = fn(ctx)
                _note_processed(summary, name, "global", result)
                summary["globals"].append({"name": name, "ok": True, "result": result})
            except Exception as exc:  # noqa: BLE001
                summary["globals"].append(
                    {
                        "name": name,
                        "ok": False,
                        "error": "%s: %s" % (type(exc).__name__, exc),
                    }
                )
                summary["errors"].append(
                    "global %s: %s: %s" % (name, type(exc).__name__, exc)
                )
                logger = getattr(ctx, "logger", None)
                if logger:
                    logger.exception(
                        "global reconciler %s failed" % name,
                        extra={"event": "reconcile.error"},
                    )

    if ctx.gh is None:
        summary["errors"].append("no GitHub client configured")
        return summary

    repos = ctx.gh.get_all(
        "/orgs/%s/repos" % ctx.config.org, {"per_page": 100, "type": "all"}
    )
    active = [
        repo
        for repo in repos
        if isinstance(repo, dict) and not repo.get("archived") and not repo.get("disabled")
    ]
    summary["repos"] = len(active)

    for repo in active:
        name = repo.get("full_name") or repo.get("name")
        for kind, fns in _reconcilers.items():
            for fn in fns:
                try:
                    result = fn(ctx, name)
                    summary["kinds"][kind]["calls"] += 1
                    _note_processed(summary, name, kind, result)
                except Exception as exc:
                    summary["kinds"][kind]["errors"] += 1
                    summary["errors"].append(
                        "%s %s: %s: %s" % (name, kind, type(exc).__name__, exc)
                    )
                    ctx.logger.exception(
                        "reconciler failed for %s" % name,
                        extra={"event": "reconcile.error"},
                    )
    return summary
