"""gh-sync command line interface."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import time
from pathlib import Path

from . import (
    __version__,
    checkruns,
    discovery,
    forwarder,
    issues,
    notify_lines,
    plugins,
    prs,
    reconcile,
    review_post,
    router,
    triage_comment,
)
from .actions import dry_run_summary
from .config import ConfigError, load_config, with_overrides
from .context import build_context
from .gh import GitHubError


def _add_globals(parser, *, suppress: bool) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--config", dest="config", default=default, metavar="PATH")
    parser.add_argument("--state-dir", dest="state_dir", default=default, metavar="PATH")
    parser.add_argument(
        "--dry-run", dest="dry_run", action="store_true", default=default
    )
    parser.add_argument(
        "--no-dry-run", dest="dry_run", action="store_false", default=default
    )
    json_default = argparse.SUPPRESS if suppress else False
    parser.add_argument(
        "--json", dest="json", action="store_true", default=json_default
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh-sync",
        description="GitHub -> Hermes Kanban sync engine (C1 core).",
    )
    parser.add_argument("--version", action="version", version=__version__)
    _add_globals(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    handle = sub.add_parser("handle", help="handle one webhook event")
    _add_globals(handle, suppress=True)
    handle.add_argument("--event", required=True)
    handle.add_argument("--delivery", required=True)
    handle.add_argument("--file", metavar="PATH", help="payload JSON (stdin if omitted)")

    rec = sub.add_parser("reconcile", help="run the catch-up reconciliation pass")
    _add_globals(rec, suppress=True)

    due = sub.add_parser(
        "due-reviews",
        help="dispatch review rounds whose coalesce window has ended "
        "(cheap; for an every-minute cron)",
    )
    _add_globals(due, suppress=True)

    status = sub.add_parser("status", help="show config + state status")
    _add_globals(status, suppress=True)

    summary = sub.add_parser(
        "dry-run-summary", help="summarise would-be actions in dry-run.jsonl"
    )
    _add_globals(summary, suppress=True)

    events = sub.add_parser("events", help="list registered event handlers")
    _add_globals(events, suppress=True)

    label = sub.add_parser(
        "label", help="apply allowed type:/area:/priority: labels to an issue"
    )
    _add_globals(label, suppress=True)
    label.add_argument("repo")
    label.add_argument("number", type=int)
    label.add_argument("labels", nargs="+")

    retriage = sub.add_parser(
        "retriage", help="re-run triage for an open issue (new generation)"
    )
    _add_globals(retriage, suppress=True)
    retriage.add_argument("repo")
    retriage.add_argument("number", type=int)

    review_post.add_parser(sub, _add_globals)
    review_post.add_wait_parser(sub, _add_globals)
    triage_comment.add_parser(sub, _add_globals)
    prs.add_ping_parser(sub, _add_globals)
    approve = sub.add_parser(
        "approve-board", help="create a board for a repo and map it in config"
    )
    _add_globals(approve, suppress=True)
    approve.add_argument("repo")
    approve.add_argument("--board", default=None)

    return parser


def _load(args):
    config = load_config(args.config)
    return with_overrides(
        config, dry_run=getattr(args, "dry_run", None), state_dir=getattr(args, "state_dir", None)
    )


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _cmd_handle(args) -> int:
    if args.file:
        try:
            raw = Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print("gh-sync: cannot read payload file %s: %s" % (args.file, exc), file=sys.stderr)
            return 2
    else:
        raw = sys.stdin.read()

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        print("gh-sync: invalid JSON payload: %s" % exc, file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("gh-sync: payload must be a JSON object", file=sys.stderr)
        return 2

    config = _load(args)
    ctx = build_context(config)
    try:
        plugins.load_all(ctx.logger)
        outcome = router.handle_event(ctx, args.event, payload, args.delivery)
    finally:
        ctx.close()

    result = {
        "status": outcome.status,
        "handlers_run": outcome.handlers_run,
        "errors": outcome.errors,
        "event": args.event,
        "delivery_id": args.delivery,
    }
    if args.json:
        _print_json(result)
    else:
        line = "event %s delivery %s: %s (%d handler(s))" % (
            args.event,
            args.delivery,
            outcome.status,
            outcome.handlers_run,
        )
        if outcome.errors:
            line += " errors=%d" % len(outcome.errors)
        print(line)
    return 0 if outcome.status in ("handled", "ignored", "duplicate") else 2


def _cmd_reconcile(args) -> int:
    config = _load(args)
    ctx = build_context(config)
    notifications = []
    original_notify = ctx.notify_fn
    has_gh = ctx.gh is not None

    def _capture_notify(context, kind, text, *, direct=False, repo=None):
        text = notify_lines.strip_marker(text)
        result = original_notify(
            context, kind, text, direct=direct, repo=repo
        )
        target = (context.config.discord.targets or {}).get(kind)
        notifications.append(
            {
                "kind": kind,
                "target": target,
                "text": text,
                "direct": bool(direct),
                "repo": repo,
                "dry_run": bool(context.dry_run),
                "ok": result is not None and result is not False,
            }
        )
        return result

    try:
        plugins.load_all(ctx.logger)
        ctx.notify_fn = _capture_notify
        # C2/C3 notifications use the cron stdout path when direct=False.  Keep
        # that real behaviour but capture the text so `--json` stays pure JSON.
        captured_stdout = io.StringIO()
        with contextlib.redirect_stdout(captured_stdout):
            summary = reconcile.run_reconcile(ctx)
            # C5: the cron wrapper needs the forwarder health line to reach the
            # logs channel, so it rides along with the reconcile summary.  Only
            # this path records/consumes the edge-triggered state.
            summary["forwarder"] = forwarder.health(ctx, record_state=True)
        summary["notifications"] = notifications
        stray = captured_stdout.getvalue()
        if stray.strip():
            summary["stray_stdout"] = stray
    finally:
        ctx.close()

    if args.json:
        _print_json(summary)
    else:
        print(
            "reconcile: repos=%s kinds=%s errors=%s"
            % (summary["repos"], summary["kinds"], len(summary["errors"]))
        )
        for notification in notifications:
            if notification["dry_run"] or notification["direct"]:
                continue
            target = notification.get("target") or notification["kind"]
            print("[%s] %s" % (target, notification["text"]))
        for error in summary["errors"]:
            print("  error: %s" % error, file=sys.stderr)
    return 0 if has_gh else 2


# A due row that keeps failing is retried every minute; its error is surfaced
# at most once per hour so the failure channel is not flooded.
_DUE_ERROR_REPEAT_SECONDS = 3600
_DUE_ERRORS_KEY = "due_reviews_reported_errors"


def _unreported_due_errors(ctx, rows) -> list:
    errors = [row for row in rows if row.get("action") == "error"]
    if not errors:
        return []
    now = time.time()
    try:
        seen = json.loads(ctx.state.meta_get(_DUE_ERRORS_KEY) or "{}")
        if not isinstance(seen, dict):
            seen = {}
    except Exception:
        seen = {}
    seen = {
        sig: at
        for sig, at in seen.items()
        if isinstance(at, (int, float)) and now - at < 24 * 3600
    }
    fresh = []
    for row in errors:
        text = "%s#%s: %s" % (row.get("repo"), row.get("number"), row.get("error"))
        last = seen.get(text)
        if last is None or now - last >= _DUE_ERROR_REPEAT_SECONDS:
            fresh.append(text)
            seen[text] = now
    try:
        ctx.state.meta_set(_DUE_ERRORS_KEY, json.dumps(seen, sort_keys=True))
    except Exception:
        pass
    return fresh


def _cmd_due_reviews(args) -> int:
    """Run ONLY the due-review pass: one SQLite query when nothing is due.

    No reconcile, no repo listing, no head sweep. A nothing-due pass never
    touches the GitHub client (no token mint) or the kanban CLI.
    """
    config = _load(args)
    ctx = build_context(config)
    notifications = []
    original_notify = ctx.notify_fn

    def _capture_notify(context, kind, text, *, direct=False, repo=None):
        text = notify_lines.strip_marker(text)
        result = original_notify(context, kind, text, direct=direct, repo=repo)
        notifications.append(
            {
                "kind": kind,
                "target": (context.config.discord.targets or {}).get(kind),
                "text": text,
                "direct": bool(direct),
                "repo": repo,
                "dry_run": bool(context.dry_run),
                "ok": result is not None and result is not False,
            }
        )
        return result

    try:
        ctx.notify_fn = _capture_notify
        captured_stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(captured_stdout):
                rows = prs.run_due_pass(ctx)
        except Exception as exc:  # noqa: BLE001
            print(
                "gh-sync: due-reviews failed: %s: %s" % (type(exc).__name__, exc),
                file=sys.stderr,
            )
            return 2
        busy = rows is None
        rows = rows or []
        errors = _unreported_due_errors(ctx, rows)
    finally:
        ctx.close()

    summary = {
        "busy": busy,
        "due": len(rows),
        "results": rows,
        "errors": errors,
        "notifications": notifications,
    }
    stray = captured_stdout.getvalue()
    if stray.strip():
        summary["stray_stdout"] = stray
    if args.json:
        _print_json(summary)
    else:
        if busy:
            print("due-reviews: another pass is running; skipped")
        else:
            print("due-reviews: due=%s errors=%s" % (len(rows), len(errors)))
        for error in errors:
            print("  error: %s" % error, file=sys.stderr)
    return 0


def _status_payload(ctx) -> dict:
    entities = ctx.state.entity_counts()
    return {
        "org": ctx.config.org,
        "dry_run": ctx.dry_run,
        "schema_version": ctx.state.schema_version(),
        "config": str(ctx.config.source_path) if ctx.config.source_path else None,
        "kanban": ctx.config.kanban_status(),
        "kanban_home": {
            "source": (
                "shared" if ctx.config.shared_kanban_home else "profile"
            ),
            "path": str(ctx.config.kanban_home),
        },
        "reviews": ctx.config.reviews.status_line(),
        "checks": checkruns.status_line(ctx),
        "state_dir": str(ctx.config.state_dir),
        "boards": {repo: entry.board for repo, entry in sorted(ctx.config.repos.items())},
        "entities": entities,
        "pending_approvals": ctx.state.pending_approvals(),
        "last_delivery": ctx.state.last_delivery(),
        "forwarder": forwarder.health(ctx),
        "handlers": {event: len(fns) for event, fns in router.registered().items()},
    }


def _cmd_status(args) -> int:
    config = _load(args)
    ctx = build_context(config)
    try:
        plugins.load_all(ctx.logger)
        payload = _status_payload(ctx)
    finally:
        ctx.close()

    if args.json:
        _print_json(payload)
        return 0

    print("org:            %s" % payload["org"])
    print("dry_run:        %s" % str(payload["dry_run"]).lower())
    print("schema_version: %s" % payload["schema_version"])
    print("state_dir:      %s" % payload["state_dir"])
    print("config:         %s" % payload["config"])
    print(payload["kanban"])
    print(payload["reviews"])
    print(payload["checks"])
    print("boards:")
    for repo, board in payload["boards"].items():
        print("  %-20s -> %s" % (repo, board))
    if payload["entities"]:
        print("entities:")
        for row in payload["entities"]:
            print("  %s/%s: %s" % (row["repo"], row["kind"], row["n"]))
    else:
        print("entities:       none")
    print("pending approvals: %d" % len(payload["pending_approvals"]))
    last = payload["last_delivery"]
    fwd = payload["forwarder"]
    if last:
        age = fwd.get("last_event_age_seconds")
        suffix = "" if age is None else ", %s ago" % forwarder.format_age(age)
        print(
            "last event:     %s (%s%s)"
            % (last["event"], last["outcome"], suffix)
        )
    else:
        print("last event:     none")
    print(forwarder.report_lines(fwd)[0])
    if fwd.get("line"):
        print(fwd["line"])
    return 0


def _cmd_dry_run_summary(args) -> int:
    config = _load(args)
    path = Path(config.state_dir) / "dry-run.jsonl"
    summary = dry_run_summary(path)
    summary["path"] = str(path)
    if args.json:
        _print_json(summary)
        return 0
    print("dry-run log: %s" % path)
    print("total actions: %d" % summary["total"])
    for row in summary["by_repo_op"]:
        print("  %-20s %-24s %d" % (row["repo"] or "-", row["op"], row["count"]))
    return 0


def _cmd_events(args) -> int:
    plugins.load_all()
    registered = router.registered()
    payload = {
        event: [getattr(fn, "__name__", str(fn)) for fn in fns]
        for event, fns in sorted(registered.items())
    }
    if args.json:
        _print_json(payload)
        return 0
    if not payload:
        print("no handlers registered")
        return 0
    for event, names in payload.items():
        print("%s: %s" % (event, ", ".join(names)))
    return 0


def _cmd_label(args) -> int:
    from . import labels as labels_module

    config = _load(args)
    ctx = build_context(config)
    try:
        return labels_module.run_cli(
            ctx, args.repo, args.number, args.labels, as_json=args.json
        )
    except labels_module.LabelError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    except GitHubError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    finally:
        ctx.close()


def _cmd_retriage(args) -> int:
    config = _load(args)
    ctx = build_context(config)
    try:
        result = issues.retriage(ctx, args.repo, args.number)
    except issues.RetriageError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    except GitHubError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    finally:
        ctx.close()

    if args.json:
        _print_json(result)
    elif result["dry_run"]:
        print(
            "would create triager card for %s#%s (generation %s, dry-run)"
            % (result["repo"], result["number"], result["generation"])
        )
    elif result["triager_card"]:
        print(
            "%s#%s: created triager card %s (generation %s)"
            % (
                result["repo"],
                result["number"],
                result["triager_card"],
                result["generation"],
            )
        )
    else:
        print(
            "%s#%s: no triager card created (generation %s)"
            % (result["repo"], result["number"], result["generation"])
        )
    return 0


def _cmd_approve_board(args) -> int:
    config = _load(args)
    ctx = build_context(config)
    try:
        plugins.load_all(ctx.logger)
        result = discovery.approve_board(ctx, args.repo, args.board)
    except (ConfigError, discovery.DiscoveryError) as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            "gh-sync: approve-board failed: %s: %s" % (type(exc).__name__, exc),
            file=sys.stderr,
        )
        return 2
    finally:
        ctx.close()

    if args.json:
        _print_json(result)
    elif result.get("dry_run"):
        print("dry-run: would create board %s for %s" % (result["board"], args.repo))
    else:
        print("board %s created for %s" % (result["board"], args.repo))
    return 0


_COMMANDS = {
    "handle": _cmd_handle,
    "reconcile": _cmd_reconcile,
    "due-reviews": _cmd_due_reviews,
    "status": _cmd_status,
    "dry-run-summary": _cmd_dry_run_summary,
    "events": _cmd_events,
    "label": _cmd_label,
    "retriage": _cmd_retriage,
    "post-review": review_post.run,
    "wait-security": review_post.run_wait_security,
    "post-triage": triage_comment.run,
    "ping-review": prs.run_ping_review,
    "approve-board": _cmd_approve_board,
}


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    handler = _COMMANDS[args.command]
    try:
        return handler(args)
    except ConfigError as exc:
        print("gh-sync: config error: %s" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
