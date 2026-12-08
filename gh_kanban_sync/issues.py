"""GitHub issue lifecycle handlers, reconcile pass, and triager brief (C2)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
from typing import Optional

from . import notify_lines, reconcile, router, triage_comment
from .config import default_config_path, hermes_home
from .kanban import KanbanError
from .labels import UNIVERSAL_LABELS
from .state import utcnow_iso

ISSUE_BODY_LIMIT = 8000
TRIAGE_CARD_META = "triage_card:%s#%s"
TRIAGE_GEN_META = "triage_gen:%s#%s"
# Legacy, read-only compatibility keys: state written by the deployed build
# still suppresses a first notification, but nothing writes them any more.
TRIAGE_BLOCKED_PINGED_META = "triage_blocked_pinged:%s#%s"
TRIAGE_ARCHIVED_PINGED_META = "triage_archived_pinged:%s#%s"
# Sole writer and authoritative dedupe key going forward.
TRIAGE_NOTIFIED_META = "triage_notified:%s#%s"
LABELS_META = "labels:%s#%s"
SYNCED_META = "issues:synced_at:%s"
TRIAGER_PROFILE = "triager"
TERMINAL_CARD_STATUSES = ("done", "archived")
PARK_STEPS = 4
TriagerOutcome = namedtuple("TriagerOutcome", "card_id already_ran")
KNOWN_CARD_STATUSES = frozenset(
    {
        "triage",
        "ready",
        "todo",
        "blocked",
        "scheduled",
        "running",
        "done",
        "review",
        "archived",
    }
)


def label_helper_path() -> str:
    """Path to the ``gh-sync`` entrypoint, resolved from this package.

    Works in the worktree and after the package is installed under
    ``$HERMES_HOME/plugins/gh-kanban-sync`` — never hardcode a checkout path.
    """
    return str(Path(__file__).resolve().parents[1] / "bin" / "gh-sync")


# Only successful probes are memoised: a missing dependency or a timeout can be
# fixed while the process lives, so a failure must be retried, not cached.
_IMPORTABLE_HELPER_INTERPRETERS: set[str] = set()


def interpreter_can_import_helper_deps(interpreter: str) -> bool:
    """True when *interpreter* imports all helper deps without PYTHONPATH.

    The helper needs PyYAML, PyJWT and cryptography (``auth`` imports the
    latter two). The gateway runs on a bare interpreter that only sees those
    packages through an exported PYTHONPATH; the triager worker's terminal does
    not inherit it. Probe the way that terminal would run the helper.
    """
    if interpreter in _IMPORTABLE_HELPER_INTERPRETERS:
        return True
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    try:
        result = subprocess.run(
            [interpreter, "-c", "import yaml, jwt, cryptography"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    _IMPORTABLE_HELPER_INTERPRETERS.add(interpreter)
    return True


def label_helper_interpreter(configured=None) -> str:
    """Pick the interpreter for the triager's label helper.

    An explicit operator choice wins outright. Otherwise prefer the running
    interpreter when it can import the helper dependencies, then the Hermes
    agent venv (an explicit ``$HERMES_HOME`` first, then ``~/.hermes``), and
    finally fall back to the running interpreter (``bin/gh-sync`` then explains
    the missing dependency).
    """
    if configured:
        return str(Path(configured).expanduser())
    current = sys.executable or "python3"
    if interpreter_can_import_helper_deps(current):
        return current

    candidates = (
        hermes_home() / "hermes-agent" / "venv" / "bin" / "python",
        Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python",
    )
    seen = set()
    for candidate in candidates:
        try:
            identity = candidate.resolve()
        except OSError:
            continue
        if identity in seen:
            continue
        seen.add(identity)
        if not candidate.is_file():
            continue
        if interpreter_can_import_helper_deps(str(candidate)):
            return str(candidate)
    return current


def label_helper_command(configured=None) -> str:
    """Shell command prefix for the helper: the chosen interpreter then the path."""
    interpreter = label_helper_interpreter(configured)
    return "%s %s" % (shlex.quote(interpreter), shlex.quote(label_helper_path()))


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


def _full_repo(ctx, repo: str) -> str:
    """``owner/name`` for a notification line, from a state-key repo name.

    The state/entity keys stay short (``sur9e``) so existing rows keep working;
    a #dev line always names the full repository, because ``#12`` alone is not
    identifiable when several repos are mapped.
    """
    name = str(repo or "").strip()
    if "/" in name:
        return name
    return "%s/%s" % (ctx.config.org, name)


def _has_card(ctx, repo, number) -> bool:
    entity = ctx.state.get_entity(repo, "issue", int(number))
    return bool(entity and entity.card_id)


def _card_state(ctx, board, card_id) -> Optional[dict]:
    """Return a usable card state, or ``None`` when the read is unknown.

    Unknown is deliberately distinct from ``{}``: callers must never treat a
    failed/malformed ``show`` as "unassigned and not running".
    """
    if not card_id:
        return None
    try:
        data = ctx.kanban.show(card_id, board=board)
    except KanbanError:
        return None
    if not isinstance(data, dict):
        return None
    task = data.get("task")
    if not isinstance(task, dict):
        task = data if "id" in data else None
    if not isinstance(task, dict):
        return None
    if not task.get("id") or not task.get("status"):
        return None
    return task


def _card_comments(ctx, board, card_id) -> list:
    """The card's Kanban comments, or ``[]`` when the read is unknown."""
    if not card_id:
        return []
    try:
        data = ctx.kanban.show(card_id, board=board)
    except KanbanError:
        return []
    if not isinstance(data, dict):
        return []
    comments = data.get("comments")
    return comments if isinstance(comments, list) else []


def _triage_note(comments) -> Optional[str]:
    """The newest card comment carrying all four triage section headers."""
    sections = (
        "Repro steps",
        "Likely files",
        "Severity",
        "Possible duplicates",
    )
    chosen = None
    for item in comments or []:
        if not isinstance(item, dict):
            continue
        body = item.get("body")
        if not isinstance(body, str):
            continue
        if not all(section in body for section in sections):
            continue
        if chosen is None:
            chosen = item
            continue
        if str(item.get("created_at") or "") >= str(
            chosen.get("created_at") or ""
        ):
            chosen = item
    return chosen.get("body") if chosen is not None else None


def _post_triage_comment_backstop(
    ctx, repo, board, number, issue_card_id
) -> None:
    """Best-effort: publish the triager note once, before the card is parked."""
    try:
        key = triage_comment.comment_key(repo, number)
        if ctx.state.meta_get(key):
            return
        note = _triage_note(_card_comments(ctx, board, issue_card_id))
        if not note:
            ctx.logger.debug(
                "no four-section triage note on issue card %s for %s#%s",
                issue_card_id,
                repo,
                number,
                extra={"event": "triage.comment_missing"},
            )
            return
        triage_comment.post_triage_comment(ctx, repo, number, note)
    except Exception as exc:
        ctx.logger.warning(
            "could not post the triage comment for %s#%s: %s",
            repo,
            number,
            exc,
            extra={"event": "triage.comment_failed"},
        )


def _triage_generation(ctx, repo, number) -> int:
    raw = ctx.state.meta_get(TRIAGE_GEN_META % (repo, number), 0)
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _set_triage_generation(ctx, repo, number, generation: int) -> None:
    if not ctx.dry_run:
        ctx.state.meta_set(
            TRIAGE_GEN_META % (repo, number), int(generation)
        )


def _triager_idempotency_key(repo, number, generation: int) -> str:
    if generation > 0:
        return "gh:%s#%s:triage:%s" % (repo, number, generation)
    return "gh:%s#%s:triage" % (repo, number)


def _triager_is_usable(task: Optional[dict], issue_card_id) -> bool:
    if not isinstance(task, dict):
        return False
    if task.get("status") in TERMINAL_CARD_STATUSES:
        return False
    if not issue_card_id:
        return True
    return ("Issue card: %s" % issue_card_id) in (task.get("body") or "")


def _park_needs_pre_unassign(status, state) -> bool:
    """True when the card must be unassigned BEFORE its status transition.

    Core ``assign_task`` refuses only running+claimed cards, so clearing the
    assignee first is legal in blocked/scheduled/todo/triage. Unassigning
    afterwards leaves the card ``ready`` AND assigned for one ``show`` plus one
    ``assign`` CLI start-up — long enough for a dispatcher tick to claim it and
    spawn the old assignee before the fail-closed assert below runs.

    ``review`` is excluded: ``reopen_review_task`` restores the implementer, so
    the unassign has to happen right after it (that window cannot be avoided).
    A blocked/scheduled card whose read says ``resume_status`` is ``review`` is
    skipped too, because ``unblock`` lands it in review, not ready. The real
    core's ``show --json`` does not expose ``resume_status``, so there the
    assignee is always cleared first — harmless, since the card is not ready.
    """
    if status not in ("blocked", "scheduled", "todo", "triage"):
        return False
    if not (state or {}).get("assignee"):
        return False
    return not (
        status in ("blocked", "scheduled")
        and (state or {}).get("resume_status") == "review"
    )


def _park_ready_unassigned(ctx, card_id, *, board, repo):
    """Drive *card_id* to ready/unassigned from whatever state it is ACTUALLY in.

    Re-reads after every transition and loops on the new state, at most
    PARK_STEPS (=4) transitions:
        blocked / scheduled + assignee -> assign none, then unblock
        todo + assignee                -> assign none, then promote
        triage + assignee              -> assign none, then specify_triage_card
        blocked / scheduled            -> unblock
        review                         -> reopen_review, then assign none
        ready + assignee               -> assign none
        ready + no assignee            -> done
    The unassign always precedes the transition that can land the card in
    ``ready``, so an assigned card is never briefly dispatchable.
    Any other state (running, done, archived, unknown read) raises KanbanError.
    Dry-run previews the same gated ops in the same order (no re-read, no
    assertion) and returns None.
    Returns the final card state dict (or None in dry-run).
    """
    message = "card %s did not park ready/unassigned: %%r" % (card_id,)

    if ctx.dry_run:
        state = _card_state(ctx, board, card_id)
        status = (state or {}).get("status") or ""
        if status in ("blocked", "scheduled", "todo", "triage"):
            if _park_needs_pre_unassign(status, state):
                ctx.kanban.assign(card_id, "none", board=board, repo=repo)
            if status in ("blocked", "scheduled"):
                ctx.kanban.unblock(card_id, board=board, repo=repo)
                if (state or {}).get("resume_status") == "review":
                    ctx.kanban.reopen_review(card_id, board=board, repo=repo)
                    ctx.kanban.assign(card_id, "none", board=board, repo=repo)
            elif status == "todo":
                ctx.kanban.promote(card_id, board=board, repo=repo)
            else:
                ctx.kanban.specify_triage_card(card_id, board=board, repo=repo)
        elif status == "review":
            ctx.kanban.reopen_review(card_id, board=board, repo=repo)
            ctx.kanban.assign(card_id, "none", board=board, repo=repo)
        elif status == "ready":
            if (state or {}).get("assignee"):
                ctx.kanban.assign(card_id, "none", board=board, repo=repo)
        else:
            raise KanbanError([], 0, message=message % (state,))
        return None

    for _ in range(PARK_STEPS):
        state = _card_state(ctx, board, card_id)
        if state is None:
            raise KanbanError([], 0, message=message % (state,))
        status = state.get("status")
        if _park_needs_pre_unassign(status, state):
            ctx.kanban.assign(card_id, "none", board=board, repo=repo)
            continue
        if status in ("blocked", "scheduled"):
            ctx.kanban.unblock(card_id, board=board, repo=repo)
        elif status == "review":
            ctx.kanban.reopen_review(card_id, board=board, repo=repo)
        elif status == "todo":
            ctx.kanban.promote(card_id, board=board, repo=repo)
        elif status == "triage":
            ctx.kanban.specify_triage_card(card_id, board=board, repo=repo)
        elif status == "ready":
            if state.get("assignee") is None:
                return state
            ctx.kanban.assign(card_id, "none", board=board, repo=repo)
        else:
            raise KanbanError([], 0, message=message % (state,))

    final = _card_state(ctx, board, card_id)
    if (
        final is None
        or final.get("status") != "ready"
        or final.get("assignee") is not None
    ):
        raise KanbanError([], 0, message=message % (final,))
    return final


def _triager_notified(ctx, repo, number, triager_id) -> bool:
    """True when this triager id already produced a #dev line for the issue.

    The unified key is the authoritative record written by this build; the
    legacy keys are read-only compatibility so state written by the deployed
    build stays silent on upgrade instead of re-pinging.
    """
    unified = ctx.state.meta_get(TRIAGE_NOTIFIED_META % (repo, number))
    blocked = ctx.state.meta_get(TRIAGE_BLOCKED_PINGED_META % (repo, number))
    archived = ctx.state.meta_get(TRIAGE_ARCHIVED_PINGED_META % (repo, number))
    return (
        unified == triager_id
        or blocked == triager_id
        or archived == triager_id
    )


def _mark_triager_notified(ctx, repo, number, triager_id) -> None:
    """Record the authoritative dedupe key; dry-run never consumes it.

    Only the unified key is written; the legacy status-specific keys stay
    read-only compatibility so an upgrade cannot re-ping an already-notified
    card.
    """
    if ctx.dry_run:
        return
    ctx.state.meta_set(TRIAGE_NOTIFIED_META % (repo, number), triager_id)


def _triager_status(ctx, board, triager_id) -> Optional[str]:
    """Fresh read of the triager card's status, or ``None`` when unreadable."""
    task = _card_state(ctx, board, triager_id)
    if task is None:
        return None
    return task.get("status")


def _promote_issue_card(
    ctx,
    repo,
    board,
    number,
    issue_card_id,
    *,
    triager_id,
    triager_status,
) -> bool:
    """The ONLY function allowed to move an issue card out of Triage.

    Promotion is authorized solely by a fresh ``done`` read of the mapped
    triager. Every other status (including an unreadable card) fails closed and
    leaves the issue card untouched. Keeping the park and comment on the
    adapter path means the existing ``act()`` dry-run gate covers every call.
    """
    if triager_status != "done":
        ctx.logger.warning(
            "refusing to promote issue card %s for %s#%s: triager %s is %r",
            issue_card_id,
            repo,
            number,
            triager_id,
            triager_status,
            extra={"event": "triage.promote_refused"},
        )
        return False

    state = _card_state(ctx, board, issue_card_id)
    if state is None:
        # Fail closed: an unreadable issue card is retried next pass.
        return False
    if state.get("status") != "triage":
        # Idempotent no-op: already promoted on an earlier pass.
        return True

    _post_triage_comment_backstop(ctx, repo, board, number, issue_card_id)
    _park_ready_unassigned(ctx, issue_card_id, board=board, repo=repo)
    ctx.kanban.comment(
        issue_card_id,
        "Triager %s completed; no new triager was created. "
        "Card parked Ready (unassigned)." % (triager_id,),
        board=board,
        repo=repo,
    )
    return True


def _apply_triager_outcome(ctx, repo, board, number, issue_card_id) -> bool:
    """Act on the triager card stored for this issue; True when fully handled.

    The triager never mutates the issue card itself (a delegated child context
    cannot). Reconcile promotes it here, through the adapter so the ``act()``
    dry-run gate sees every call. False means the existing
    ``_ensure_triager_card`` behaviour continues.
    """
    triager_id = ctx.state.meta_get(TRIAGE_CARD_META % (repo, number))
    if not triager_id:
        return False
    status = _triager_status(ctx, board, triager_id)

    if status == "done":
        return _promote_issue_card(
            ctx,
            repo,
            board,
            number,
            issue_card_id,
            triager_id=triager_id,
            triager_status=status,
        )

    if status in ("blocked", "scheduled"):
        if not _triager_notified(ctx, repo, number, triager_id):
            ctx.notify(
                "dev",
                notify_lines.issue_ping(
                    _full_repo(ctx, repo),
                    number,
                    None,
                    "triage blocked",
                    detail="triager %s" % triager_id,
                    card_id=triager_id,
                ),
                repo=repo,
            )
            _mark_triager_notified(ctx, repo, number, triager_id)
        return True

    if status == "archived":
        if not _triager_notified(ctx, repo, number, triager_id):
            ctx.notify(
                "dev",
                notify_lines.issue_ping(
                    _full_repo(ctx, repo),
                    number,
                    None,
                    "triage archived",
                    detail="triager %s" % triager_id,
                    card_id=triager_id,
                ),
                repo=repo,
            )
            _mark_triager_notified(ctx, repo, number, triager_id)
        return True

    return False


def _pending_triage_mappings(ctx, repo):
    """Yield ``(number, triager_id)`` for persisted triager mappings."""
    prefix = TRIAGE_CARD_META % (repo, "")
    for key, value in ctx.state.meta_items(prefix):
        if not value:
            continue
        suffix = key[len(prefix):]
        if not suffix.isdigit():
            continue
        yield int(suffix), value


def _sweep_triager_outcomes(ctx, repo, board) -> None:
    """Reconcile persisted triager outcomes independently of the GitHub delta.

    Completing a triager card never changes the GitHub issue, so an issue older
    than the stored watermark would otherwise stay in Triage forever. Identity
    comes only from the stored mapping; title/body matching is never used.
    """
    for number, triager_id in _pending_triage_mappings(ctx, repo):
        card_id = ctx.card_for(repo, "issue", number)
        if not card_id:
            continue
        state = _card_state(ctx, board, card_id)
        if state is None:
            ctx.logger.warning(
                "issue card %s state unknown during triager sweep "
                "(triager %s) — retrying next pass",
                card_id,
                triager_id,
                extra={"event": "reconcile.triager_outcome_unknown"},
            )
            continue
        if state.get("status") != "triage":
            continue
        try:
            _apply_triager_outcome(ctx, repo, board, number, card_id)
        except Exception:
            ctx.logger.exception(
                "triager outcome apply failed for %s#%s (triager %s)",
                repo,
                number,
                triager_id,
                extra={"event": "reconcile.triager_outcome_failed"},
            )
            continue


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


def triager_brief(
    repo,
    board,
    number,
    card_id,
    issue,
    checkout,
    *,
    config_path=None,
    areas=(),
    label_python=None,
) -> str:
    issue = issue or {}
    checkout_text = checkout or "none configured for this repo — read the issue only"
    title = (issue.get("title") or "").strip() or "(untitled)"
    card_id = card_id or "<issue card id>"
    config_path = config_path or str(default_config_path())
    area_values = [str(value).strip() for value in (areas or []) if str(value).strip()]
    if area_values:
        area_line = (
            "area: allowed values for this repo: %s" % ", ".join(area_values)
        )
    else:
        area_line = (
            "area: none configured for this repo — area: labels are refused "
            "unless they already exist"
        )
    type_values = ", ".join(
        name for name in UNIVERSAL_LABELS if name.startswith("type:")
    )
    priority_values = ", ".join(
        name for name in UNIVERSAL_LABELS if name.startswith("priority:")
    )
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
        "3. Post the same note to the GitHub issue with the helper, so the reporter sees it:\n"
        "   write the four-section note (the same text as step 2) to `triage-note.md` in this workspace and run\n"
        "   %s --config %s post-triage %s %s --body-file <absolute path to triage-note.md>\n"
        "   Use repo-relative paths only in the note (e.g. src/pkg/file.py:12) — never an absolute local path\n"
        "   and never a Kanban card id. If the helper refuses because of a local path or a card id, fix the\n"
        "   note and retry once. If it still fails, quote its stdout line in your card summary and continue:\n"
        "   the labels step and completing this card must still happen.\n"
        "4. Apply labels on GitHub with the helper. It creates any missing type:/priority:\n"
        "   or allowed area: label itself; allowed prefixes are type:, area:, priority:.\n"
        "   The type: values are %s;\n"
        "   the priority: values are %s.\n"
        "   Never use status:*, never invent a label outside the allowed set, and never close anything:\n"
        "   %s --config %s label %s %s <label> [<label> ...]\n"
        "   %s\n"
        "   If the helper refuses a label, quote its stdout line verbatim in your summary; do not diagnose the interpreter or the toolchain.\n"
        "   Never force a refused label. Skip this step entirely if the note found nothing worth labelling.\n"
        "5. Complete THIS card with a 1-2 sentence summary and metadata:\n"
        '   {"issue_card": "%s", "labels_applied": [...], "severity": "<guess>", "duplicates": [...], "github_comment": "<posted|edited|failed: …>"}\n'
        "\n"
        "## Rules\n"
        "- The issue card's status is not yours to change: gh-sync promotes it to Ready (unassigned)\n"
        "  when this triager card completes. Do not move, edit or assign the issue card.\n"
        "- Do not touch other cards. Do not run git write commands. Do not post to GitHub except labels and the one triage comment via post-triage.\n"
        "- If the GitHub label step fails (auth/quota/refusal), still do steps 2, 3 and 5 and say so in your\n"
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
            label_helper_command(label_python),
            config_path,
            repo,
            number,
            type_values,
            priority_values,
            label_helper_command(label_python),
            config_path,
            repo,
            number,
            area_line,
            card_id,
        )
    )


# -- creation path ----------------------------------------------------
def _ensure_issue_card(ctx, repo, board, issue, *, replacement=False):
    number = int(issue["number"])
    entity = ctx.state.get_entity(repo, "issue", number)
    if entity and entity.card_id and not replacement:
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


def _ensure_triager_card(
    ctx,
    repo,
    board,
    number,
    issue_card_id,
    issue,
    *,
    generation=None,
    force_new=False,
    deferred=None,
):
    key = TRIAGE_CARD_META % (repo, number)
    existing = ctx.state.meta_get(key)
    current = (
        _triage_generation(ctx, repo, number)
        if generation is None
        else int(generation)
    )

    if existing and not force_new:
        task = _card_state(ctx, board, existing)
        if task is None:
            # A transient read failure is not evidence the card is dead:
            # never spawn a duplicate generation. Leave the meta untouched and
            # let the caller retry on the next pass.
            if deferred is not None:
                deferred.append(existing)
            return TriagerOutcome(existing, False)
        if _triager_is_usable(task, issue_card_id):
            return TriagerOutcome(existing, False)
        if (
            task.get("status") in TERMINAL_CARD_STATUSES
            and issue_card_id
            and ("Issue card: %s" % issue_card_id) in (task.get("body") or "")
        ):
            # This exact issue was already triaged and the core escalated it
            # back to Triage. Never mint a new generation or create anything.
            return TriagerOutcome(existing, True)
        # The stored triager is dead or points at another issue card. Start a
        # new generation so the create key cannot resolve back to it.
        current += 1
        if not ctx.dry_run:
            _set_triage_generation(ctx, repo, number, current)
            ctx.state.meta_set(key, "")
    elif not ctx.dry_run and generation is not None:
        _set_triage_generation(ctx, repo, number, current)

    checkout_path = ctx.config.checkout_for(repo)
    checkout = str(checkout_path) if checkout_path else None
    if ctx.config.source_path:
        config_path = str(
            Path(ctx.config.source_path).expanduser().resolve()
        )
    else:
        config_path = str(default_config_path())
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
            config_path=config_path,
            areas=ctx.config.areas_for(repo),
            label_python=ctx.config.label_helper_python,
        ),
        board=board,
        triage=False,
        assignee=TRIAGER_PROFILE,
        idempotency_key=_triager_idempotency_key(repo, number, current),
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
        return TriagerOutcome(None, False)

    triager_id = result.get("id") or result.get("card_id")
    if not triager_id:
        if deferred is not None:
            deferred.append(None)
        return TriagerOutcome(None, False)
    if issue_card_id:
        ctx.kanban.comment(
            issue_card_id,
            "Triager card: %s (assigned to profile `triager`). The brief is on "
            "that card; the issue card stays in Triage until it is triaged."
            % (triager_id,),
            board=board,
            repo=repo,
        )
    if not ctx.dry_run:
        ctx.state.meta_set(key, triager_id)
    return TriagerOutcome(triager_id, False)


class RetriageError(Exception):
    """``retriage`` refused: unmapped repo, bad number, closed issue, no card."""


def retriage(ctx, repo, number) -> dict:
    """Re-run triage for an open issue, bumping the triager generation.

    The issue card is left exactly as it is: no status change, no reassignment
    and no archive. Only the triager card is replaced (and the issue card gets
    the usual one-line comment saying so).
    """
    entry = ctx.config.repos.get(repo)
    if entry is None:
        raise RetriageError(
            "repo %r is not mapped in config.yaml" % (repo,)
        )
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise RetriageError(
            "issue number must be a positive integer, got %r" % (number,)
        )
    if number <= 0:
        raise RetriageError(
            "issue number must be a positive integer, got %r" % (number,)
        )
    if ctx.gh is None:
        raise RetriageError("no GitHub client configured")

    resp = ctx.gh.get(
        "/repos/%s/%s/issues/%s" % (ctx.config.org, repo, number)
    )
    issue = resp.json() or {}
    if not isinstance(issue, dict) or issue.get("state") != "open":
        state = issue.get("state") if isinstance(issue, dict) else None
        raise RetriageError(
            "%s#%s is not open on GitHub (state=%r)" % (repo, number, state)
        )

    entity = ctx.state.get_entity(repo, "issue", number)
    issue_card_id = entity.card_id if entity else None
    if not issue_card_id:
        raise RetriageError(
            "no issue card in state for %s#%s; nothing to re-triage"
            % (repo, number)
        )

    generation = _triage_generation(ctx, repo, number) + 1
    if not ctx.dry_run:
        _set_triage_generation(ctx, repo, number, generation)
        ctx.state.meta_set(TRIAGE_CARD_META % (repo, number), "")

    outcome = _ensure_triager_card(
        ctx,
        repo,
        entry.board,
        number,
        issue_card_id,
        issue,
        generation=generation,
        force_new=True,
    )

    return {
        "repo": repo,
        "number": number,
        "generation": generation,
        "dry_run": bool(ctx.dry_run),
        "triager_card": outcome.card_id,
        "would_create": bool(ctx.dry_run),
    }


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
        notify_lines.issue_ping(
            _full_repo(ctx, repo),
            number,
            issue.get("title"),
            "new",
            url=issue.get("html_url"),
        ),
        repo=repo,
    )


def _open_issue(
    ctx, repo, board, issue, *, replacement=False, generation=None
):
    card_id = _ensure_issue_card(
        ctx, repo, board, issue, replacement=replacement
    )
    if card_id or ctx.dry_run:
        # Dry-run previews the triager card too: the whole 24h preview is what
        # the maintainer signs off on, so both creates must show up in dry-run.jsonl.
        _ensure_triager_card(
            ctx,
            repo,
            board,
            int(issue["number"]),
            card_id,
            issue,
            generation=generation,
            force_new=replacement,
        )
    _remember_labels(ctx, repo, issue)
    _notify_new_issue(ctx, repo, issue)
    return card_id


# -- reopened ---------------------------------------------------------
def _persist_reopened(ctx, repo, number, issue, **extra) -> None:
    if ctx.dry_run:
        return
    fields = {
        "status": "open",
        "last_updated_at": issue.get("updated_at"),
    }
    fields.update(extra)
    ctx.state.upsert_entity(repo, "issue", number, **fields)


def _reopen_issue(ctx, repo, board, issue) -> None:
    number = int(issue["number"])
    entity = ctx.state.get_entity(repo, "issue", number)
    card_id = entity.card_id if entity else None

    if not card_id:
        _open_issue(ctx, repo, board, issue)
        _persist_reopened(ctx, repo, number, issue)
        _notify_reopened(ctx, repo, number, issue)
        return

    state = _card_state(ctx, board, card_id)
    status = (state or {}).get("status") or ""

    if state is None:
        # A transient read failure must never be treated as a dead card: the
        # replacement path would duplicate the issue card. Record it and let
        # reconcile re-enter while the entity still says closed.
        ctx.kanban.comment(
            card_id,
            "Reopened on GitHub, but the card state could not be read; "
            "the card is left untouched for the next reconcile pass.",
            board=board,
            repo=repo,
        )
        return False

    if status in TERMINAL_CARD_STATUSES:
        # A done/archived card cannot be resurrected. Archive a done card so
        # its issue idempotency key is freed, clear the stored id and create a
        # replacement in Triage with a fresh triager.
        if status == "done":
            ctx.kanban.archive(card_id, board=board, repo=repo)
        generation = _triage_generation(ctx, repo, number) + 1
        if not ctx.dry_run:
            _set_triage_generation(ctx, repo, number, generation)
            ctx.state.meta_set(TRIAGE_CARD_META % (repo, number), "")
            _persist_reopened(
                ctx, repo, number, issue, card_id=None
            )
        _open_issue(
            ctx,
            repo,
            board,
            issue,
            replacement=True,
            generation=generation,
        )
        _notify_reopened(ctx, repo, number, issue)
        return

    if status in ("blocked", "scheduled", "ready", "todo", "review"):
        _park_ready_unassigned(ctx, card_id, board=board, repo=repo)
        ctx.kanban.comment(
            card_id,
            "Reopened on GitHub. Card parked Ready (unassigned).",
            board=board,
            repo=repo,
        )
    elif status == "triage":
        if _apply_triager_outcome(ctx, repo, board, number, card_id):
            # done -> parked by the guard; blocked/scheduled/archived -> stays
            # in Triage with its one deduped notification.
            ctx.kanban.comment(
                card_id,
                "Reopened on GitHub. Acted on the stored triager's outcome; "
                "no new triager was created.",
                board=board,
                repo=repo,
            )
        else:
            outcome = _ensure_triager_card(
                ctx, repo, board, number, card_id, issue
            )
            if outcome.already_ran:
                # Terminal triager but not classifiable: leave the card in
                # Triage and let the next reconcile pass retry. Never promote.
                ctx.kanban.comment(
                    card_id,
                    "Reopened on GitHub. The stored triager already ran but "
                    "its outcome is not classifiable; the card stays in "
                    "Triage and the next reconcile retries.",
                    board=board,
                    repo=repo,
                )
            else:
                ctx.kanban.comment(
                    card_id,
                    "Reopened on GitHub. Card stays in Triage; the triager "
                    "flow owns it.",
                    board=board,
                    repo=repo,
                )
    elif status == "running":
        # Do not yank a live worker: the card is running and the reopen is
        # recorded on GitHub; the dispatcher finishes the current claim.
        ctx.kanban.comment(
            card_id,
            "Reopened on GitHub. Card is running — left with the live worker.",
            board=board,
            repo=repo,
        )
    else:
        ctx.kanban.comment(
            card_id,
            "Reopened on GitHub. Card state is unknown — left untouched.",
            board=board,
            repo=repo,
        )

    _persist_reopened(ctx, repo, number, issue)
    _notify_reopened(ctx, repo, number, issue)


def _notify_reopened(ctx, repo, number, issue) -> None:
    ctx.notify(
        "dev",
        notify_lines.reopen_ping(
            _full_repo(ctx, repo),
            number,
            issue.get("title"),
            kind="issue",
            url=issue.get("html_url"),
        ),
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


def _apply_edit(ctx, card_id, repo, board, issue, payload) -> bool:
    """Edit the card when safe; return False when the state read is unknown.

    Unknown state is not evidence of safety: post the non-destructive comment
    fallback and let the caller retry the sync on the next pass.
    """
    number = int(issue["number"])
    state = _card_state(ctx, board, card_id)
    if state is None:
        ctx.kanban.comment(
            card_id, _edit_summary(payload, issue), board=board, repo=repo
        )
        return False

    assigned = bool(state.get("assignee"))
    running = state.get("status") == "running"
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
    return True


def _edit_issue(ctx, payload, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        return _open_issue(ctx, repo, board, issue)

    complete = _apply_edit(ctx, card_id, repo, board, issue, payload)
    _remember_labels(ctx, repo, issue)
    if complete and not ctx.dry_run:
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
def _persist_closed(ctx, repo, number, issue) -> None:
    if ctx.dry_run:
        return
    ctx.state.upsert_entity(
        repo,
        "issue",
        number,
        status="closed",
        last_updated_at=issue.get("updated_at"),
    )


def _close_issue(ctx, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        raise router.SkipEvent(
            "issue %s#%s has no card; reconcile imports it later"
            % (repo, number)
        )
    state = _card_state(ctx, board, card_id)
    status = (state or {}).get("status") or ""
    if status in TERMINAL_CARD_STATUSES:
        # The board is already in the desired end state; still persist the
        # GitHub state so a later missed reopen is recoverable by reconcile.
        _persist_closed(ctx, repo, number, issue)
        return

    reason = issue.get("state_reason") or "completed"
    if status == "triage":
        # ``complete`` refuses a triage card, and we do not want the LLM
        # specifier rewriting a fully-written issue card.
        ctx.kanban.specify_triage_card(card_id, board=board, repo=repo)
    summary = "GitHub issue closed (state_reason=%s): %s" % (
        reason,
        issue.get("html_url") or "",
    )
    try:
        ctx.kanban.complete(
            card_id, board=board, summary=summary, repo=repo
        )
    except KanbanError:
        # An unreadable state may actually be a triage card. The specify call
        # is idempotent (promoted=False when not triage), so it is safe to try
        # once before retrying; a second failure must propagate so the event
        # or reconcile pass retries instead of falsely persisting "closed".
        ctx.kanban.specify_triage_card(card_id, board=board, repo=repo)
        ctx.kanban.complete(
            card_id, board=board, summary=summary, repo=repo
        )
    _persist_closed(ctx, repo, number, issue)


# -- transferred / deleted -------------------------------------------
def _archive_issue(ctx, action, repo, board, issue) -> None:
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        raise router.SkipEvent(
            "issue %s#%s has no card; reconcile imports it later"
            % (repo, number)
        )
    state = _card_state(ctx, board, card_id)
    status = (state or {}).get("status") or ""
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


def _reconcile_edit(ctx, repo, board, issue) -> bool:
    """Apply a reconcile edit; return False if the card state was unknown."""
    number = int(issue["number"])
    card_id = ctx.card_for(repo, "issue", number)
    if not card_id:
        _open_issue(ctx, repo, board, issue)
        return True

    complete = _apply_edit(ctx, card_id, repo, board, issue, None)
    if complete and not ctx.dry_run:
        ctx.state.upsert_entity(
            repo, "issue", number, last_updated_at=issue.get("updated_at")
        )
    return complete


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
    incomplete = False

    for item in items:
        if not isinstance(item, dict):
            continue
        if "pull_request" in item:
            continue
        number = int(item.get("number") or 0)
        updated = item.get("updated_at")
        if updated and (watermark is None or updated > watermark):
            watermark = updated

        try:
            entity = ctx.state.get_entity(repo, "issue", number)
            state = item.get("state")
            if state == "open" and (entity is None or not entity.card_id):
                _open_issue(ctx, repo, board, item)
                continue
            if state == "open" and entity is not None and entity.status == "closed":
                if _reopen_issue(ctx, repo, board, item) is False:
                    incomplete = True
                continue
            if state == "open":
                issue_state = _card_state(ctx, board, entity.card_id)
                issue_status = (
                    (issue_state or {}).get("status") or ""
                )
                if issue_status == "triage":
                    # A stored triager may already have finished (or blocked):
                    # act on its outcome before repairing companion work. This
                    # is the only place the issue card leaves Triage; the
                    # delegated triager cannot mutate it itself.
                    if _apply_triager_outcome(
                        ctx, repo, board, number, entity.card_id
                    ):
                        pass
                    else:
                        # Repair incomplete companion work independently of the
                        # content timestamp: a create/link failure must not
                        # strand a Triage card. Only repair while triage is
                        # unfinished — once the issue card leaves Triage its
                        # triager is done by design, so repairing again would
                        # spawn a new one forever.
                        deferred = []
                        outcome = _ensure_triager_card(
                            ctx,
                            repo,
                            board,
                            number,
                            entity.card_id,
                            item,
                            deferred=deferred,
                        )
                        if outcome.already_ran:
                            # ``already_ran`` is a repair signal only, never
                            # promotion authority. Re-read the triager and let
                            # the single guarded helper decide.
                            if not _apply_triager_outcome(
                                ctx, repo, board, number, entity.card_id
                            ):
                                ctx.logger.warning(
                                    "issue %s#%s triager %s already ran but "
                                    "its outcome is unresolved; card stays in "
                                    "Triage and the next pass retries",
                                    repo,
                                    number,
                                    outcome.card_id,
                                    extra={
                                        "event": "triage.outcome_unresolved"
                                    },
                                )
                        if deferred:
                            incomplete = True
                elif issue_status in KNOWN_CARD_STATUSES:
                    pass
                else:
                    # Unknown issue-card state: no triager work, retry next
                    # pass. The edit path below still records its own
                    # non-destructive comment fallback.
                    incomplete = True
                if (
                    entity is not None
                    and updated
                    and entity.last_updated_at
                    and updated > entity.last_updated_at
                ):
                    if not _reconcile_edit(ctx, repo, board, item):
                        incomplete = True
                _diff_labels(ctx, repo, board, item, entity)
                continue
            if entity is not None and entity.card_id and entity.status != "closed":
                _close_issue(ctx, repo, board, item)
        except Exception:
            incomplete = True
            ctx.logger.exception(
                "issue sync failed for %s#%s" % (repo, number),
                extra={"event": "reconcile.issue_failed"},
            )

    # Completing a triager never changes the GitHub issue, so the delta above
    # can never revisit it. Sweep persisted mappings on every pass, before the
    # watermark write, to promote/notify below-watermark issues too. A sweep
    # failure must not raise out of reconcile; the delta path still repairs it.
    try:
        _sweep_triager_outcomes(ctx, repo, board)
    except Exception:
        ctx.logger.exception(
            "triager outcome sweep failed for %s" % (repo,),
            extra={"event": "reconcile.triager_sweep_failed"},
        )

    # Never advance past incomplete work: a partial import/triager/link failure
    # leaves the previous watermark in place so the next healthy pass repairs it.
    if not ctx.dry_run and not incomplete:
        ctx.state.meta_set(
            SYNCED_META % repo, watermark or utcnow_iso()
        )
