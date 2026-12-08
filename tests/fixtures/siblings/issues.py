"""GitHub issue lifecycle handlers, reconcile pass, and triager brief (C2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from . import reconcile, router
from .kanban import KanbanError
from .state import utcnow_iso

ISSUE_BODY_LIMIT = 8000
TRIAGE_CARD_META = "triage_card:%s#%s"
LABELS_META = "labels:%s#%s"
SYNCED_META = "issues:synced_at:%s"
TRIAGER_PROFILE = "triager"


def label_helper_path() -> str:
    """Path to the ``gh-sync`` entrypoint, resolved from this package.

    Works in the worktree and after the package is installed under
    ``$HERMES_HOME/plugins/gh-kanban-sync`` — never hardcode a checkout path.
    """
    return str(Path(__file__).resolve().parents[1] / "bin" / "gh-sync")


HANDLED_ACTIONS = frozenset(
    {
        "opened",
        "reopened",
        "edited",
        "labeled",
        "unlabeled",
        "closed",
        "transferred",
        "deleted",
    }
)


# -- registration -----------------------------------------------------
def register_handlers() -> None:
    router.register("issues", on_issue, priority=10)
    reconcile.register_reconciler("issue", sync_open_issues)


# -- payload helpers --------------------------------------------------
def _target(ctx, payload):
    """Return (repo, board) or raise SkipEvent for unmapped/foreign repos."""
    repo_full = ((payload.get("repository") or {}).get("full_name") or "")
    org, _, repo = repo_full.partition("/")
    if not repo or org != ctx.config.org:
        raise router.SkipEvent(
            "repo %r is outside org %r" % (repo_full, ctx.config.org)
        )
    board = ctx.config.board_for(repo)
    if not board:
        raise router.SkipEvent(
            "repo %r has no board (C5 owns unmapped repos)" % (repo,)
        )
    return repo, board


def _issue(payload) -> dict:
    issue = payload.get("issue")
    return issue if isinstance(issue, dict) else {}


def _has_card(ctx, repo, number) -> bool:
    entity = ctx.state.get_entity(repo, "issue", int(number))
    return bool(entity and entity.card_id)


def _card_state(ctx, board, card_id) -> dict:
    try:
        data = ctx.kanban.show(card_id, board=board)
    except KanbanError:
        return {}
    task = data.get("task") if isinstance(data, dict) else None
    if not isinstance(task, dict):
        task = data if isinstance(data, dict) and "id" in data else {}
    return task


# -- handlers ---------------------------------------------------------
def on_issue(ctx, payload) -> None:
    action = payload.get("action") or ""
    repo, board = _target(ctx, payload)
    issue = _issue(payload)
    if "pull_request" in issue:
        raise router.SkipEvent("pull request shows up in the issues API")
    if action not in HANDLED_ACTIONS:
        raise router.SkipEvent("unsupported issue action %r" % (action,))

    if action == "opened":
        _open_issue(ctx, repo, board, issue)
    elif action == "reopened":
        _reopen_issue(ctx, repo, board, issue)
    elif action == "edited":
        _edit_issue(ctx, payload, repo, board, issue)
    elif action in ("labeled", "unlabeled"):
        _label_issue(ctx, payload, repo, board, issue)
    elif action == "closed":
        _close_issue(ctx, repo, board, issue)
    elif action in ("transferred", "deleted"):
        _archive_issue(ctx, action, repo, board, issue)


# -- card bodies ------------------------------------------------------
def issue_title(repo, number, title) -> str:
    clean = (title or "").strip() or "(untitled)"
    return "[%s#%s] %s" % (repo, number, clean)


def card_body(repo, number, issue) -> str:
    issue = issue or {}
    labels = [
        label.get("name")
        for label in (issue.get("labels") or [])
        if isinstance(label, dict) and label.get("name")
    ]
    body = issue.get("body") or ""
    if not body:
        body = "(no description)"
    elif len(body) > ISSUE_BODY_LIMIT:
        body = body[:ISSUE_BODY_LIMIT] + "\n\n…(truncated)"

    author = ((issue.get("user") or {}).get("login")) or "unknown"
    return (
        "GitHub issue: %s\n"
        "Repo: %s#%s\n"
        "Author: %s\n"
        "Labels: %s\n"
        "State: %s (updated %s)\n"
        "\n"
        "--- issue body ---\n"
        "%s"
        % (
            issue.get("html_url") or "",
            repo,
            number,
            author,
            ", ".join(labels) if labels else "none",
            issue.get("state") or "unknown",
            issue.get("updated_at") or "unknown",
            body,
        )
    )


def triager_brief(repo, board, number, card_id, issue, checkout) -> str:
    issue = issue or {}
    checkout_text = checkout or "none configured for this repo — read the issue only"
    title = (issue.get("title") or "").strip() or "(untitled)"
    card_id = card_id or "<issue card id>"
    return (
        "TRIAGE task — %s#%s: %s\n"
        "\n"
        "Issue card: %s on board `%s` (do NOT edit or re-assign it)\n"
        "GitHub issue: %s\n"
        "Local checkout (READ-ONLY): %s\n"
        "\n"
        "## Your job\n"
        "1. Read the issue (title, body, labels, comments) and the local checkout read-only.\n"
        "   No edits, no branches, no commits, no pushes. If there is no checkout, say so in the note\n"
        "   and name the likely area from the issue text instead of file paths.\n"
        "2. Post ONE comment on the issue card (%s) — use kanban_comment with\n"
        '   task_id="%s" — containing exactly these four sections:\n'
        "   - Repro steps: numbered and concrete (what to click/run, expected vs actual). Derive them from\n"
        '     the issue; if the report has none, write "not reproducible from the report — needs <what>".\n'
        "   - Likely files: real paths from the checkout, each with one clause of why. Never invent paths.\n"
        "   - Severity: one of low / medium / high / critical, plus one line of why.\n"
        '   - Possible duplicates: other issue ids/titles you saw that look the same, or "none found".\n'
        "3. Apply labels on GitHub with the helper — EXISTING labels only, allowed prefixes\n"
        "   type:, area:, priority: (never status:*, never create a label, never close):\n"
        "   %s label %s %s <label> [<label> ...]\n"
        "   If the helper refuses a label, drop it — never force it. Skip this step entirely if the note\n"
        "   found nothing worth labelling.\n"
        "4. Move the issue card from Triage to Ready, unassigned, WITHOUT the LLM specifier — the card is\n"
        "   already fully written, so update nothing but the status. Run exactly this (replace <card_id>\n"
        "   and <board>):\n"
        "\n"
        "   env HERMES_KANBAN_BOARD=%s PYTHONPATH=$HOME/.hermes/hermes-agent \\\n"
        "     $HOME/.hermes/hermes-agent/venv/bin/python - <<'PY'\n"
        "   from hermes_cli import kanban_db as kb\n"
        "   from hermes_cli import kanban_db_connect as kbc\n"
        '   with kbc.connect_closing(board="%s") as conn:\n'
        '       print("promoted:", kb.specify_triage_task(conn, "%s", author="triager"))\n'
        "   PY\n"
        "\n"
        "   `specify_triage_task` with title/body omitted only flips triage -> todo -> ready (verified);\n"
        "   it must print `promoted: True`. Do NOT assign the card and do not move it past Ready.\n"
        "5. Complete THIS card with a 1-2 sentence summary and metadata:\n"
        '   {"issue_card": "%s", "labels_applied": [...], "severity": "<guess>", "duplicates": [...]}\n'
        "\n"
        "## Rules\n"
        "- The issue card is not yours to change: no body edits, no assignee, no status other than the\n"
        "  triage -> ready flip above.\n"
        "- Do not touch other cards. Do not run git write commands. Do not post to GitHub except labels.\n"
        "- If the GitHub label step fails (auth/quota/refusal), still do steps 2 and 4 and say so in your\n"
        "  own card summary.\n"
        % (
            repo,
            number,
            title,
            card_id,
            board,
            issue.get("html_url") or "",
            checkout_text,
            card_id,
            card_id,
            label_helper_path(),
            repo,
            number,
            board,
            board,
            card_id,
            card_id,
        )
    )


# -- creation path ----------------------------------------------------
def _ensure_issue_card(ctx, repo, board, issue):
    number = int(issue["number"])
    entity = ctx.state.get_entity(repo, "issue", number)
    if entity and entity.card_id:
        return entity.card_id

    result = ctx.kanban.create_card(
        repo,
        number,
        kind="issue",
        title=issue_title(repo, number, issue.get("title")),
        body=card_body(repo, number, issue),
        board=board,
        triage=True,
    )
    if result.get("dry_run"):
        return None
    card_id = result.get("id") or result.get("card_id")
    if not card_id:
        return None
    ctx.state.set_card(repo, "issue", number, card_id, board, status="open")
    ctx.state.upsert_entity(
        repo, "issue", number, last_updated_at=issue.get("updated_at")
    )
    return card_id


def _ensure_triager_card(ctx, repo, board, number, issue_card_id, issue):
    key = TRIAGE_CARD_META % (repo, number)
    existing = ctx.state.meta_get(key)
    if existing:
        return existing

    checkout_path = ctx.config.checkout_for(repo)
    checkout = str(checkout_path) if checkout_path else None
    result = ctx.kanban.create_card(
        repo,
        number,
        kind="triage",
        title="triage %s#%s" % (repo, number),
        body=triager_brief(
            repo,
            board,
            number,
            issue_card_id or "<issue card id>",
            issue,
            checkout,
        ),
        board=board,
        triage=False,
        assignee=TRIAGER_PROFILE,
        idempotency_key="gh:%s#%s:triage" % (repo, number),
    )
    if result.get("dry_run"):
        if issue_card_id:
            ctx.kanban.comment(
                issue_card_id,
                "Triager card: <triager card (dry-run)> (assigned to profile "
                "`triager`). The brief is on that card; the issue card stays in "
                "Triage until it is triaged.",
                board=board,
                repo=repo,
            )
        return None

    triager_id = result.get("id") or result.get("card_id")
    if not triager_id:
        return None
    if issue_card_id:
        ctx.kanban.comment(
            issue_card_id,
            "Triager card: %s (assigned to profile `triager`). The brief is on "
            "that card; the issue card stays in Triage until it is triaged."
            % (triager_id,),
            board=board,
            repo=repo,
        )
    ctx.state.meta_set(key, triager_id)
    return triager_id


def _remember_labels(ctx, repo, issue) -> None:
    if ctx.dry_run:
        return
    names = [
        label.get("name")
        for label in (issue.get("labels") or [])
        if isinstance(label, dict) and label.get("name")
    ]
    ctx.state.meta_set(
        LABELS_META % (repo, int(issue["number"])), json.dumps(names)
    )


def _notify_new_issue(ctx, repo, issue) -> None:
    number = int(issue["number"])
    ctx.notify(
        "dev",
        "New issue %s#%s: %s\n%s"
        % (
            repo,
            number,
            issue.get("title") or "",
            issue.get("html_url") or "",
        ),
        repo=repo,
    )


def _open_issue(ctx, repo, board, issue):
    card_id = _ensure_issue_card(ctx, repo, board, issue)
    if card_id or ctx.dry_run:
        # Dry-run previews the triager card too: the whole 24h preview is what
        # the maintainer signs off on, so both creates must show up in dry-run.jsonl.
        _ensure_triager_card(
            ctx, repo, board, int(issue["number"]), card_id, issue
        )
    _remember_labels(ctx, repo, issue)
    _notify_new_issue(ctx, repo, issue)
    return card_id


# -- reopened ---------------------------------------------------------
def _reopen_issue(ctx, repo, board, issue) -> None:
    number = int(issue["number"])
    entity = ctx.state.get_entity(repo, "issue", number)
    card_id = entity.card_id if entity else None
    state = _card_state(ctx, board, card_id) if card_id else {}
    status = (state or {}).get("status") or ""

    if not card_id or status in ("done", "archived"):
        if card_id and status == "done":
            ctx.kanban.archive(card_id, board=board, repo=repo)
        if card_id and not ctx.dry_run:
            if status in ("done", "archived"):
                ctx.state.upsert_entity(
                    repo, "issue", number, card_id=None, status="open"
                )
            ctx.state.meta_set(TRIAGE_CARD_META % (repo, number), "")
        return _open_issue(ctx, repo, board, issue)

    if status in ("blocked", "scheduled"):
        ctx.kanban.unblock(card_id, board=board, repo=repo)
        ctx.kanban.comment(
            card_id,
            "Reopened on GitHub → unblocked back to Ready (unassigned).",
            board=board,
            repo=repo,
        )
    else:
        ctx.kanban.comment(
            card_id, "Reopened on GitHub.", board=board, repo=repo
        )

    if not ctx.dry_run:
        ctx.state.upsert_entity(
            repo,
            "issue",
            number,
            status="open",
            last_updated_at=issue.get("updated_at"),
        )
    ctx.notify(
        "dev",
        "Issue reopened %s#%s: %s"
        % (repo, number, issue.get("html_url") or ""),
        repo=repo,
    )


# -- edited -----------------------------------------------------------
def _edit_summary(payload, issue) -> str:
    url = issue.get("html_url") or "(unknown url)"
    changes = (payload or {}).get("changes") if payload else None
    changes = changes or {}
    if not changes:
        return (
            "GitHub issue edited on GitHub (card is assigned/running — body left "
            "untouched). See %s" % (url,)
        )

    lines = [
        "GitHub issue edited (card is assigned/running — body left untouched)."
    ]
    if "title" in changes:
        old = (changes.get("title") or {}).get("from")
        old = "(unknown)" if old is None else str(old)
        lines.append(
            "- title: '%s' → '%s'" % (old, issue.get("title") or "")
        )
    if "body" in changes:
        old = (changes.get("body") or {}).get("from")
        left = str(len(old)) if isinstance(old, str) else "(unknown)"
        right = str(len(issue.get("body") or ""))
        lines.append("- body: %s → %s chars" % (left, right))
    lines.append("See %s" % (url,))
    return "\n".join(lines)


def _edit_issue(ctx, payload, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        return _open_issue(ctx, repo, board, issue)

    state = _card_state(ctx, board, card_id)
    assigned = bool((state or {}).get("assignee"))
    running = (state or {}).get("status") == "running"
    if not assigned and not running:
        ctx.kanban.edit_card(
            card_id,
            board=board,
            title=issue_title(repo, number, issue.get("title")),
            body=card_body(repo, number, issue),
            repo=repo,
        )
    else:
        ctx.kanban.comment(
            card_id, _edit_summary(payload, issue), board=board, repo=repo
        )

    _remember_labels(ctx, repo, issue)
    if not ctx.dry_run:
        ctx.state.upsert_entity(
            repo, "issue", number, last_updated_at=issue.get("updated_at")
        )


# -- labeled / unlabeled ---------------------------------------------
def _label_issue(ctx, payload, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        raise router.SkipEvent(
            "issue %s#%s has no card; reconcile imports it later"
            % (repo, number)
        )

    action = payload.get("action") or ""
    verb = "added" if action == "labeled" else "removed"
    label = ((payload.get("label") or {}).get("name")) or ""
    sender = ((payload.get("sender") or {}).get("login")) or ""
    ctx.kanban.comment(
        card_id,
        "Label %s on GitHub: `%s` (by %s)" % (verb, label, sender),
        board=board,
        repo=repo,
    )
    _remember_labels(ctx, repo, issue)


# -- closed -----------------------------------------------------------
def _close_issue(ctx, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        raise router.SkipEvent(
            "issue %s#%s has no card; reconcile imports it later"
            % (repo, number)
        )
    status = (_card_state(ctx, board, card_id) or {}).get("status") or ""
    if status in ("done", "archived"):
        return

    reason = issue.get("state_reason") or "completed"
    ctx.kanban.complete(
        card_id,
        board=board,
        summary="GitHub issue closed (state_reason=%s): %s"
        % (reason, issue.get("html_url") or ""),
        repo=repo,
    )
    if not ctx.dry_run:
        ctx.state.upsert_entity(
            repo,
            "issue",
            number,
            status="closed",
            last_updated_at=issue.get("updated_at"),
        )


# -- transferred / deleted -------------------------------------------
def _archive_issue(ctx, action, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        raise router.SkipEvent(
            "issue %s#%s has no card; reconcile imports it later"
            % (repo, number)
        )
    status = (_card_state(ctx, board, card_id) or {}).get("status") or ""
    ctx.kanban.comment(
        card_id,
        "Issue %s on GitHub — card archived. %s"
        % (action, issue.get("html_url") or ""),
        board=board,
        repo=repo,
    )
    if status != "archived":
        ctx.kanban.archive(card_id, board=board, repo=repo)
    if not ctx.dry_run:
        ctx.state.upsert_entity(repo, "issue", number, status="archived")


# -- reconcile --------------------------------------------------------
def _label_names(issue) -> list:
    return [
        label.get("name")
        for label in (issue.get("labels") or [])
        if isinstance(label, dict) and label.get("name")
    ]


def _diff_labels(ctx, repo, board, issue, entity) -> None:
    number = int(issue["number"])
    names = _label_names(issue)
    key = LABELS_META % (repo, number)
    raw = ctx.state.meta_get(key)
    previous = []
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                previous = loaded
        except (TypeError, ValueError):
            previous = []
    if previous == names:
        return

    card_id = entity.card_id if entity else ctx.card_for(repo, "issue", number)
    if card_id:
        added = [name for name in names if name not in previous]
        removed = [name for name in previous if name not in names]
        parts = []
        if added:
            parts.append("+%s" % ", ".join(added))
        if removed:
            parts.append("-%s" % ", ".join(removed))
        if parts:
            ctx.kanban.comment(
                card_id,
                "Labels changed on GitHub: %s" % "; ".join(parts),
                board=board,
                repo=repo,
            )
    if not ctx.dry_run:
        ctx.state.meta_set(key, json.dumps(names))


def _reconcile_edit(ctx, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        return _open_issue(ctx, repo, board, issue)

    state = _card_state(ctx, board, card_id)
    assigned = bool((state or {}).get("assignee"))
    running = (state or {}).get("status") == "running"
    if not assigned and not running:
        ctx.kanban.edit_card(
            card_id,
            board=board,
            title=issue_title(repo, number, issue.get("title")),
            body=card_body(repo, number, issue),
            repo=repo,
        )
    else:
        ctx.kanban.comment(
            card_id, _edit_summary(None, issue), board=board, repo=repo
        )
    if not ctx.dry_run:
        ctx.state.upsert_entity(
            repo, "issue", number, last_updated_at=issue.get("updated_at")
        )


def sync_open_issues(ctx, repo_full_name) -> None:
    if ctx.gh is None:
        return

    org, _, repo = (repo_full_name or "").partition("/")
    if org != ctx.config.org:
        return
    board = ctx.config.board_for(repo)
    if not board:
        return

    since = ctx.state.meta_get(SYNCED_META % repo)
    params = {"per_page": 100, "sort": "updated", "direction": "asc"}
    if since:
        params["since"] = since
        params["state"] = "all"
    else:
        params["state"] = "open"

    items = ctx.gh.get_all(
        "/repos/%s/%s/issues" % (ctx.config.org, repo), params
    )
    watermark: Optional[str] = None

    for item in items:
        if not isinstance(item, dict):
            continue
        if "pull_request" in item:
            continue
        number = int(item.get("number") or 0)
        updated = item.get("updated_at")
        if updated and (watermark is None or updated > watermark):
            watermark = updated

        entity = ctx.state.get_entity(repo, "issue", number)
        state = item.get("state")
        if state == "open" and (entity is None or not entity.card_id):
            _open_issue(ctx, repo, board, item)
            continue
        if state == "open" and entity is not None and entity.status == "closed":
            _reopen_issue(ctx, repo, board, item)
            continue
        if state == "open":
            if (
                entity is not None
                and updated
                and entity.last_updated_at
                and updated > entity.last_updated_at
            ):
                _reconcile_edit(ctx, repo, board, item)
            _diff_labels(ctx, repo, board, item, entity)
            continue
        if entity is not None and entity.card_id and entity.status != "closed":
            _close_issue(ctx, repo, board, item)

    if not ctx.dry_run:
        ctx.state.meta_set(
            SYNCED_META % repo, watermark or utcnow_iso()
        )
