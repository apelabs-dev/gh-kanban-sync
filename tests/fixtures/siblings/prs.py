"""PR review cards (C3).

The pull_request event only dispatches *review cards*; a push that arrives
while a review is queued re-arms a debounce timer instead of creating a second
card. Every board mutation goes through the Kanban adapter (which self-gates
through :func:`actions.apply_gate`), and every GitHub write goes through
``ctx.gh.write``. Reads are unguarded but never mutate anything.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import kanban, reconcile, router
from .kanban import KanbanError, scrubbed_env
from .state import Entity

REVIEW_GUIDE_SUBDIR = ("kanban", "review-guides")
VERDICTS = ("Ship", "Ship with nits", "Changes needed", "Blocked")
SOURCE_CARD_RE = re.compile(r"(?<![0-9A-Za-z_])t_[0-9a-f]{8}(?![0-9A-Za-z_])")
PULL_REQUEST_ACTIONS = ("opened", "ready_for_review", "reopened", "synchronize", "closed")

# _kanban_verb covers CLI verbs the adapter does not wrap. The existing action
# gate only knows a fixed set of ops, so the state-changing verbs map onto the
# closest allowed op; the payload still carries the exact argv that would run.
_VERB_OPS = {
    "promote": "kanban.edit",
    "reopen-review": "kanban.edit",
    "unblock": "kanban.unblock",
    "assign": "kanban.assign",
}


# -- clock helpers --------------------------------------------------------
def utcnow() -> datetime:
    """Clock indirection so tests can monkeypatch ``prs.utcnow``."""
    return datetime.now(timezone.utc)


def iso(dt) -> str:
    """Same ``...Z`` format as ``state.utcnow_iso`` (lexicographically sortable)."""
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# -- payload helpers ------------------------------------------------------
def repo_name(payload) -> str:
    full_name = (payload.get("repository") or {}).get("full_name") or ""
    return full_name.rstrip("/").split("/")[-1] if full_name else ""


def source_card_ref(text) -> Optional[str]:
    if not text:
        return None
    match = SOURCE_CARD_RE.search(str(text))
    return match.group(0) if match else None


def _skip(ctx, message: str) -> None:
    ctx.logger.debug(message, extra={"event": "prs.skip"})
    raise router.SkipEvent(message)


# -- event entry point ----------------------------------------------------
def handle_pull_request(ctx, payload) -> None:
    action = payload.get("action")
    if action not in PULL_REQUEST_ACTIONS:
        _skip(ctx, "pull_request action %r is not handled" % (action,))

    repo = repo_name(payload)
    if not repo or ctx.config.board_for(repo) is None:
        _skip(ctx, "pull_request repo %r is not mapped to a board" % (repo,))

    pr = payload.get("pull_request") or {}
    number = payload.get("number") or pr.get("number")
    if not number:
        _skip(ctx, "pull_request payload has no number")

    login = (pr.get("user") or {}).get("login") or ""
    if ctx.config.is_bot(login):
        _skip(ctx, "pull_request author %r is a bot" % (login,))

    if pr.get("draft") is True and action != "ready_for_review":
        _skip(ctx, "draft pull_request produces no review card")

    if action == "closed":
        _on_closed(ctx, repo, number, pr)
    elif action == "reopened":
        _on_reopened(ctx, repo, number, pr)
    elif action in ("opened", "ready_for_review"):
        _ensure_card(ctx, repo, number, pr, round_no=None)
    elif action == "synchronize":
        _on_synchronize(ctx, repo, number, pr)

    process_due_reviews(ctx, repo=repo)


# -- card creation --------------------------------------------------------
def _ensure_card(
    ctx, repo, number, pr, *, round_no=None, previous_card=None
) -> Optional[str]:
    entity = ctx.state.get_entity(repo, "pr", number)
    if entity is not None and entity.card_id:
        return entity.card_id

    sha = (pr.get("head") or {}).get("sha")
    body = build_brief(
        ctx, repo, number, pr, round_no=round_no or 1, previous_sha=None
    )
    board = ctx.config.board_for(repo)
    title = "Review PR #%s — %s" % (number, _pr_title(pr))
    if (round_no or 1) > 1:
        title += " (round %s)" % (round_no or 1)

    parents = [previous_card] if previous_card else ()
    result = ctx.kanban.create_card(
        repo,
        number,
        kind="pr",
        title=title,
        body=body,
        board=board,
        triage=False,
        assignee="reviewer",
        parents=parents,
        idempotency_key="gh:%s!%s" % (repo, number),
    )
    card_id = result.get("id") if isinstance(result, dict) else None

    if card_id:
        ctx.state.set_card(repo, "pr", number, card_id, board)

    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_head_sha=sha,
        last_reviewed_sha=sha,
        last_updated_at=pr.get("updated_at"),
        status="review_requested",
        review_due_at=None,
    )
    _set_round(ctx, repo, number, round_no or 1)

    if card_id:
        head = pr.get("head") or {}
        ref = source_card_ref("%s %s" % (head.get("ref") or "", pr.get("body") or ""))
        if ref:
            link_review_to_source(
                ctx, repo, card_id, board, ref, number=number
            )

    return card_id


def _on_synchronize(ctx, repo, number, pr) -> None:
    sha = (pr.get("head") or {}).get("sha")
    now = utcnow()
    entity = ctx.state.get_entity(repo, "pr", number)
    if entity is None:
        # The engine missed ``opened``; treat this push as the first review.
        _ensure_card(ctx, repo, number, pr)
        return

    due = iso(
        now
        + timedelta(seconds=ctx.config.timing.review_debounce_seconds)
    )
    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_head_sha=sha,
        last_updated_at=pr.get("updated_at"),
        status="debouncing",
        review_due_at=due,
    )


# -- due-review sweep -----------------------------------------------------
def process_due_reviews(ctx, *, repo=None, now=None) -> list:
    if now is None:
        now = utcnow()
    stamp = iso(now)

    sql = (
        "SELECT * FROM entities WHERE kind='pr' "
        "AND review_due_at IS NOT NULL AND review_due_at <= ?"
    )
    params = [stamp]
    if repo is not None:
        sql += " AND repo=?"
        params.append(repo)

    rows = ctx.state.conn.execute(sql, params).fetchall()
    results = []
    for row in rows:
        entity = Entity(**dict(row))
        if entity.last_head_sha == entity.last_reviewed_sha:
            ctx.state.upsert_entity(
                entity.repo, "pr", entity.number, review_due_at=None
            )
            results.append(
                {
                    "repo": entity.repo,
                    "number": entity.number,
                    "action": "noop",
                    "card_id": entity.card_id,
                }
            )
            continue

        outcome = _next_review_round(ctx, entity, now)
        action = outcome.get("action") or "noop"
        card_id = outcome.get("card_id") or entity.card_id
        if action != "deferred":
            ctx.state.upsert_entity(
                entity.repo,
                "pr",
                entity.number,
                last_reviewed_sha=entity.last_head_sha,
                review_due_at=None,
                status="review_requested",
            )
        results.append(
            {
                "repo": entity.repo,
                "number": entity.number,
                "action": action,
                "card_id": card_id,
            }
        )
    return results


def reconcile_prs(ctx, repo_full_name) -> None:
    short_name = (repo_full_name or "").rstrip("/").split("/")[-1]
    process_due_reviews(ctx, repo=short_name)


# -- reopen-the-same-card state machine -----------------------------------
def _next_review_round(ctx, entity, now, pr=None) -> dict:
    repo = entity.repo
    number = entity.number
    board = (
        entity.board
        or ctx.config.board_for(repo)
        or ctx.config.unmapped_repo.board
    )

    status = _card_status(ctx, entity.card_id, board)

    if status is None:
        if entity.card_id:
            # The card exists but its board could not be read back. Re-arm the
            # timer instead of dropping the pending re-review: the next
            # reconcile retries, and `gh-sync status` still shows it as due.
            due = iso(
                now
                + timedelta(seconds=ctx.config.timing.review_debounce_seconds)
            )
            ctx.state.upsert_entity(
                repo, "pr", number, review_due_at=due, status="debouncing"
            )
            return {"action": "deferred", "card_id": entity.card_id}
        card_id = _ensure_card(
            ctx, repo, number, pr if pr is not None else _fetch_pr(ctx, repo, number),
            round_no=1,
        )
        return {"action": "created", "card_id": card_id}

    if status == "running":
        due = iso(
            now
            + timedelta(seconds=ctx.config.timing.review_debounce_seconds)
        )
        ctx.state.upsert_entity(
            repo, "pr", number, review_due_at=due, status="debouncing"
        )
        return {"action": "deferred", "card_id": entity.card_id}

    data = _pr_with_head(
        pr if pr is not None else _fetch_pr(ctx, repo, number), entity
    )
    round_no = _current_round(ctx, repo, number) + 1

    if status in ("done", "archived"):
        card_id = _create_continuation(ctx, entity, data, round_no, board)
        _set_round(ctx, repo, number, round_no)
        return {"action": "created", "card_id": card_id}

    title = _title_for(number, data, round_no)
    body = build_brief(
        ctx,
        repo,
        number,
        data,
        round_no=round_no,
        previous_sha=entity.last_reviewed_sha,
    )
    ctx.kanban.edit_card(
        entity.card_id, board=board, title=title, body=body, repo=repo
    )
    ctx.kanban.assign(entity.card_id, "reviewer", board=board, repo=repo)

    if status == "todo":
        _kanban_verb(ctx, board, "promote", entity.card_id, repo=repo)
    elif status in ("blocked", "scheduled"):
        ctx.kanban.unblock(entity.card_id, board=board, repo=repo)
    elif status == "review":
        _kanban_verb(ctx, board, "reopen-review", entity.card_id, repo=repo)

    _set_round(ctx, repo, number, round_no)
    return {"action": "reopened", "card_id": entity.card_id}


def _create_continuation(ctx, entity, pr, round_no, board) -> Optional[str]:
    sha = (pr.get("head") or {}).get("sha") or entity.last_head_sha or ""
    title = _title_for(entity.number, pr, round_no)
    body = build_brief(
        ctx,
        entity.repo,
        entity.number,
        pr,
        round_no=round_no,
        previous_sha=entity.last_reviewed_sha,
    )
    result = ctx.kanban.create_card(
        entity.repo,
        entity.number,
        kind="pr",
        title=title,
        body=body,
        board=board,
        triage=False,
        assignee="reviewer",
        parents=[entity.card_id] if entity.card_id else (),
        idempotency_key="gh:%s!%s@%s" % (entity.repo, entity.number, sha[:12]),
    )
    new_id = result.get("id") if isinstance(result, dict) else None
    if new_id:
        ctx.state.set_card(
            entity.repo, "pr", entity.number, new_id, board
        )
        return new_id
    return entity.card_id


# -- close / reopen -------------------------------------------------------
def _on_closed(ctx, repo, number, pr) -> None:
    entity = ctx.state.get_entity(repo, "pr", number)
    card = entity.card_id if entity is not None else None
    if not card:
        if entity is not None:
            ctx.state.upsert_entity(
                repo, "pr", number, review_due_at=None
            )
        return

    board = entity.board or ctx.config.board_for(repo)
    sha = (pr.get("head") or {}).get("sha") or entity.last_head_sha or ""

    if pr.get("merged") is True:
        # The reviewer usually finishes before the merge, so `complete` on an
        # already-done card is the normal case, not an error (the CLI exits 1
        # for a terminal task). Only complete a card that is not yet closed.
        if _card_status(ctx, card, board) not in ("done", "archived"):
            ctx.kanban.complete(
                card,
                board=board,
                summary="PR #%s merged (%s)" % (number, sha),
                repo=repo,
            )
        ctx.state.upsert_entity(
            repo, "pr", number, status="merged", review_due_at=None
        )
        return

    login = (pr.get("user") or {}).get("login") or "unknown"
    reason = pr.get("state_reason") or "closed"
    ctx.kanban.comment(
        card,
        "PR #%s closed without merge (by @%s): %s" % (number, login, reason),
        board=board,
        repo=repo,
    )
    ctx.kanban.archive(card, board=board, repo=repo)
    ctx.state.upsert_entity(
        repo, "pr", number, status="closed", review_due_at=None
    )


def _on_reopened(ctx, repo, number, pr) -> None:
    entity = ctx.state.get_entity(repo, "pr", number)
    if entity is None:
        _ensure_card(ctx, repo, number, pr)
        return

    sha = (pr.get("head") or {}).get("sha")
    if sha and sha != entity.last_head_sha:
        ctx.state.upsert_entity(repo, "pr", number, last_head_sha=sha)
        entity = ctx.state.get_entity(repo, "pr", number)

    reviewed_sha = entity.last_reviewed_sha
    outcome = _next_review_round(ctx, entity, utcnow(), pr=pr)
    if outcome.get("action") != "deferred":
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            last_reviewed_sha=entity.last_head_sha or reviewed_sha,
            review_due_at=None,
            status="review_requested",
        )


# -- brief rendering ------------------------------------------------------
def build_brief(ctx, repo, number, pr, *, round_no=1, previous_sha=None) -> str:
    full_name = "%s/%s" % (ctx.config.org, repo)
    title = _pr_title(pr)
    user = pr.get("user") or {}
    base = pr.get("base") or {}
    head = pr.get("head") or {}
    board = ctx.config.board_for(repo) or ctx.config.unmapped_repo.board

    if pr.get("merged") is True:
        state = "merged"
    elif pr.get("draft") is True:
        state = "draft"
    elif pr.get("state") == "closed":
        state = "closed"
    else:
        state = "open"

    state_line = "%s · Round %s" % (state, round_no)
    if previous_sha:
        state_line += " · previous reviewed sha %s" % str(previous_sha)[:12]

    guide = _read_guide(ctx, repo)
    if guide is None:
        guide_block = "no guide yet — generic review (note this in the report)"
    else:
        guide_block = "```text\n%s\n```" % guide.rstrip("\n")

    sha = head.get("sha") or ""
    ci = ci_summary(ctx, full_name, sha)

    return "\n".join(
        [
            "# Review PR #%s — %s" % (number, title),
            "",
            "- PR: https://github.com/%s/pull/%s" % (full_name, number),
            "- Author: @%s (%s)"
            % (user.get("login") or "unknown", user.get("type") or "User"),
            "- Base: %s @ %s"
            % (base.get("ref") or "?", str(base.get("sha") or "")[:12]),
            "- Head: %s @ %s" % (head.get("ref") or "?", sha),
            "- State: %s" % state_line,
            "- Board: %s · Assignee: reviewer" % board,
            "",
            "## CI status",
            ci,
            "",
            "## Review guide — %s" % repo,
            guide_block,
            "",
            "## Depth",
            "…diff + guide + CI status only; only the cheap checks the guide "
            "names; never re-run CI, never push, never merge, never approve.",
            "",
            "## Verdict (pick one)",
            " / ".join(VERDICTS),
            "",
            "## Deliver",
            "1. `gh-sync post-review %s %s --verdict \"<verdict>\" --body-file <report.md>`"
            % (repo, number),
            "2. same report as a comment on this card",
            "3. one `[#dev] review #%s <verdict> — <one-line>` ping" % (number,),
            "",
            "## Workspace",
            "git fetch origin pull/%s/head" % (number,),
            "git worktree add --detach ~/projects/ghks-review-%s-%s FETCH_HEAD"
            % (repo, number),
            "...review...",
            "git worktree remove --force ~/projects/ghks-review-%s-%s"
            % (repo, number),
            "(no local checkout configured for %s -> review the GitHub diff "
            "through the API and say so)" % (repo,),
            "",
        ]
    )


def _read_guide(ctx, repo) -> Optional[str]:
    path = ctx.config.hermes_home.joinpath(*REVIEW_GUIDE_SUBDIR) / (
        "%s.md" % repo
    )
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def ci_summary(ctx, full_name, sha) -> str:
    if ctx.gh is None:
        return "CI status unavailable (no GitHub client)"
    try:
        runs_resp = ctx.gh.get(
            "/repos/%s/commits/%s/check-runs" % (full_name, sha)
        )
        status_resp = ctx.gh.get(
            "/repos/%s/commits/%s/status" % (full_name, sha)
        )
        runs_data = runs_resp.json() or {}
        status_data = status_resp.json() or {}

        runs = runs_data.get("check_runs") or []
        statuses = status_data.get("statuses") or []

        success = 0
        skipped = 0
        failing = 0
        pending = 0
        failing_names = []

        for run in runs:
            conclusion = str(run.get("conclusion") or "").lower()
            name = run.get("name") or run.get("id") or "check"
            if conclusion == "success":
                success += 1
            elif conclusion in ("skipped", "neutral"):
                skipped += 1
            elif conclusion in (
                "failure",
                "timed_out",
                "cancelled",
                "action_required",
                "stale",
            ):
                failing += 1
                failing_names.append(str(name))
            else:
                pending += 1

        for status in statuses:
            state = str(status.get("state") or "").lower()
            context = status.get("context") or "status"
            if state == "success":
                success += 1
            elif state in ("failure", "error"):
                failing += 1
                failing_names.append(str(context))
            elif state == "pending":
                pending += 1
            else:
                skipped += 1

        total = len(runs) + len(statuses)
        if failing:
            combined = "failure"
        elif pending:
            combined = "pending"
        else:
            combined = status_data.get("state") or "success"
        line = "state: %s · %d check(s): %d success, %d skipped, %d failing" % (
            combined,
            total,
            success,
            skipped,
            failing,
        )
        if pending:
            line += ", %d pending" % pending
        if failing_names:
            line += "\nfailing: %s" % ", ".join(failing_names)
        return line
    except Exception as exc:
        return "CI status unavailable (%s)" % _short_error(exc)


def _short_error(exc) -> str:
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return text[:120]


# -- source card (t_xxx) linking -----------------------------------------
def find_source_card(ctx, ref) -> Optional[tuple]:
    if not ref:
        return None

    argv = ["hermes", "kanban", "boards", "list", "--json"]
    slugs = []
    try:
        stdout = _run_read(ctx, argv)
        data = kanban._extract_json(stdout, list)
        for item in data:
            if isinstance(item, dict) and item.get("slug"):
                slugs.append(str(item["slug"]))
    except Exception as exc:
        ctx.logger.debug(
            "boards list failed: %s" % exc,
            extra={"event": "prs.boards_list_failed"},
        )

    if not slugs:
        fallback = []
        for slug in (ctx.config.unmapped_repo.board, "default"):
            if slug and slug not in fallback:
                fallback.append(slug)
        slugs = fallback

    for slug in slugs:
        try:
            ctx.kanban.show(ref, board=slug)
            return (ref, slug)
        except KanbanError:
            continue
        except Exception as exc:
            ctx.logger.debug(
                "show %s on %s failed: %s" % (ref, slug, exc),
                extra={"event": "prs.show_failed"},
            )
            continue
    return None


def link_review_to_source(
    ctx, repo, review_card_id, review_board, ref, number=None
) -> None:
    hit = find_source_card(ctx, ref)
    if not hit:
        return
    source_ref, source_board = hit

    try:
        if source_board == review_board:
            ctx.kanban.link(
                source_ref, review_card_id, board=source_board, repo=repo
            )
        else:
            ctx.kanban.comment(
                source_ref,
                "Review card %s for %s#%s lives on board %s"
                % (review_card_id, repo, number, review_board),
                board=source_board,
                repo=repo,
            )
    except KanbanError as exc:
        ctx.logger.debug(
            "could not link review card to %s: %s" % (source_ref, exc),
            extra={"event": "prs.link_failed"},
        )

    ctx.state.meta_set(
        "pr_source_card:%s!%s" % (repo, number), source_ref
    )


# -- adapter gaps ---------------------------------------------------------
def _kanban_verb(ctx, board, *parts, repo) -> None:
    """Run a ``hermes kanban`` verb the adapter does not wrap, gated."""
    argv = ["hermes", "kanban", "--board", str(board)] + list(parts)
    op = _VERB_OPS.get(parts[0], "kanban.edit")
    label = " ".join(str(part) for part in parts)

    def _do():
        proc = ctx.kanban.runner(
            argv, scrubbed_env(ctx.kanban.home, ctx.kanban.env)
        )
        rc = getattr(proc, "returncode", 0)
        if rc != 0:
            raise KanbanError(
                argv, rc, getattr(proc, "stderr", "") or ""
            )
        return proc

    ctx.act(
        op,
        repo=repo,
        summary="kanban %s" % label,
        payload={"board": board, "argv": argv},
        fn=_do,
    )


def _run_read(ctx, argv) -> str:
    proc = ctx.kanban.runner(
        argv, scrubbed_env(ctx.kanban.home, ctx.kanban.env)
    )
    rc = getattr(proc, "returncode", 0)
    if rc != 0:
        raise KanbanError(argv, rc, getattr(proc, "stderr", "") or "")
    return getattr(proc, "stdout", "") or ""


# -- small helpers --------------------------------------------------------
def _card_status(ctx, card_id, board) -> Optional[str]:
    """Read one card's status. ``None`` means "could not read it"."""
    if not card_id:
        return None
    try:
        shown = ctx.kanban.show(card_id, board=board)
        return ((shown or {}).get("task") or {}).get("status")
    except KanbanError:
        return None
    except Exception as exc:  # an unreadable board must not kill the event
        ctx.logger.debug(
            "could not read card %s: %s" % (card_id, exc),
            extra={"event": "prs.card_read_failed"},
        )
        return None


def _pr_title(pr) -> str:
    return (pr.get("title") or "PR #%s" % (pr.get("number") or "?")).strip()


def _title_for(number, pr, round_no) -> str:
    return "Review PR #%s — %s (round %s)" % (
        number,
        _pr_title(pr),
        round_no,
    )


def _fetch_pr(ctx, repo, number) -> dict:
    if ctx.gh is None:
        return {}
    full_name = "%s/%s" % (ctx.config.org, repo)
    try:
        resp = ctx.gh.get(
            "/repos/%s/pulls/%s" % (full_name, int(number))
        )
        data = resp.json() or {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        ctx.logger.debug(
            "could not read PR %s#%s: %s" % (repo, number, exc),
            extra={"event": "prs.pr_read_failed"},
        )
        return {}


def _pr_with_head(pr, entity) -> dict:
    data = dict(pr or {})
    head = dict(data.get("head") or {})
    if entity.last_head_sha:
        head["sha"] = entity.last_head_sha
    data["head"] = head
    data.setdefault("number", entity.number)
    if not data.get("title"):
        data["title"] = "PR #%s" % entity.number
    return data


def _round_key(repo, number) -> str:
    return "pr_round:%s!%s" % (repo, number)


def _current_round(ctx, repo, number) -> int:
    try:
        return int(ctx.state.meta_get(_round_key(repo, number), 1) or 1)
    except (TypeError, ValueError):
        return 1


def _set_round(ctx, repo, number, value) -> None:
    try:
        ctx.state.meta_set(_round_key(repo, number), int(value))
    except (TypeError, ValueError):
        pass


# -- registration ---------------------------------------------------------
def register_handlers() -> None:
    router.register("pull_request", handle_pull_request)
    reconcile.register_reconciler("pr", reconcile_prs)
