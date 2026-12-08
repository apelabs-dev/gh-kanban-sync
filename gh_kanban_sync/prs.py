"""PR review cards (C3).

The pull_request event only dispatches *review cards*; a push that arrives
while a review is queued re-arms a debounce timer instead of creating a second
card. Every board mutation goes through the Kanban adapter (which self-gates
through :func:`actions.apply_gate`), and every GitHub write goes through
``ctx.gh.write``. Reads are unguarded but never mutate anything.
"""

from __future__ import annotations

import fnmatch
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import (
    capabilities,
    checkruns,
    ci_hold,
    duelock,
    kanban,
    notify_lines,
    pr_comment,
    reconcile,
    render_review,
    router,
)
from .config import default_config_path, load_config, with_overrides
from .context import build_context
from .gh import GitHubError
from .issues import label_helper_command
from .kanban import KanbanError, scrubbed_env
from .labels import UNIVERSAL_LABELS
from .notify import NotifyError
from .state import Entity
from .transport import TransportError

REVIEW_GUIDE_SUBDIR = ("kanban", "review-guides")
VERDICTS = ("Ship", "Ship with nits", "Changes needed", "Blocked")
REPORT_SCHEMA_EXAMPLE = """\
{
  "repo": "owner/name",
  "number": 31,
  "head_sha": "ac27f73b4450c5921cf06958654cdde85142e18a",
  "round": 1,
  "ci": {"passed": 16, "total": 16},
  "verdict": "Ship with nits",
  "merge_risk": "Minimal",
  "model": "commandcode/deepseek/deepseek-v4.1-flash",
  "summary": "2-4 sentences: what the change does and the judgment.",
  "walkthrough": [
    {"path": "src/a.ts", "change": "what changed and why it matters", "area": "optional label"}
  ],
  "findings": [
    {
      "severity": "Major",
      "category": "Correctness",
      "effort": "Quick win",
      "path": "src/a.ts",
      "line": 12,
      "side": "RIGHT",
      "title": "one line, imperative",
      "detail": "1-3 sentences, quotes path:line, says what breaks if unfixed.",
      "diff": "-  the real current line\\n+  the replacement",
      "also_applies_to": ["40-44"]
    }
  ],
  "checks": ["`python -m pytest -q tests/test_a.py` \u2192 12 passed in 0.4s"],
  "files_touched": 2
}"""
SOURCE_CARD_RE = re.compile(r"(?<![0-9A-Za-z_])t_[0-9a-f]{8}(?![0-9A-Za-z_])")
REVIEW_CARD_TITLE_RE = re.compile(r"^Review PR #(\d+)(?: — |$)")
REVIEW_CARD_ROUND_RE = re.compile(r"\(round (\d+)\)\s*$")
PULL_REQUEST_ACTIONS = ("opened", "ready_for_review", "reopened", "synchronize", "closed")
# Actions on which a release PR gets the automatic neutral check (see _release_check).
RELEASE_CHECK_ACTIONS = frozenset({"opened", "reopened", "synchronize", "ready_for_review"})


class CardInFlight(Exception):
    """The review card is claimed by a live worker; dispatch cannot proceed."""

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


# -- pause / manual arm (A5) ---------------------------------------------
def paused(ctx, repo, number) -> bool:
    """Whether the PR is paused (the meta row is the source of truth)."""
    try:
        return (
            ctx.state.meta_get(_paused_key(repo, int(number))) is not None
        )
    except Exception:
        return False


def set_paused(ctx, repo, number, *, head_sha=None) -> None:
    """Pause automatic rounds; an in-flight review is never killed."""
    try:
        ctx.state.meta_set(_paused_key(repo, number), iso(utcnow()))
        fields = {"status": "paused", "review_due_at": None}
        if head_sha:
            fields["last_head_sha"] = head_sha
        ctx.state.upsert_entity(repo, "pr", int(number), **fields)
    except Exception as exc:
        ctx.logger.warning(
            "could not pause %s#%s: %s" % (repo, number, exc),
            extra={"event": "prs.pause_failed"},
        )


def clear_paused(ctx, repo, number) -> None:
    """Resume automatic rounds. The display status is left untouched."""
    try:
        ctx.state.conn.execute(
            "DELETE FROM meta WHERE key=?",
            (_paused_key(repo, number),),
        )
    except Exception as exc:
        ctx.logger.debug(
            "could not clear the pause flag for %s#%s: %s"
            % (repo, number, exc),
            extra={"event": "prs.pause_marker_failed"},
        )


def arm_round_now(
    ctx, repo, number, *, mode=None, head_sha=None, resume=False
) -> None:
    """Arm a due review for the next router tail (bypasses the coalesce wait).

    ``mode="full"`` also records the force marker the sweep uses to bypass the
    same-sha guard. ``resume=True`` marks a `resume`: it never lifts a CI hold.
    """
    due = iso(utcnow())
    n = int(number)
    try:
        entity = ctx.state.get_entity(repo, "pr", n)
        if entity is None:
            ctx.state.upsert_entity(
                repo,
                "pr",
                n,
                last_head_sha=head_sha,
                status="debouncing",
                review_due_at=due,
            )
        else:
            fields = {"review_due_at": due}
            if head_sha and head_sha != entity.last_head_sha:
                fields["last_head_sha"] = head_sha
            if entity.status == "paused":
                # The manual command wins until the sweep has run; the pause
                # meta row still suppresses the next push.
                fields["status"] = "debouncing"
            ctx.state.upsert_entity(repo, "pr", n, **fields)

        # Every manual arm writes the marker: the sweep treats "paused and no
        # marker" as "suppress", so this is what makes an explicit command win
        # over a pause while the pause row keeps suppressing the next push.
        ctx.state.meta_set(
            _force_key(repo, n),
            json.dumps(
                {
                    "mode": "full" if mode == "full" else "review",
                    "sha": head_sha or "",
                    "at": iso(utcnow()),
                    **({"resume": True} if resume else {}),
                },
                sort_keys=True,
            ),
        )
    except Exception as exc:
        ctx.logger.warning(
            "could not arm a review for %s#%s: %s" % (repo, number, exc),
            extra={"event": "prs.arm_failed"},
        )


# -- small-PR author opt-out (reviews.skip) -------------------------------
# Who may opt their own PR out of review: the same trust bar as PR commands.
SKIP_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _skip_marker_present(ctx, pr) -> bool:
    skip = ctx.config.reviews.skip
    body = pr.get("body") if isinstance(pr, dict) else None
    if not skip.enabled or not isinstance(body, str) or not body:
        return False
    return skip.marker.lower() in body.lower()


def _pr_size(pr) -> Optional[tuple]:
    """``(lines, files)`` from a full PR payload, or ``None`` when unknown.

    The PR *list* endpoint omits these fields; callers fetch the PR itself.
    """
    try:
        additions = int(pr["additions"])
        deletions = int(pr["deletions"])
        files = int(pr["changed_files"])
    except (KeyError, TypeError, ValueError):
        return None
    return additions + deletions, files


def skip_review_reason(ctx, repo, number, pr, *, fetch=True) -> Optional[str]:
    """The reason this head's review is skipped, or ``None`` to review it.

    A skip needs all of: ``reviews.skip.enabled``, the marker in the PR body,
    a trusted author association, and a known diff size within both caps.
    Anything missing or unreadable fails closed (the PR is reviewed). A marker
    that is refused is logged, so a surprising review can be explained.
    """
    if not isinstance(pr, dict) or not _skip_marker_present(ctx, pr):
        return None
    skip = ctx.config.reviews.skip

    association = pr.get("author_association")
    size = _pr_size(pr)
    if (association is None or size is None) and fetch:
        full = _fetch_pr(ctx, repo, number)
        if isinstance(full, dict) and full:
            if association is None:
                association = full.get("author_association")
            if size is None:
                size = _pr_size(full)

    refusal = None
    if association not in SKIP_TRUSTED_ASSOCIATIONS:
        refusal = "author association %r is not trusted" % (association,)
    elif size is None:
        refusal = "the diff size could not be read"
    elif size[0] > skip.max_changed_lines:
        refusal = "%s changed lines exceed the %s-line cap" % (
            size[0],
            skip.max_changed_lines,
        )
    elif size[1] > skip.max_changed_files:
        refusal = "%s changed files exceed the %s-file cap" % (
            size[1],
            skip.max_changed_files,
        )
    if refusal is not None:
        ctx.logger.info(
            "PR %s#%s asked to skip review (%s) but %s; reviewing it"
            % (repo, number, skip.marker, refusal),
            extra={"event": "prs.skip_refused"},
        )
        return None
    return "review skipped: author opted out with %s (%s lines, %s files)" % (
        skip.marker,
        size[0],
        size[1],
    )


def _mark_skipped(ctx, repo, number, pr, reason) -> dict:
    """Record the skipped head and publish its completed neutral check.

    No card, no round and no timer: the next push re-evaluates the marker, and
    an explicit ``review``/``full review`` command still dispatches a round.
    """
    sha = (pr.get("head") or {}).get("sha") if isinstance(pr, dict) else None
    entity = ctx.state.get_entity(repo, "pr", number)
    fields = {"status": "skipped", "review_due_at": None}
    if sha:
        fields["last_head_sha"] = sha
    if isinstance(pr, dict) and pr.get("updated_at"):
        fields["last_updated_at"] = pr.get("updated_at")
    ctx.state.upsert_entity(repo, "pr", number, **fields)
    _clear_superseded(ctx, repo, number)
    checkruns.cancel_queued(ctx, repo, number, reason)
    checkruns.publish_skipped(ctx, repo, number, sha, reason=reason)
    ctx.logger.info(
        "PR %s#%s head %s: %s" % (repo, number, str(sha or "?")[:12], reason),
        extra={"event": "prs.review_skipped"},
    )
    return {
        "action": "skipped_opt_out",
        "card_id": entity.card_id if entity is not None else None,
    }


# -- release PR check (Release Please) -----------------------------------
# A release PR never gets a review card. When the release bot opened it from a
# release branch and it touches only release files, the bot also posts the
# required ``Hermes review`` check on that head, so the ruleset never waits on a
# hand-posted run. Every guard fails closed: a refusal means no check, exactly
# as before this path existed.
_RELEASE_CHECK_REASON = "release PR from the release bot; not reviewed"
# GET /pulls/{n}/files stops at 3000 entries: a list that long may be truncated.
_RELEASE_FILE_CAP = 3000
# GET /pulls/{n}/commits lists at most 250 commits: a list that long may be truncated.
_RELEASE_COMMIT_CAP = 250


def _repo_full_name(repo) -> str:
    if not isinstance(repo, dict):
        return ""
    value = repo.get("full_name")
    return value.strip().lower() if isinstance(value, str) else ""


def _release_file_allowed(path, patterns) -> bool:
    """True when *path* matches an allowlist pattern.

    ``**/x`` matches ``x`` at the root and at any depth; other patterns are
    exact fnmatch globs (``CHANGELOG.md`` matches only the root file).
    """
    for pattern in patterns:
        if not pattern:
            continue
        if fnmatch.fnmatchcase(path, pattern):
            return True
        if pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:]):
            return True
    return False


def _release_changed_files(ctx, repo, number) -> list:
    """Every path the PR touches, read from the API (never the payload).

    A rename contributes its old path too. Raises when the list cannot be read,
    holds a malformed entry, or may be truncated.
    """
    full = "%s/%s" % (ctx.config.org, repo)
    items = ctx.gh.get_all(
        "/repos/%s/pulls/%d/files" % (full, int(number)),
        {"per_page": 100},
    )
    if len(items) >= _RELEASE_FILE_CAP:
        raise ValueError("file list may be truncated at %d entries" % len(items))
    paths = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
            raise ValueError("file list has a malformed entry")
        paths.append(item["filename"])
        previous = item.get("previous_filename")
        if isinstance(previous, str) and previous:
            paths.append(previous)
    return paths


def _release_commits(ctx, repo, number) -> list:
    """Every commit on the PR, as GET /pulls/{n}/commits returns it.

    Raises when the list cannot be read, holds a non-object entry, or may be
    truncated. Field checks happen in ``_release_commit_problem``.
    """
    full = "%s/%s" % (ctx.config.org, repo)
    items = ctx.gh.get_all(
        "/repos/%s/pulls/%d/commits" % (full, int(number)),
        {"per_page": 100},
    )
    if len(items) >= _RELEASE_COMMIT_CAP:
        raise ValueError("commit list may be truncated at %d entries" % len(items))
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("commit list has a malformed entry")
    return items


def _release_commit_problem(commit, releasers, committers) -> Optional[str]:
    """Why *commit* is not a release commit, or ``None`` when it is one.

    Only GitHub's own fields count: the linked author and committer logins, and
    the signature verdict. The git author name is never read, so a local
    ``user.name`` cannot pass the check.
    """
    sha = commit.get("sha") if isinstance(commit.get("sha"), str) else ""
    label = "commit %s" % (sha[:12] or "?")

    author = commit.get("author")
    if author is None:
        return "%s author is null" % label
    if not isinstance(author, dict):
        return "%s author is not a GitHub user" % label
    login = author.get("login")
    if not isinstance(login, str) or not login:
        return "%s author has no login" % label
    if login.lower() not in releasers:
        return "%s author %r is not a release login" % (label, login)

    committer = commit.get("committer")
    if committer is None:
        return "%s committer is null" % label
    if not isinstance(committer, dict):
        return "%s committer is not a GitHub user" % label
    login = committer.get("login")
    if not isinstance(login, str) or not login:
        return "%s committer has no login" % label
    if login.lower() not in committers:
        return "%s committer %r is not a release committer" % (label, login)

    inner = commit.get("commit")
    verification = inner.get("verification") if isinstance(inner, dict) else None
    if not isinstance(verification, dict):
        return "%s has no verification" % label
    if verification.get("verified") is not True:
        reason = verification.get("reason")
        return "%s is not verified (reason: %s)" % (
            label,
            reason if isinstance(reason, str) else None,
        )
    return None


def release_check_refusal(ctx, repo, number, pr) -> Optional[tuple]:
    """The first guard *pr* fails, as ``(guard, detail)``; ``None`` = publish.

    The payload-only guards run first, so a fork or a human-opened PR costs no
    API call at all.
    """
    if ctx.gh is None:
        return ("transport", "GitHub App not configured")

    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}

    # 1. Same repository: a fork can name its branch release-please--...
    expected = "%s/%s" % (ctx.config.org, repo)
    head_repo = _repo_full_name(head.get("repo"))
    base_repo = _repo_full_name(base.get("repo"))
    if (
        not head_repo
        or head_repo != base_repo
        or base_repo != expected.lower()
    ):
        return (
            "head_repo",
            "head repo %r is not the base repo %r"
            % (head_repo or None, base_repo or None),
        )

    # 2. Opened by the release bot.
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    login = user.get("login") if isinstance(user.get("login"), str) else ""
    releasers = {name.lower() for name in ctx.config.prs.release_logins}
    if not login or login.lower() not in releasers:
        return ("author", "author %r is not a release login" % (login or None))

    # 3. From a release branch.
    ref = head.get("ref") if isinstance(head.get("ref"), str) else ""
    prefixes = [prefix for prefix in ctx.config.prs.skip_head_prefixes if prefix]
    if not ref or not any(ref.startswith(prefix) for prefix in prefixes):
        return ("head_ref", "head branch %r is not a release branch" % ref)

    # 4. Only release files, read from the API.
    try:
        paths = _release_changed_files(ctx, repo, number)
    except Exception as exc:
        return ("files", "changed files could not be read: %s" % exc)
    if not paths:
        return ("files", "the PR lists no changed files")
    allowed = ctx.config.release_files_for(repo)
    for path in paths:
        if not _release_file_allowed(path, allowed):
            return ("files", "%r is not a release file" % path)

    # 5. No Hermes review run exists on this head yet.
    sha = head.get("sha") if isinstance(head.get("sha"), str) else ""
    if not sha:
        return ("head_sha", "the PR has no head sha")
    try:
        exists = checkruns.review_run_exists(ctx, repo, sha)
    except Exception as exc:
        return ("existing_run", "check runs could not be read: %s" % exc)
    if exists:
        return ("existing_run", "a Hermes review run already exists on %s" % sha[:12])

    # 6. Every commit authored and committed by a release login, with GitHub's
    # signature check passing: a human pushed onto the release branch, or a
    # human forged the bot's git identity, means no automatic check.
    try:
        commits = _release_commits(ctx, repo, number)
    except Exception as exc:
        return ("commit_author", "commits could not be read: %s" % exc)
    if not commits:
        return ("commit_author", "the PR lists no commits")
    committers = {name.lower() for name in ctx.config.prs.release_committers}
    for commit in commits:
        problem = _release_commit_problem(commit, releasers, committers)
        if problem is not None:
            return ("commit_author", problem)
    return None


def _release_check(ctx, repo, number, pr) -> None:
    """Post the release check when every guard passes; otherwise log why not.

    Never raises, and never creates a card, a round or a timer.
    """
    try:
        refusal = release_check_refusal(ctx, repo, number, pr)
    except Exception as exc:
        refusal = ("error", "guard check failed: %s" % exc)
    if refusal is not None:
        guard, detail = refusal
        ctx.logger.debug(
            "release PR %s#%s not checked (guard %s): %s"
            % (repo, number, guard, detail),
            extra={"event": "prs.release_check_refused", "guard": guard},
        )
        return

    sha = (pr.get("head") or {}).get("sha")
    check_id = checkruns.publish_release(
        ctx, repo, number, sha, reason=_RELEASE_CHECK_REASON
    )
    if check_id is not None:
        ctx.logger.info(
            "release PR %s#%s head %s: release check posted (check %s)"
            % (repo, number, str(sha)[:12], check_id),
            extra={"event": "prs.release_check_posted"},
        )


def current_round_for(ctx, repo, number) -> int:
    """The persisted round for this PR (1 when unreadable)."""
    return _current_round(ctx, repo, number)


def round_sha_for(ctx, repo, number) -> Optional[str]:
    """The head sha the current round was dispatched for (the dispatch ledger)."""
    try:
        entity = ctx.state.get_entity(repo, "pr", int(number))
        value = ctx.state.meta_get(_round_sha_key(repo, int(number)))
    except Exception:
        return None
    if value:
        return str(value)
    return entity.last_reviewed_sha if entity is not None else None


def verdict_sha_for(ctx, repo, number) -> Optional[str]:
    """The head sha that actually posted a verdict, or ``None``."""
    try:
        value = ctx.state.meta_get(_verdict_key(repo, int(number)))
    except Exception:
        return None
    return str(value) if value else None


# -- event entry point ----------------------------------------------------
def handle_pull_request(ctx, payload) -> None:
    full_name = ((payload.get("repository") or {}).get("full_name") or "").strip()
    repo = repo_name(payload)
    expected = "%s/%s" % (ctx.config.org, repo)
    if not repo or full_name.lower() != expected.lower():
        _skip(
            ctx,
            "pull_request repository %r is not %r" % (full_name, expected),
        )

    action = payload.get("action")
    if action not in PULL_REQUEST_ACTIONS:
        _skip(ctx, "pull_request action %r is not handled" % (action,))

    if ctx.config.board_for(repo) is None:
        _skip(ctx, "pull_request repo %r is not mapped to a board" % (repo,))

    pr = payload.get("pull_request") or {}
    number = payload.get("number") or pr.get("number")
    if not number:
        _skip(ctx, "pull_request payload has no number")

    login = (pr.get("user") or {}).get("login") or ""
    if ctx.config.is_release_pr(pr):
        # Checked before the generic bot skip: the release bot is a bot too, and
        # its PR still needs the required check. Everything here stays a skip
        # with no card, no round and no timer.
        head = pr.get("head")
        head_ref = head.get("ref") if isinstance(head, dict) else None
        skip_draft = pr.get("draft") is True and action != "ready_for_review"
        if action in RELEASE_CHECK_ACTIONS and not skip_draft:
            _release_check(ctx, repo, number, pr)
        _skip(
            ctx,
            "pull_request %s#%s head %r is a release PR"
            % (repo, number, head_ref or ""),
        )

    if ctx.config.is_bot(login):
        _skip(ctx, "pull_request author %r is a bot" % (login,))

    if pr.get("draft") is True and action != "ready_for_review":
        _skip(ctx, "draft pull_request produces no review card")

    if action == "closed":
        _on_closed(ctx, repo, number, pr)
    elif action == "reopened":
        _on_reopened(ctx, repo, number, pr)
    elif action in ("opened", "ready_for_review"):
        entity = ctx.state.get_entity(repo, "pr", number)
        reason = None
        if entity is None or not entity.card_id:
            reason = skip_review_reason(ctx, repo, number, pr)
        if reason:
            _mark_skipped(ctx, repo, number, pr, reason)
        elif (entity is not None and entity.card_id) or not _ci_hold_defers(
            ctx, repo, number, pr
        ):
            _ensure_card(ctx, repo, number, pr, round_no=None)
    elif action == "synchronize":
        _on_synchronize(ctx, repo, number, pr)


# -- card creation --------------------------------------------------------
def _ensure_card(ctx, repo, number, pr, *, round_no=None) -> Optional[str]:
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

    checkout = ctx.config.checkout_for(repo)
    workspace = "dir:%s" % checkout if checkout is not None else None
    result = ctx.kanban.create_card(
        repo,
        number,
        kind="pr",
        title=title,
        body=body,
        board=board,
        triage=False,
        assignee="reviewer",
        workspace=workspace,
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
        last_reviewed_sha=None,
        last_updated_at=pr.get("updated_at"),
        status="review_requested",
        review_due_at=None,
    )
    _set_round(ctx, repo, number, round_no or 1)
    _set_round_sha(ctx, repo, number, sha)
    checkruns.start(
        ctx, repo, number, sha, round_no or 1, card_id=card_id
    )
    pr_comment.upsert_standby(
        ctx,
        repo,
        number,
        pr_comment.render_pending(round_no or 1, sha),
        round_no=round_no or 1,
        sha=sha,
    )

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

    if paused(ctx, repo, number):
        # No timer and no round: the pause suppresses automatic reviews until
        # `resume`. Publish the paused check so a required `Hermes review`
        # check is present on the new head as well.
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            last_head_sha=sha,
            last_updated_at=pr.get("updated_at"),
            status="paused",
            review_due_at=None,
        )
        checkruns.publish_paused(ctx, repo, number, sha)
        return

    reason = skip_review_reason(ctx, repo, number, pr)
    if reason:
        # The new head opted out: no timer and no supersede. A round already
        # running for an older head finishes and concludes that head's check.
        _mark_skipped(ctx, repo, number, pr, reason)
        return

    due = iso(
        now + timedelta(seconds=ctx.config.reviews.coalesce_seconds)
    )
    if entity is None:
        # The engine missed ``opened``: arm the coalesce timer instead of
        # creating immediately, so the first push of a burst still collapses
        # to one review. The due sweep creates the card through
        # ``_ensure_card``.
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            last_head_sha=sha,
            last_reviewed_sha=None,
            last_updated_at=pr.get("updated_at"),
            status="debouncing",
            review_due_at=due,
        )
        if not ci_hold.applies(ctx, repo, pr):  # a fork head: the due pass decides
            _publish_push_time(ctx, repo, number, sha, None, None)
        return

    status = _card_status(ctx, entity.card_id, _board_for(ctx, entity))
    running = status == "running"
    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_head_sha=sha,
        last_updated_at=pr.get("updated_at"),
        status="superseded" if running else "debouncing",
        review_due_at=due,
    )

    if running:
        # Never kill here: ``reclaim`` re-queues the card as ready and the
        # dispatcher could claim it with the stale brief before the burst
        # ends. The sweep kills once, inside the coalesce window.
        round_no = _current_round(ctx, repo, number)
        round_sha = _round_sha(ctx, entity)
        ctx.state.meta_set(
            _superseded_key(repo, number),
            json.dumps(
                {
                    "sha": sha,
                    "round": round_no,
                    "round_sha": round_sha,
                    "at": iso(now),
                },
                sort_keys=True,
            ),
        )

    if not ci_hold.applies(ctx, repo, pr):  # a fork head: the due pass decides
        _publish_push_time(ctx, repo, number, sha, entity, status)


def _ci_hold_defers(ctx, repo, number, pr) -> bool:
    """``prs.ci_hold``: leave a fresh fork head to the due pass instead.

    Its CI state is not known yet; the due pass classifies it after the
    coalesce window. A head that already went to a reviewer is not deferred.
    """
    sha = ci_hold.head_sha(pr)
    if not (sha and ci_hold.applies(ctx, repo, pr)):
        return False
    if round_sha_for(ctx, repo, number) == sha:
        return False
    due = utcnow() + timedelta(seconds=ctx.config.reviews.coalesce_seconds)
    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_head_sha=sha,
        last_updated_at=pr.get("updated_at"),
        status="debouncing",
        review_due_at=iso(due),
    )
    return True


def _ci_hold_gate(ctx, entity, force, now) -> tuple:
    """``prs.ci_hold``: park a fork head whose CI awaits approval.

    Re-reads the live PR and classifies CI for that exact head. A held head
    gets no card, no round and no check write of any kind; the row is
    re-checked every ``recheck_seconds``. ``None`` = review as usual: not a
    fork, not held, unknown CI state, or `review` / `full review` issued
    against this very head. Returns ``(that, sha)``; *sha* is the head read
    (``""`` none, ``None`` hold off), the only fork head this pass may dispatch.
    """
    if not ctx.config.prs.ci_hold.enabled:
        return None, None
    repo, number = entity.repo, entity.number
    pr = _fetch_pr(ctx, repo, number)
    runs = ci_held_runs(ctx, repo, number, pr, force)
    if runs is None:
        return None, ci_hold.head_sha(pr) or ""
    recheck = timedelta(seconds=ctx.config.prs.ci_hold.recheck_seconds)
    ctx.state.upsert_entity(
        repo, "pr", number, status="ci_held", review_due_at=iso(now + recheck)
    )
    ci_hold.announce(ctx, repo, number, ci_hold.head_sha(pr), runs)
    return {"action": "ci_held", "card_id": entity.card_id}, None


def ci_held_runs(ctx, repo, number, pr, force=None) -> Optional[list]:
    """The held run ids when the live *pr* head is CI-held; ``None`` as above."""
    sha = ci_hold.head_sha(pr)
    if not (sha and ci_hold.applies(ctx, repo, pr)):
        return None
    if pr.get("state") != "open" or pr.get("draft") is True:
        return None
    if round_sha_for(ctx, repo, number) == sha:
        return None  # this head already went to a reviewer
    if force is not None and not force.get("resume") and force.get("sha") == sha:
        return None
    try:
        return ci_hold.held_runs(ctx, repo, sha)
    except Exception as exc:
        ctx.logger.warning(
            "could not read the CI state of %s#%s head %s; reviewing it as "
            "usual: %s" % (repo, number, sha[:12], _short_error(exc)),
            extra={"event": "prs.ci_hold_check_failed"},
        )
        return None


def _publish_push_time(ctx, repo, number, sha, entity, status) -> None:
    """Show the armed round on the PR now instead of when the window ends.

    Posts the queued ``Hermes review`` check on the new head and edits the
    standby comment to the queued line, for the round that will fire. Both are
    adopted/edited (never duplicated) by the round's own dispatch, and a queued
    check left from an older head is concluded as superseded. A head that
    already went to a reviewer (same-sha guard) buys nothing. While a round is
    running for the older head, only the check is published: the standby
    comment still describes that live round until the sweep supersedes it.
    Failures are logged and swallowed: the armed timer must survive them.
    """
    try:
        if not sha:
            return
        if entity is not None and sha == entity.last_reviewed_sha:
            # Same head as the last dispatched round: no new round, no new
            # check. A queued check from a different head is now moot.
            checkruns.cancel_queued(
                ctx, repo, number, "superseded by a newer push (gh-sync)"
            )
            return
        if entity is None:
            round_no, card_id = 1, None
        else:
            round_no = _next_round_no(
                ctx, entity, repo, number, status in ("done", "review")
            )
            card_id = entity.card_id
        checkruns.publish_queued(
            ctx, repo, number, sha, round_no, card_id=card_id
        )
        if status != "running":
            pr_comment.upsert_queued(
                ctx,
                repo,
                number,
                pr_comment.render_pending(round_no, sha),
                round_no=round_no,
                sha=sha,
            )
    except Exception as exc:
        ctx.logger.warning(
            "could not publish the push-time review state for %s#%s: %s"
            % (repo, number, exc),
            extra={"event": "prs.push_publish_failed"},
        )


# -- due-review sweep -----------------------------------------------------
# These outcomes own their entity row (timer/status). The sweep must not
# overwrite them with "review_requested" or clear a timer twice.
_SELF_MANAGED_ACTIONS = {
    "deferred",
    "skipped_draft",
    "merged",
    "closed",
    "unsupported_reopen",
    "running_current",
    "supersede_unsupported",
    "superseded_deferred",
    "in_flight",
    "skipped_opt_out",
}


def process_due_reviews(ctx, payload=None, *, repo=None, now=None) -> list:
    """Dispatch every due review round (single-flight).

    Also registered as a router tail, so the *first* positional after ``ctx``
    may be the event payload; it is ignored. ``repo``/``now`` stay keyword-only
    for the reconciler and tests. If another process is already running the
    due pass (the minutely cron, a webhook tail or the reconcile), this one
    skips quietly and returns ``[]``.
    """
    rows = run_due_pass(ctx, repo=repo, now=now)
    return rows if rows is not None else []


def run_due_pass(ctx, *, repo=None, now=None) -> Optional[list]:
    """The due pass under the single-flight lock; ``None`` if another holds it.

    The due query runs *inside* the lock so a row dispatched by the holder is
    already cleared when the next pass reads it.
    """
    with duelock.try_hold(ctx) as held:
        if not held:
            ctx.logger.debug(
                "due-review pass already running elsewhere; skipping",
                extra={"event": "prs.due_pass_busy"},
            )
            return None
        return _process_due_rows(ctx, repo=repo, now=now)


def _process_due_rows(ctx, *, repo=None, now=None) -> list:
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
        try:
            board = _board_for(ctx, entity)
            outcome = _sweep_one(ctx, entity, board, now)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            ctx.logger.warning(
                "due review for %s#%s failed: %s"
                % (entity.repo, entity.number, error),
                extra={"event": "prs.sweep_row_failed"},
            )
            results.append(
                {
                    "repo": entity.repo,
                    "number": entity.number,
                    "action": "error",
                    "card_id": entity.card_id,
                    "error": error,
                }
            )
            continue
        results.append(
            {
                "repo": entity.repo,
                "number": entity.number,
                "action": outcome.get("action") or "noop",
                "card_id": outcome.get("card_id") or entity.card_id,
            }
        )
    return results


def _sweep_one(ctx, entity, board, now) -> dict:
    """One due row: honour a pause/manual arm, else dispatch normally."""
    force = _force(ctx, entity)
    paused_here = paused(ctx, entity.repo, entity.number)

    if force is None and paused_here:
        # Safety net for a timer armed before the pause. An explicit
        # `review`/`full review`/`resume` always writes a force marker first
        # (``arm_round_now``), so a manual arm is not swallowed here even
        # though the pause row survives it.
        ctx.state.upsert_entity(
            entity.repo,
            "pr",
            entity.number,
            review_due_at=None,
            status="paused",
        )
        checkruns.cancel_queued(
            ctx, entity.repo, entity.number, "review paused before it started"
        )
        return {"action": "paused", "card_id": entity.card_id}

    held, gated_sha = _ci_hold_gate(ctx, entity, force, now)
    if held is not None:
        return held

    full_force = force is not None and force.get("mode") == "full"
    # An explicit command (review / full review / resume) beats the opt-out.
    outcome = _sweep_due_round(
        ctx,
        entity,
        board,
        now,
        full_force=full_force,
        honor_skip=force is None,
        gated_sha=gated_sha,
    )

    if force is not None and outcome.get("action") not in (
        "deferred",
        "superseded_deferred",
        "in_flight",
    ):
        _clear_force(ctx, entity.repo, entity.number)
    return outcome


def _sweep_due_round(
    ctx, entity, board, now, *, full_force=False, honor_skip=True, gated_sha=None
) -> dict:
    """The pre-A5 dispatch decision, with the same-sha guard optionally bypassed."""
    status, in_flight = _card_state(ctx, entity.card_id, board)
    if status != "running":
        if in_flight:
            return _in_flight_outcome(ctx, entity)
        if (
            not full_force
            and entity.last_head_sha
            and entity.last_head_sha == entity.last_reviewed_sha
        ):
            # This head already went to a reviewer: a duplicate or same-sha
            # push must not buy a second round. Clear the timer, drop any
            # stale supersede marker, and say so.
            had_marker = _superseded(ctx, entity) is not None
            ctx.state.upsert_entity(
                entity.repo, "pr", entity.number, review_due_at=None
            )
            if had_marker:
                ctx.state.upsert_entity(
                    entity.repo,
                    "pr",
                    entity.number,
                    status="review_requested",
                )
                _clear_superseded(ctx, entity.repo, entity.number)
            return {"action": "noop", "card_id": entity.card_id}
        try:
            return _next_review_round(
                ctx, entity, now, honor_skip=honor_skip, gated_sha=gated_sha
            )
        except CardInFlight:
            return _in_flight_outcome(ctx, entity)

    round_sha = _round_sha(ctx, entity)
    head_sha = entity.last_head_sha
    if round_sha and (not head_sha or round_sha == head_sha):
        # The in-flight round already reviews this head: nothing to supersede.
        ctx.state.upsert_entity(
            entity.repo,
            "pr",
            entity.number,
            last_reviewed_sha=head_sha or round_sha,
            review_due_at=None,
            status="review_requested",
        )
        _clear_superseded(ctx, entity.repo, entity.number)
        return {"action": "running_current", "card_id": entity.card_id}

    if round_sha:
        return _supersede_running(
            ctx, entity, board, now, round_sha, honor_skip=honor_skip,
            gated_sha=gated_sha,
        )

    return _defer_due(ctx, entity, now)


def _supersede_running(
    ctx, entity, board, now, round_sha, *, honor_skip=True, gated_sha=None
) -> dict:
    """Cancel the in-flight check, reclaim the card once, then dispatch."""
    repo = entity.repo
    number = entity.number
    reason = "PR %s#%s head %s supersedes the in-flight round %s" % (
        repo,
        number,
        str(entity.last_head_sha or "?")[:12],
        str(round_sha or "?")[:12],
    )

    checkruns.conclude_cancelled(
        ctx,
        repo,
        number,
        "superseded by a newer push (gh-sync)",
        expected_sha=round_sha,
    )

    if not ctx.caps().reclaim:
        capabilities.note_missing(
            ctx,
            "reclaim",
            "a deferred supersede that cancels the check and waits for the "
            "running round to finish",
        )
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            status="supersede_unsupported",
            review_due_at=entity.review_due_at or iso(now),
        )
        return {
            "action": "supersede_unsupported",
            "card_id": entity.card_id,
        }

    try:
        ctx.kanban.reclaim(
            entity.card_id, board=board, repo=repo, reason=reason
        )
    except KanbanError as exc:
        # ``reclaim`` on a live worker kills it and succeeds; its only refusal
        # is "cannot reclaim <id> (not running or unknown id)", i.e. the worker
        # finished first. Fall through to the normal dispatch below.
        ctx.logger.debug(
            "could not reclaim %s (worker finished first?): %s"
            % (entity.card_id, exc),
            extra={"event": "prs.reclaim_failed"},
        )

    # A killed/superseded round leaves the ledger at the last posted verdict,
    # so the follow-up brief's delta is verdict -> new head.
    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_reviewed_sha=_verdict_sha(ctx, entity),
    )
    refreshed = ctx.state.get_entity(repo, "pr", number) or entity
    try:
        return _next_review_round(
            ctx, refreshed, now, honor_skip=honor_skip, gated_sha=gated_sha
        )
    except CardInFlight:
        return _in_flight_outcome(ctx, refreshed)


def _list_open_prs(ctx, repo_full_name):
    """The open-PR listing shared by the backfill and the closed-card sweep.

    ``None`` means "could not read it": callers must not treat that as an
    empty list (a read failure never archives anything).
    """
    if ctx.gh is None:
        return None

    org, _, repo = (repo_full_name or "").partition("/")
    if org != ctx.config.org:
        return None
    if not ctx.config.board_for(repo):
        return None

    try:
        return ctx.gh.get_all(
            "/repos/%s/%s/pulls" % (ctx.config.org, repo),
            {"state": "open", "per_page": 100},
        )
    except Exception:
        ctx.logger.exception(
            "PR backfill list failed for %s" % (repo,),
            extra={"event": "reconcile.pr_backfill_failed"},
        )
        return None


def backfill_open_prs(ctx, repo_full_name, *, items=None) -> None:
    """Create review cards for open PRs gh-sync has no state for yet.

    A PR that was already open before gh-sync went live would otherwise wait
    for its next GitHub event. Only the first sighting of a PR is handled here:
    anything with an entity row already belongs to the normal state machine
    (including a debouncing/pending row), so this pass leaves it untouched.
    """
    if ctx.gh is None:
        return

    org, _, repo = (repo_full_name or "").partition("/")
    if org != ctx.config.org:
        return
    board = ctx.config.board_for(repo)
    if not board:
        return

    if items is None:
        items = _list_open_prs(ctx, repo_full_name)
    if items is None:
        return

    for item in items:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        if not number:
            continue
        login = (item.get("user") or {}).get("login")
        if ctx.config.is_bot(login):
            continue
        if ctx.config.is_release_pr(item):
            head = item.get("head")
            head_ref = head.get("ref") if isinstance(head, dict) else None
            ctx.logger.debug(
                "PR backfill skips release PR %s#%s head %r"
                % (repo, number, head_ref or ""),
                extra={"event": "prs.skip"},
            )
            continue
        if item.get("draft") is True:
            continue
        if ctx.state.get_entity(repo, "pr", number) is not None:
            continue
        try:
            reason = skip_review_reason(ctx, repo, number, item)
            if reason:
                full = _fetch_pr(ctx, repo, number)
                _mark_skipped(
                    ctx,
                    repo,
                    number,
                    full if isinstance(full, dict) and full else item,
                    reason,
                )
                continue
            if not _ci_hold_defers(ctx, repo, number, item):
                _ensure_card(ctx, repo, number, item, round_no=None)
        except Exception:
            ctx.logger.exception(
                "PR backfill failed for %s#%s" % (repo, number),
                extra={"event": "reconcile.pr_backfill_failed"},
            )


def _bot_or_release(ctx, item) -> bool:
    """A PR the handler always skips: a bot author or a release-please branch."""
    login = (item.get("user") or {}).get("login")
    return bool(ctx.config.is_bot(login)) or bool(ctx.config.is_release_pr(item))


def _replay_head(ctx, org, short, number, action, pr) -> None:
    """Hand one replayed pull_request event to the handler the webhook would use."""
    handle_pull_request(
        ctx,
        {
            "action": action,
            "number": number,
            "repository": {"name": short, "full_name": "%s/%s" % (org, short)},
            "pull_request": pr,
        },
    )


def sweep_open_heads(ctx, repo_full_name, *, items=None) -> dict:
    """Replay the pull_request event a lost webhook would have delivered.

    ``synchronize`` and ``opened`` reach gh-sync only through the webhook, and
    GitHub does not redeliver one that hit a closed listener, so a head pushed
    while the gateway was down stays invisible. For every open PR whose listed
    head differs from ``last_head_sha`` (or that has no entity row yet), the
    listing is only a snapshot: the live PR is read and the decision is made on
    it. The row is read before and after that live read; if its
    ``last_head_sha`` moved in between, the PR is skipped for this pass and the
    next pass decides. A PR that is no longer open is skipped too, and a failed
    read replays nothing. The live payload goes to :func:`handle_pull_request`
    as the event it missed, so rounds, the opt-out, pauses, drafts and release
    PRs keep one code path. The sweep is stricter than the ``opened`` webhook on
    purpose, so a paused PR never gets a card from a sweep. An unchanged head is
    a no-op, and one PR's failure does not stop the rest. An open release PR
    with no entity row and no ``Hermes review`` run on its head gets
    :func:`_release_check` (``release_checked``): no row, card or round. A
    failed run read counts as an error.
    """
    summary = {
        "open": 0,
        "stale": 0,
        "replayed": 0,
        "skipped": 0,
        "release_checked": 0,
        "errors": 0,
        "first_error": None,
    }
    org, _, short = (repo_full_name or "").strip().rstrip("/").partition("/")
    if ctx.gh is None or org != ctx.config.org or not short:
        return summary
    if not ctx.config.board_for(short):
        return summary

    if items is None:
        items = _list_open_prs(ctx, repo_full_name)
    if items is None:
        return summary

    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        summary["open"] += 1
        head = item.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if not sha or item.get("draft") is True:
            continue
        try:
            entity = ctx.state.get_entity(short, "pr", number)
            if entity is not None and entity.last_head_sha == sha:
                continue
            if _bot_or_release(ctx, item):
                if entity is None:
                    # Never recorded and never reviewable: nothing to replay.
                    # A release PR still needs its neutral check but never gets
                    # a row. A failed run read raises into the per-PR handler.
                    if ctx.config.is_release_pr(item) and not (
                        checkruns.review_run_exists(ctx, short, sha)
                    ):
                        _release_check(ctx, short, number, item)
                        summary["release_checked"] += 1
                    else:
                        summary["skipped"] += 1
                    continue
                # Recorded before the rule applied. The handler skips bot and
                # release PRs before it writes any state, so the listing item
                # is enough: no live read and no stale count.
                _replay_head(ctx, org, short, number, "synchronize", item)
                continue
            row_before = entity.last_head_sha if entity is not None else None
            live = _fetch_pr(ctx, short, number)
            if not isinstance(live, dict) or not live:
                raise RuntimeError("could not re-read the live PR")
            # Re-read the row after the live GET. If its head moved during the
            # read, the row changed under the sweep: skip the PR for this pass.
            entity = ctx.state.get_entity(short, "pr", number)
            row_after = entity.last_head_sha if entity is not None else None
            if row_after != row_before:
                summary["skipped"] += 1
                continue
            state = live.get("state")
            if state is not None and state != "open":
                summary["skipped"] += 1
                continue
            if live.get("draft") is True:
                continue
            live_head = live.get("head")
            live_sha = live_head.get("sha") if isinstance(live_head, dict) else None
            if not live_sha:
                raise RuntimeError("live PR has no head sha")
            if entity is not None and entity.last_head_sha == live_sha:
                continue
            summary["stale"] += 1
            # A PR gh-sync never recorded is an ``opened`` it missed. A paused
            # PR is replayed as a push so the pause keeps suppressing it.
            action = (
                "opened"
                if entity is None and not paused(ctx, short, number)
                else "synchronize"
            )
            _replay_head(ctx, org, short, number, action, live)
            summary["replayed"] += 1
        except router.SkipEvent:
            summary["skipped"] += 1
        except Exception as exc:
            summary["errors"] += 1
            if summary["first_error"] is None:
                summary["first_error"] = "%s: %s" % (type(exc).__name__, exc)
            ctx.logger.warning(
                "head sweep failed for %s#%s: %s" % (short, number, exc),
                extra={"event": "reconcile.prs_head_sweep_failed"},
            )

    ctx.logger.info(
        "PR head sweep for %s: %s open, %s stale, %s replayed, %s skipped, "
        "%s release checked, %s errors"
        % (
            short,
            summary["open"],
            summary["stale"],
            summary["replayed"],
            summary["skipped"],
            summary["release_checked"],
            summary["errors"],
        ),
        extra={"event": "reconcile.prs_head_sweep"},
    )
    return summary


def archive_closed_review_cards(ctx, repo_full_name, *, items=None) -> dict:
    """Archive review cards whose PR is closed but whose close event was lost.

    Candidates are state entities with a card and active board cards matching
    ``Review PR #<n>`` that have no state row. An entity row already recorded
    terminal (``closed``/``merged``) is never a candidate again: it was
    dispositioned by an earlier pass, and re-selecting it would repeat a no-op
    close forever. A read failure (the open-PR listing or the PR itself) skips
    the candidate; only a confirmed closed PR is closed out.
    """
    summary = {
        "candidates": 0,
        "closed": 0,
        "skipped": 0,
        "errors": 0,
        "first_error": None,
    }
    try:
        short = (repo_full_name or "").rstrip("/").split("/")[-1]
        board = ctx.config.board_for(short) or ctx.config.unmapped_repo.board

        if items is None:
            items = _list_open_prs(ctx, repo_full_name)
        if items is None:
            return summary

        open_numbers = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                open_numbers.add(int(item.get("number")))
            except (TypeError, ValueError):
                continue

        candidates = {}
        try:
            rows = ctx.state.conn.execute(
                "SELECT * FROM entities WHERE repo=? AND kind='pr' "
                "AND card_id IS NOT NULL "
                "AND (status IS NULL OR status NOT IN ('closed','merged'))",
                (short,),
            ).fetchall()
        except Exception as exc:
            ctx.logger.warning(
                "closed-PR sweep could not read state for %s: %s"
                % (short, exc),
                extra={"event": "reconcile.prs_closed_sweep_state_failed"},
            )
            rows = []

        for row in rows:
            entity = Entity(**dict(row))
            try:
                number = int(entity.number)
            except (TypeError, ValueError):
                continue
            if number in open_numbers:
                continue
            candidates.setdefault(
                number, (entity.card_id, entity.board or board, entity)
            )

        try:
            cards = ctx.kanban.list(board)
        except Exception as exc:
            ctx.logger.debug(
                "closed-PR sweep could not list %s: %s" % (board, exc),
                extra={"event": "reconcile.prs_closed_sweep_board_failed"},
            )
            cards = []

        for card in cards or []:
            if not isinstance(card, dict):
                continue
            match = REVIEW_CARD_TITLE_RE.match(str(card.get("title") or ""))
            if not match:
                continue
            status = str(card.get("status") or "")
            if status in ("done", "archived", "blocked"):
                continue
            body = str(card.get("body") or "")
            if body and short not in body:
                # A shared board: the title only carries the PR number.
                continue
            try:
                number = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if number in open_numbers or number in candidates:
                continue
            card_id = card.get("id")
            if not card_id:
                continue
            candidates[number] = (str(card_id), board, None)

        summary["candidates"] = len(candidates)
        for number, (card_id, card_board, entity) in sorted(
            candidates.items()
        ):
            try:
                pr = _fetch_pr(ctx, short, number)
                if not isinstance(pr, dict) or not pr:
                    summary["skipped"] += 1
                    continue
                if pr.get("state") != "closed" and pr.get("merged") is not True:
                    continue
                disposed = _close_pr_disposition(
                    ctx,
                    short,
                    number,
                    pr,
                    card=card_id,
                    board=card_board,
                    entity=entity,
                )
                if disposed:
                    summary["closed"] += 1
                else:
                    summary["skipped"] += 1
            except Exception as exc:
                summary["errors"] += 1
                if summary["first_error"] is None:
                    summary["first_error"] = "%s: %s" % (
                        type(exc).__name__,
                        exc,
                    )
                ctx.logger.warning(
                    "closed-PR sweep failed for %s#%s: %s"
                    % (short, number, exc),
                    extra={"event": "reconcile.prs_closed_sweep_card_failed"},
                )

        ctx.logger.info(
            "closed-PR sweep for %s: %s candidates, %s closed, "
            "%s skipped, %s errors"
            % (
                short,
                summary["candidates"],
                summary["closed"],
                summary["skipped"],
                summary["errors"],
            ),
            extra={"event": "reconcile.prs_closed_sweep"},
        )
        return summary
    except Exception as exc:
        ctx.logger.warning(
            "closed-PR sweep failed for %s: %s" % (repo_full_name, exc),
            extra={"event": "reconcile.prs_closed_sweep_failed"},
        )
        return summary


def _find_review_for_head(ctx, full, number, sha):
    """The newest Hermes review posted by THIS bot on *sha*, or ``None``.

    The author check is mandatory: an unconfigured ``github.bot_login`` is
    resolved through ``GET /app`` (``ctx.gh.bot_login()``), never relaxed to
    "any author with the marker". An unknown identity returns ``None`` so a
    human's marker-bodied review can never close a required check. A review
    on a different commit never counts; read failures are debug-logged and
    treated as "none".
    """
    try:
        bot_login = (ctx.gh.bot_login() or "").strip().lower()
    except Exception:
        bot_login = ""
    if not bot_login:
        ctx.logger.debug(
            "cannot resolve this app's bot login; not trusting any review "
            "for %s#%s" % (full, number),
            extra={"event": "prs.check_catch_up_unknown_bot"},
        )
        return None

    try:
        response = ctx.gh.get(
            "/repos/%s/pulls/%d/reviews" % (full, int(number)),
            {"per_page": 100},
        )
        reviews = response.json() or []
    except Exception as exc:
        ctx.logger.debug(
            "could not read reviews for %s#%s: %s"
            % (full, number, _short_error(exc)),
            extra={"event": "prs.check_catch_up_read_failed"},
        )
        return None
    if not isinstance(reviews, list):
        return None

    newest = None
    newest_id = None
    for item in reviews:
        if not isinstance(item, dict):
            continue
        if str(item.get("commit_id") or "") != str(sha):
            continue
        if render_review.verdict_from_body(item.get("body")) is None:
            continue
        user = item.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or login.strip().lower() != bot_login:
            continue
        raw_id = item.get("id")
        try:
            value = int(raw_id)
        except (TypeError, ValueError):
            value = None
        if newest is None or (
            value is not None and (newest_id is None or value > newest_id)
        ):
            newest = item
            if value is not None:
                newest_id = value
    return newest


def _catch_up_checks(ctx, repo_full_name) -> list:
    """Conclude persisted in-progress checks from reviews already on the PR.

    Nothing here PATCHes a second time: a successful conclusion marks the
    record completed, so the next pass has no pending row for it.
    """
    if ctx.gh is None:
        return []
    org, _, short = str(repo_full_name or "").strip().rstrip("/").partition("/")
    if org != ctx.config.org or not short:
        return []

    full = "%s/%s" % (org, short)
    concluded = []
    for number, record in checkruns.pending(ctx, short):
        sha = record.get("sha")
        if not sha:
            continue

        entity = None
        try:
            entity = ctx.state.get_entity(short, "pr", number)
        except Exception:
            entity = None
        if entity is not None and entity.card_id:
            status, in_flight = _card_state(
                ctx, entity.card_id, _board_for(ctx, entity)
            )
            status = str(status or "").strip().lower()
            if in_flight or status not in ("done", "archived", "review"):
                ctx.logger.debug(
                    "check %s#%s has a live or unpublished review card %s "
                    "(status %s); leaving it to the worker"
                    % (short, number, entity.card_id, status or "unknown"),
                    extra={"event": "prs.card_in_flight"},
                )
                continue

        review = _find_review_for_head(ctx, full, number, sha)
        if review is None:
            continue
        record_round = record.get("round_no")
        body_round = render_review.round_from_body(review.get("body"))
        if body_round is None or record_round is None:
            ctx.logger.debug(
                "review on %s#%s or its check record carries no round; not "
                "concluding the pending check" % (short, number),
                extra={"event": "prs.check_catch_up_round_missing"},
            )
            continue
        try:
            same_round = int(record_round) == body_round
        except (TypeError, ValueError):
            same_round = False
        if not same_round:
            ctx.logger.debug(
                "review on %s#%s states round %s, not the pending round "
                "%s; not concluding it"
                % (short, number, body_round, record_round),
                extra={"event": "prs.check_catch_up_round_mismatch"},
            )
            continue
        verdict = render_review.verdict_from_body(review.get("body"))
        if verdict is None:
            continue

        checkruns.conclude_verdict(
            ctx,
            short,
            number,
            verdict,
            expected_sha=sha,
            expected_round=record_round,
            expected_check_id=record.get("check_id"),
        )
        pr_comment.finalize(
            ctx,
            short,
            number,
            pr_comment.finished_text(
                ctx, short, number, verdict, url=review.get("html_url")
            ),
            round_no=pr_comment.current_round(ctx, short, number),
            sha=sha,
        )
        ctx.logger.info(
            "caught up check for %s#%s on %s: %s"
            % (short, number, str(sha)[:7], verdict),
            extra={"event": "prs.check_catch_up"},
        )
        concluded.append(
            {
                "repo": short,
                "number": number,
                "sha": sha,
                "verdict": verdict,
            }
        )
    return concluded


def reconcile_prs(ctx, repo_full_name) -> dict:
    items = _list_open_prs(ctx, repo_full_name)
    closed = {"errors": 0, "first_error": None}
    heads = {"errors": 0, "first_error": None}
    if items is not None:
        backfill_open_prs(ctx, repo_full_name, items=items)
        heads = sweep_open_heads(ctx, repo_full_name, items=items)
        closed = archive_closed_review_cards(ctx, repo_full_name, items=items)
    _catch_up_checks(ctx, repo_full_name)
    short_name = (repo_full_name or "").rstrip("/").split("/")[-1]
    due = process_due_reviews(ctx, repo=short_name)
    due_errors = [row for row in due if row.get("action") == "error"]
    first_error = closed.get("first_error") or heads.get("first_error")
    for row in due_errors:
        if first_error:
            break
        first_error = row.get("error")
    return {
        "due_reviews": due,
        "head_sweep": heads,
        "errors": int(closed.get("errors") or 0)
        + int(heads.get("errors") or 0)
        + len(due_errors),
        "first_error": first_error,
    }


# -- reopen-the-same-card state machine -----------------------------------
def _defer_due(ctx, entity, now) -> dict:
    due = iso(
        now + timedelta(seconds=ctx.config.reviews.coalesce_seconds)
    )
    ctx.state.upsert_entity(
        entity.repo, "pr", entity.number, review_due_at=due, status="debouncing"
    )
    return {"action": "deferred", "card_id": entity.card_id}


def _next_review_round(
    ctx, entity, now, pr=None, *, honor_skip=True, gated_sha=None
) -> dict:
    repo = entity.repo
    number = entity.number
    board = _board_for(ctx, entity)

    # Revalidate against GitHub before touching the card. A read failure (or
    # an empty payload) must never be mistaken for "still open": defer and
    # retry instead of reopening a review for a PR that may be gone.
    if pr is None:
        if ctx.gh is not None:
            pr = _fetch_pr(ctx, repo, number)
            if not isinstance(pr, dict) or not pr:
                return _defer_due(ctx, entity, now)
            head_sha = (pr.get("head") or {}).get("sha")
            if head_sha and head_sha != entity.last_head_sha:
                ctx.state.upsert_entity(
                    repo, "pr", number, last_head_sha=head_sha
                )
                entity = (
                    ctx.state.get_entity(repo, "pr", number) or entity
                )
            if gated_sha is not None and ci_hold.applies(ctx, repo, pr):
                if ci_hold.head_sha(pr) != gated_sha:  # the gate classified another head
                    return _defer_due(ctx, entity, now)  # the next pass classifies this one

    if isinstance(pr, dict) and pr:
        if pr.get("draft") is True:
            ctx.state.upsert_entity(
                repo, "pr", number, review_due_at=None, status="draft_pending"
            )
            checkruns.cancel_queued(ctx, repo, number, "PR is a draft")
            return {"action": "skipped_draft", "card_id": entity.card_id}
        if pr.get("merged") is True or pr.get("state") == "closed":
            return _due_terminal(ctx, entity, pr, board, now)
        if honor_skip:
            reason = skip_review_reason(ctx, repo, number, pr)
            if reason:
                return _mark_skipped(ctx, repo, number, pr, reason)

    status = _card_status(ctx, entity.card_id, board)

    if status is None:
        if entity.card_id:
            # The card exists but its board could not be read back. Re-arm the
            # timer instead of dropping the pending re-review: the next
            # reconcile retries, and `gh-sync status` still shows it as due.
            return _defer_due(ctx, entity, now)
        card_id = _ensure_card(
            ctx,
            repo,
            number,
            pr if isinstance(pr, dict) else {},
            round_no=1,
        )
        return {"action": "created", "card_id": card_id}

    if status == "running":
        return _defer_due(ctx, entity, now)

    if gated_sha is not None and ci_hold.applies(ctx, repo, pr):
        if entity.last_head_sha != gated_sha:  # _pr_with_head would dispatch the row's head
            return _defer_due(ctx, entity, now)  # a webhook moved it: the next pass classifies
    data = _pr_with_head(pr if isinstance(pr, dict) else {}, entity)
    was_completed = status in ("done", "review")

    if status == "archived":
        return _terminal_reopen_unsupported(ctx, entity, data, board)

    if status == "done" and not ctx.caps().reopen:
        return _terminal_reopen_unsupported(ctx, entity, data, board)

    round_no = _next_round_no(ctx, entity, repo, number, was_completed)
    return _dispatch_round(ctx, entity, data, board, status, round_no)


_ABSENT = object()


def _next_round_no(ctx, entity, repo, number, was_completed) -> int:
    """A new round only after a completed round.

    The round advances when the completed round really posted a verdict
    (``last_reviewed_sha == pr_verdict_sha``). A card that predates the
    verdict ledger has no ``pr_verdict_sha`` at all; treat that as "posted"
    so an upgrade does not restart every live card's numbering at round 1.
    """
    current = _current_round(ctx, repo, number)
    try:
        present = (
            ctx.state.meta_get(_verdict_key(repo, number), _ABSENT) is not _ABSENT
        )
    except Exception:
        present = False
    if was_completed and (
        not present or entity.last_reviewed_sha == _verdict_sha(ctx, entity)
    ):
        return current + 1
    return current


def _dispatch_round(ctx, entity, data, board, status, round_no) -> dict:
    """The single dispatch write: card, ledger, marker and check run.

    Ordering is load-bearing: ``assign`` -> ``edit_card`` -> ledger ->
    ``checkruns.start`` -> standby -> the dispatching column write (reopen for
    ``done``, promote for ``todo``, unblock for blocked/scheduled,
    reopen-review for review). Assignment refuses an existing claim before
    any brief or dispatch state changes. For cards needing a column transition,
    the new brief, ledger, check and standby all exist before that transition.
    """
    repo = entity.repo
    number = entity.number
    head_sha = (data.get("head") or {}).get("sha") or entity.last_head_sha
    previous_round = _current_round(ctx, repo, number)
    previous_round_sha = _round_sha(ctx, entity)

    title = _title_for(number, data, round_no)
    body = build_brief(
        ctx,
        repo,
        number,
        data,
        round_no=round_no,
        previous_sha=_verdict_sha(ctx, entity),
    )
    try:
        ctx.kanban.assign(entity.card_id, "reviewer", board=board, repo=repo)
    except KanbanError as exc:
        if _in_flight_error(exc):
            # A pre-existing claim (the card read said "not running", the
            # claim lock says otherwise). The brief and dispatch state are
            # untouched; report in-flight so the timer stays armed.
            raise CardInFlight(str(exc)) from exc
        raise
    ctx.kanban.edit_card(
        entity.card_id, board=board, title=title, body=body, repo=repo
    )

    _set_round(ctx, repo, number, round_no)
    _set_round_sha(ctx, repo, number, head_sha)
    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        last_reviewed_sha=head_sha,
        review_due_at=None,
        status="review_requested",
    )
    _clear_superseded(ctx, repo, number)

    checkruns.start(
        ctx, repo, number, head_sha, round_no, card_id=entity.card_id
    )
    pr_comment.upsert_standby(
        ctx,
        repo,
        number,
        pr_comment.render_pending(round_no, head_sha),
        round_no=round_no,
        sha=head_sha,
    )

    try:
        if status == "done":
            # H2: the installed CLI can recover a done card (done -> ready, or
            # todo while a parent is open) without losing the card id or
            # assignee. Done last, so the card was not claimable before its
            # dispatch state existed.
            reason = "PR %s#%s head %s needs a re-review (gh-sync)" % (
                repo,
                number,
                (head_sha or "")[:12] or "?",
            )
            ctx.kanban.reopen(
                entity.card_id, board=board, repo=repo, reason=reason
            )
            # Re-read the landing column: `reopen` rests in ready unless an
            # open parent parked it in todo.
            status = _card_status(ctx, entity.card_id, board) or "ready"
        if status == "todo":
            _kanban_verb(ctx, board, "promote", entity.card_id, repo=repo)
        elif status in ("blocked", "scheduled"):
            ctx.kanban.unblock(entity.card_id, board=board, repo=repo)
        elif status == "review":
            _kanban_verb(ctx, board, "reopen-review", entity.card_id, repo=repo)
    except KanbanError:
        # The check already exists but the card never became dispatchable.
        # Cancel it, mark the standby failed and undo the ledger/entity so the
        # next tick retries instead of leaving a queued review with no worker.
        if head_sha:
            checkruns.conclude_cancelled(
                ctx,
                repo,
                number,
                "card could not be made dispatchable (gh-sync)",
                expected_sha=head_sha,
            )
        pr_comment.finalize(
            ctx,
            repo,
            number,
            pr_comment.failure_text(
                ctx, repo, number, "card could not be made dispatchable (gh-sync)"
            ),
            round_no=round_no,
            sha=head_sha,
        )
        _set_round(ctx, repo, number, previous_round)
        _set_round_sha(ctx, repo, number, previous_round_sha or "")
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            last_reviewed_sha=entity.last_reviewed_sha,
            review_due_at=entity.review_due_at,
            status=entity.status,
        )
        if status == "done":
            return _terminal_reopen_unsupported(ctx, entity, data, board)
        raise
    return {"action": "reopened", "card_id": entity.card_id}


def _due_terminal(ctx, entity, pr, board, now) -> dict:
    """A due review whose PR merged or closed while the timer was armed.

    Only the decision lives here; the writes go through the same
    ``_close_pr_disposition`` the event path uses, so an already-terminal card
    is a no-op and a refused card call can never skip the entity row.
    """
    repo, number = entity.repo, entity.number
    card_id = entity.card_id
    status = _card_status(ctx, card_id, board) if card_id else None
    if card_id and status is None:
        return _defer_due(ctx, entity, now)
    merged = pr.get("merged") is True
    _close_pr_disposition(
        ctx, repo, number, pr, card=card_id, board=board, entity=entity
    )
    return {"action": "merged" if merged else "closed", "card_id": card_id}


def _terminal_reopen_unsupported(ctx, entity, pr, board) -> dict:
    """A done/archived card could not be reopened automatically.

    That means there was no reopen verb, or the reopen call failed. Never mint
    a continuation card: keep the same card id, tell the operator (card comment
    + warning log) and leave the entity asking for a human.
    """
    repo = entity.repo
    number = entity.number
    sha = (pr.get("head") or {}).get("sha") or entity.last_head_sha or ""
    short_sha = sha[:12] or "?"

    ctx.logger.warning(
        "PR %s#%s head %s needs a re-review but card %s is terminal; "
        "the card could not be reopened automatically, so an operator "
        "must reopen it" % (repo, number, short_sha, entity.card_id),
        extra={"event": "prs.terminal_reopen_unsupported"},
    )

    if entity.card_id:
        try:
            ctx.kanban.comment(
                entity.card_id,
                "Head sha %s needs a re-review, but card %s is done/archived "
                "and could not be reopened automatically. An operator must "
                "reopen it before a new review can start."
                % (short_sha, entity.card_id),
                board=board,
                repo=repo,
            )
        except KanbanError as exc:
            ctx.logger.debug(
                "could not comment on terminal card %s: %s"
                % (entity.card_id, exc),
                extra={"event": "prs.terminal_comment_failed"},
            )

    ctx.state.upsert_entity(
        repo,
        "pr",
        number,
        status="re_review_needs_operator",
        review_due_at=None,
    )
    return {"action": "unsupported_reopen", "card_id": entity.card_id}


# -- close / reopen -------------------------------------------------------
def _review_card_round(card) -> int:
    match = REVIEW_CARD_ROUND_RE.search(str((card or {}).get("title") or ""))
    try:
        return int(match.group(1)) if match else 1
    except (TypeError, ValueError):
        return 1


def _find_review_card(ctx, board, repo, number) -> Optional[str]:
    """Find the review card for *number* when the state row is missing.

    Active cards only; a blocked card is a human gate and is left alone. An
    unreadable board is ``None`` (never an exception).
    """
    try:
        cards = ctx.kanban.list(board)
    except Exception as exc:
        ctx.logger.debug(
            "could not list board %s for %s#%s: %s"
            % (board, repo, number, exc),
            extra={"event": "prs.closed_board_read_failed"},
        )
        return None

    matches = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        title = str(card.get("title") or "")
        match = REVIEW_CARD_TITLE_RE.match(title)
        if not match or int(match.group(1)) != int(number):
            continue
        status = str(card.get("status") or "")
        if status == "blocked":
            ctx.logger.warning(
                "review card %s for %s#%s is blocked; leaving it to a human"
                % (card.get("id"), repo, number),
                extra={"event": "prs.closed_card_blocked"},
            )
            continue
        if status in ("done", "archived"):
            continue
        matches.append(card)

    if not matches:
        return None

    if len(matches) > 1:
        preferred = [
            card
            for card in matches
            if repo and repo in str(card.get("body") or "")
        ]
        if preferred:
            matches = preferred

    if len(matches) > 1:
        ids = ", ".join(str(card.get("id")) for card in matches)
        ctx.logger.warning(
            "multiple review cards for %s#%s (%s); taking the newest round"
            % (repo, number, ids),
            extra={"event": "prs.closed_multiple_cards"},
        )
        matches.sort(key=_review_card_round, reverse=True)

    card_id = matches[0].get("id")
    return str(card_id) if card_id else None


def _terminal_refusal(exc) -> bool:
    """True when the card is already terminal and the CLI refuses the call."""
    detail = (getattr(exc, "stderr", "") or str(exc) or "").lower()
    return "cannot complete" in detail or "cannot archive" in detail


def _card_not_found(exc) -> bool:
    """True only when the CLI definitively says the card does not exist.

    Only ``show`` gives this answer unambiguously; the close verbs also say
    "unknown id" for a card that is merely already terminal, so they must not
    be classified here. Transient failures (locks, timeouts, missing words,
    auth errors) stay transient.

    The real CLI answers a missing card with ``no such task: <id>``
    (``hermes_cli/kanban.py:505``) and a missing ``--board`` with
    ``kanban: board '<slug>' does not exist. ...`` (``hermes_cli/kanban.py:175``).
    """
    detail = (getattr(exc, "stderr", "") or str(exc) or "").lower()
    if "no such task" in detail:
        return True
    if re.search(r"\bboard '[^']*' does not exist\b", detail):
        return True
    return re.search(r"\btask\b[^\n]*\bnot found\b", detail) is not None


def _guarded_close_op(
    ctx, action, card, fn, *, repo=None, number=None
) -> bool:
    """Run one card step; a failure is one warning and never escapes."""
    try:
        fn()
        return True
    except Exception as exc:
        if _terminal_refusal(exc):
            ctx.logger.warning(
                "card %s for %s#%s is already terminal; cannot %s it"
                % (card, repo, number, action),
                extra={"event": "prs.close_card_already_terminal"},
            )
            return False
        detail = getattr(exc, "stderr", "") or str(exc)
        ctx.logger.warning(
            "could not %s card %s for %s#%s: %s"
            % (action, card, repo, number, str(detail).strip()[:500]),
            extra={"event": "prs.close_step_failed"},
        )
        return False


def _force_complete_or_fallback(
    ctx, card, board, repo, *, number, summary
) -> bool:
    """Force-complete a card; on refusal fall back to reclaim/complete/archive.

    True on force-complete success or a terminal refusal, True as soon as one
    fallback step succeeds, False when every step failed.
    """
    try:
        ctx.kanban.complete(
            card, board=board, summary=summary, repo=repo, force=True
        )
        return True
    except KanbanError as exc:
        if _terminal_refusal(exc):
            ctx.logger.warning(
                "card %s for %s#%s is already terminal; not completing it"
                % (card, repo, number),
                extra={"event": "prs.close_card_already_terminal"},
            )
            return True
        ctx.logger.warning(
            "could not force-complete card %s for %s#%s: %s"
            % (
                card,
                repo,
                number,
                (getattr(exc, "stderr", "") or str(exc)).strip()[:500],
            ),
            extra={"event": "prs.close_complete_failed"},
        )

    steps = (
        (
            "reclaim",
            lambda: ctx.kanban.reclaim(
                card, board=board, repo=repo, reason=summary
            ),
        ),
        (
            "complete",
            lambda: ctx.kanban.complete(
                card, board=board, summary=summary, repo=repo
            ),
        ),
        (
            "archive",
            lambda: ctx.kanban.archive(card, board=board, repo=repo),
        ),
    )
    for name, fn in steps:
        if _guarded_close_op(ctx, name, card, fn, repo=repo, number=number):
            return True
    return False


def _close_card_for_pr(
    ctx, board, repo, number, card, pr, *, merged, sha
) -> bool:
    """End the review card's life for a closed PR; return whether it is disposed.

    Never raises. A blocked card is disposed by design: it is a human gate and
    the closed-PR sweep already skips blocked cards, so it is left untouched
    for a human rather than retried forever.
    """
    status, gone = _card_status_ex(ctx, card, board)
    if gone:
        ctx.logger.warning(
            "review card %s for %s#%s no longer exists; nothing left to close"
            % (card, repo, number),
            extra={"event": "prs.close_card_vanished"},
        )
        return True
    short_sha = str(sha or "")

    if merged:
        if status in ("done", "archived"):
            return True
        return _force_complete_or_fallback(
            ctx,
            card,
            board,
            repo,
            number=number,
            summary="PR #%s merged (%s)" % (number, short_sha),
        )

    if status == "archived":
        # Already dispositioned (a repeated close or the reconcile sweep):
        # do not re-comment or re-archive every pass.
        return True

    login = (pr.get("user") or {}).get("login") or "unknown"
    reason = pr.get("state_reason") or "closed"
    text = (
        "PR #%s closed without merge — closing review card.\n"
        "Closed by @%s; reason: %s." % (number, login, reason)
    )
    _guarded_close_op(
        ctx,
        "comment on",
        card,
        lambda: ctx.kanban.comment(card, text, board=board, repo=repo),
        repo=repo,
        number=number,
    )

    if status == "blocked":
        ctx.logger.warning(
            "review card %s for %s#%s is blocked; leaving it to a human"
            % (card, repo, number),
            extra={"event": "prs.closed_card_blocked"},
        )
        return True

    complete_ok = status in ("done", "archived")
    if not complete_ok:
        complete_ok = _force_complete_or_fallback(
            ctx,
            card,
            board,
            repo,
            number=number,
            summary="PR #%s closed without merge (%s)" % (number, short_sha),
        )

    archive_ok = _guarded_close_op(
        ctx,
        "archive",
        card,
        lambda: ctx.kanban.archive(card, board=board, repo=repo),
        repo=repo,
        number=number,
    )
    return complete_ok or archive_ok


def _close_pr_disposition(
    ctx, repo, number, pr, *, card, board, entity=None
) -> bool:
    """Checks first, then the card, then the entity row. Every step guarded.

    Returns True only when the review card really ended up disposed; an
    undisposed card keeps the entity non-terminal so the sweep retries.
    """
    merged = pr.get("merged") is True
    sha = (
        (pr.get("head") or {}).get("sha")
        or (entity.last_head_sha if entity is not None else "")
        or ""
    )

    try:
        checkruns.conclude_pr_closed(
            ctx,
            repo,
            number,
            reason="PR %s#%s %s"
            % (repo, number, "merged" if merged else "closed"),
            expected_sha=sha or None,
            merged=merged,
        )
    except Exception as exc:
        ctx.logger.warning(
            "could not conclude the check for %s#%s: %s"
            % (repo, number, exc),
            extra={"event": "prs.close_check_failed"},
        )

    disposed = True
    if card:
        try:
            disposed = _close_card_for_pr(
                ctx,
                board,
                repo,
                number,
                card,
                pr,
                merged=merged,
                sha=sha,
            )
        except Exception as exc:
            disposed = False
            ctx.logger.warning(
                "could not close card %s for %s#%s: %s"
                % (card, repo, number, exc),
                extra={"event": "prs.close_card_failed"},
            )

    try:
        ci_hold.forget(ctx, repo, number)  # a CI hold has nothing to finish
        if disposed:
            ctx.state.upsert_entity(
                repo,
                "pr",
                number,
                status="merged" if merged else "closed",
                review_due_at=None,
            )
        else:
            ctx.logger.warning(
                "card %s for %s#%s was not disposed; keeping the entity "
                "non-terminal so the sweep retries"
                % (card, repo, number),
                extra={"event": "prs.close_not_disposed"},
            )
            ctx.state.upsert_entity(repo, "pr", number, review_due_at=None)
    except Exception as exc:
        ctx.logger.warning(
            "could not record the close of %s#%s: %s" % (repo, number, exc),
            extra={"event": "prs.close_state_failed"},
        )

    return disposed


def _on_closed(ctx, repo, number, pr) -> None:
    """A closed PR ends its review card and its check run; never raises."""
    try:
        board = ctx.config.board_for(repo) or ctx.config.unmapped_repo.board
        entity = None
        try:
            entity = ctx.state.get_entity(repo, "pr", number)
        except Exception as exc:
            ctx.logger.warning(
                "could not read state for %s#%s: %s" % (repo, number, exc),
                extra={"event": "prs.close_state_failed"},
            )

        if entity is not None and entity.board:
            board = entity.board
        card = entity.card_id if entity is not None else None

        if not card:
            card = _find_review_card(ctx, board, repo, number)
            if card:
                try:
                    ctx.state.set_card(repo, "pr", number, card, board)
                    entity = (
                        ctx.state.get_entity(repo, "pr", number) or entity
                    )
                except Exception as exc:
                    ctx.logger.warning(
                        "could not adopt card %s for %s#%s: %s"
                        % (card, repo, number, exc),
                        extra={"event": "prs.closed_adopt_failed"},
                    )
                ctx.logger.warning(
                    "PR %s#%s closed with no state row; adopted review card "
                    "%s on board %s" % (repo, number, card, board),
                    extra={"event": "prs.closed_adopted_card"},
                )
            elif entity is not None and entity.status == "skipped":
                ctx.logger.debug(
                    "PR %s#%s closed with no review card: its review was "
                    "skipped by the author" % (repo, number),
                    extra={"event": "prs.closed_without_card"},
                )
            else:
                ctx.logger.warning(
                    "PR %s#%s closed but no review card was found on board %s"
                    % (repo, number, board),
                    extra={"event": "prs.closed_without_card"},
                )

        _close_pr_disposition(
            ctx, repo, number, pr, card=card, board=board, entity=entity
        )
    except Exception:
        ctx.logger.exception(
            "closing %s#%s failed" % (repo, number),
            extra={"event": "prs.close_failed"},
        )


def _on_reopened(ctx, repo, number, pr) -> None:
    entity = ctx.state.get_entity(repo, "pr", number)
    if entity is None:
        reason = skip_review_reason(ctx, repo, number, pr)
        if reason:
            _mark_skipped(ctx, repo, number, pr, reason)
            return
        if not _ci_hold_defers(ctx, repo, number, pr):
            _ensure_card(ctx, repo, number, pr)
        return

    sha = (pr.get("head") or {}).get("sha")
    if sha and sha != entity.last_head_sha:
        ctx.state.upsert_entity(repo, "pr", number, last_head_sha=sha)
        entity = ctx.state.get_entity(repo, "pr", number)

    if not _ci_hold_defers(ctx, repo, number, pr):
        _next_review_round(ctx, entity, utcnow(), pr=pr)


# -- brief rendering ------------------------------------------------------
def _pr_label_names(pr) -> Optional[list]:
    if "labels" not in pr:
        return None
    raw = pr.get("labels") or []
    if isinstance(raw, str):
        raw = [raw]
    names = []
    for label in raw:
        if isinstance(label, str):
            names.append(label)
        elif isinstance(label, dict):
            name = label.get("name")
            if name:
                names.append(str(name))
    return names


def _labels_section_lines(ctx, repo, number, state, pr_labels=None) -> list:
    if state not in ("open", "draft"):
        return [
            "## Labels",
            "Do not apply any label: this PR is %s. Labels are only applied "
            "while a PR is open or draft." % state,
            "",
        ]

    if ctx.config.source_path:
        config_path = str(
            Path(ctx.config.source_path).expanduser().resolve()
        )
    else:
        config_path = str(default_config_path())

    area_values = [
        str(value).strip()
        for value in ctx.config.areas_for(repo)
        if str(value).strip()
    ]
    if area_values:
        area_line = (
            "area: allowed values for this repo: %s"
            % ", ".join(area_values)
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
    helper = label_helper_command(ctx.config.label_helper_python)
    if pr_labels is None:
        current_labels = "unknown — read them via the PR API"
    elif pr_labels:
        current_labels = ", ".join(pr_labels)
    else:
        current_labels = "none"
    return [
        "## Labels",
        "Current PR labels: %s" % current_labels,
        "Read the PR's current labels first (they are listed in this brief / "
        "via the PR API). If it already has a `type:` or `priority:` label, "
        "keep it and do not add a second one.",
        "Apply labels to the PR itself with the same fenced helper the "
        "triager uses. It creates any missing type:/priority: or allowed "
        "area: label itself; allowed prefixes are type:, area:, priority:.",
        "Pick exactly one type: label and exactly one priority: label, plus "
        "0-2 area: labels when they fit the diff.",
        "The type: values are %s;" % type_values,
        "the priority: values are %s." % priority_values,
        area_line,
        "Labels are additive: keep every label already on the PR and only "
        "add yours. Never remove, rename or edit a label, never use "
        "status:*, and never invent a label outside the allowed set.",
        "   %s --config %s label %s %s <label> [<label> ...]"
        % (helper, config_path, repo, number),
        "If the helper refuses a label, quote its stdout line verbatim in "
        "the report; do not diagnose the interpreter or the toolchain.",
        "Never force a refused label. Record what the helper reported in "
        "the optional `labels` object of the review JSON (`applied`, "
        "`created`, `refused`).",
        "",
    ]


def build_brief(ctx, repo, number, pr, *, round_no=1, previous_sha=None) -> str:
    full_name = "%s/%s" % (ctx.config.org, repo)
    title = _pr_title(pr)
    user = pr.get("user") or {}
    base = pr.get("base") or {}
    head = pr.get("head") or {}
    board = ctx.config.board_for(repo) or ctx.config.unmapped_repo.board

    if pr.get("merged") is True:
        state = "merged"
    elif pr.get("state") == "closed":
        state = "closed"
    elif pr.get("draft") is True:
        state = "draft"
    else:
        state = "open"

    state_line = "%s · Round %s" % (state, round_no)
    if previous_sha:
        state_line += " · previous reviewed sha %s -> this head %s" % (
            str(previous_sha)[:12],
            str(head.get("sha") or "")[:12],
        )

    guide = _read_guide(ctx, repo)
    if guide is None:
        guide_block = "no guide yet — generic review (note this in the report)"
    else:
        guide_block = "```text\n%s\n```" % guide.rstrip("\n")

    sha = head.get("sha") or ""
    ci = ci_summary(ctx, full_name, sha)
    note = ci_hold.brief_note(ctx, repo, pr)
    if note:
        ci += "\n" + note
    source_ref = source_card_ref(
        "%s %s" % (head.get("ref") or "", pr.get("body") or "")
    )
    post_invocation = (
        "hermes gh-sync post-review %s %s --report-file "
        ".dispatch/<repo>-<number>-review.json" % (repo, number)
    )
    if source_ref:
        post_invocation += " --source-card %s" % source_ref
        post_note = (
            "   (the verdict comment lands on that source card; it exits 3 "
            "when the card cannot be found on the kanban root — that means "
            "this shell is pointed at a profile home, so use the shared root "
            "or `--allow-missing-source-card`)"
        )
    else:
        post_note = (
            "   (it exits 3 when `--source-card` cannot be found on the "
            "kanban root — that means this shell is pointed at a profile "
            "home, so use the shared root or `--allow-missing-source-card`)"
        )

    checkout = ctx.config.checkout_for(repo)
    workspace_lines = ["## Workspace"]
    if checkout is not None:
        workspace_lines += [
            "cd %s" % checkout,
            "git fetch origin pull/%s/head" % (number,),
            "git worktree add --detach ~/projects/ghks-review-%s-%s FETCH_HEAD"
            % (repo, number),
            "# review inside ~/projects/ghks-review-%s-%s" % (repo, number),
            "git worktree remove --force ~/projects/ghks-review-%s-%s"
            % (repo, number),
            "only the worktree you created; never touch other worktrees or "
            "the checkout itself",
        ]
    else:
        workspace_lines.append(
            "no local checkout configured for %s -> review the GitHub diff "
            "through the API and say so" % (repo,)
        )

    lines = [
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
        "## Severity — grade by real impact",
        "Rate each finding by what actually breaks in this repo as deployed, "
        "not by which stated invariant or PR promise it violates.",
        "- Major or Critical needs a reachable path to a wrong merge, lost or "
        "corrupted data, a security exposure, or a broken core workflow.",
        "- First check what already contains the harm: the repo's required "
        "checks and rulesets, defaults and feature flags (off by default = "
        "opt-in), and fail-safe paths. If another control blocks it, or the "
        "worst case is wasted work, an early or duplicate review, or noise, "
        "it is Minor at most.",
        "- For races, say how wide the window is.",
        "- Each Major or Critical `detail` states \"worst case: …; contained "
        "by: …\".",
        "",
    ]
    lines += _labels_section_lines(
        ctx, repo, number, state, _pr_label_names(pr)
    )
    lines += [
        "## Verdict (pick one)",
        " / ".join(VERDICTS),
        "",
        "## Report (structured — the renderer rejects prose)",
        "Write `.dispatch/<repo>-<number>-review.json` with exactly these keys",
        "(`findings` may be empty; a finding with no `diff` is fine, but a "
        "`diff` that has no",
        "`-`/`+` line is rejected; `labels` is optional):",
        "",
        "```json",
        REPORT_SCHEMA_EXAMPLE,
        "```",
        "",
        "Optional `labels` object, built from the helper's stdout lines (the "
        "helper prints text lines, not JSON): `{\"applied\": [<names on the "
        "applied line>], \"created\": [...], \"refused\": [\"<refused line "
        "verbatim>\"]}` — omit it when the label step did not run.",
        "`applied` is the list of names on the `%s#%s: applied <names>` "
        "line; `created` the names from the `created <name>` lines; "
        "`refused` entries are whole `refused …` stdout lines, verbatim."
        % (repo, number),
        "",
        "Then:",
        "1. `%s`" % post_invocation,
        post_note,
        "2. the same report as a comment on this card",
        "3. run `hermes gh-sync ping-review <repo> <n> --verdict <verdict> "
        "--one-line <one-line>` (it renders the #dev ping — never hand-write "
        "one; `#dev` resolves from the main home's `channel_directory.json`)",
        "",
    ]
    lines += workspace_lines
    lines.append("")
    return "\n".join(lines)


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


PARKED_SOURCE_STATUSES = frozenset({"triage", "todo", "blocked", "scheduled"})


def _source_card_status(ctx, ref, board) -> Optional[str]:
    """The source card's status, or None when it cannot be read (then link as before)."""
    try:
        data = ctx.kanban.show(ref, board=board)
    except Exception:
        return None
    task = data.get("task") if isinstance(data, dict) else None
    status = (task or data or {}).get("status") if isinstance(task or data, dict) else None
    return str(status) if status else None


def link_review_to_source(
    ctx, repo, review_card_id, review_board, ref, number=None
) -> Optional[dict]:
    hit = find_source_card(ctx, ref)
    if not hit:
        return None
    source_ref, source_board = hit
    same_board = source_board == review_board

    if same_board:
        parked = _source_card_status(ctx, source_ref, source_board)
        if parked in PARKED_SOURCE_STATUSES:
            # A hard parent link holds the review card in todo until the source
            # card is done. A parked card (triage, todo, blocked, scheduled) is
            # not being worked, so the review would never start while its PR
            # sits open. Name it on the source card instead of gating on it.
            try:
                ctx.kanban.comment(
                    source_ref,
                    "Review card %s for %s#%s is not linked as a child: this "
                    "card is %s, so a link would hold the review until it is "
                    "done"
                    % (review_card_id, repo, number, parked),
                    board=source_board,
                    repo=repo,
                )
            except KanbanError as exc:
                ctx.logger.debug(
                    "could not comment on parked source %s: %s"
                    % (source_ref, exc),
                    extra={"event": "prs.link_failed"},
                )
            ctx.logger.warning(
                "source card %s is %s: review card %s not linked"
                % (source_ref, parked, review_card_id),
                extra={"event": "prs.source_card_parked"},
            )
            ctx.state.meta_set(
                "pr_source_card:%s!%s" % (repo, number), source_ref
            )
            return {
                "linked": False,
                "source_card": source_ref,
                "source_board": source_board,
                "review_board": review_board,
                "reason": "source_not_running",
            }
        try:
            ctx.kanban.link(
                source_ref, review_card_id, board=source_board, repo=repo
            )
        except KanbanError as exc:
            ctx.logger.debug(
                "could not link review card to %s: %s" % (source_ref, exc),
                extra={"event": "prs.link_failed"},
            )
    else:
        # `hermes kanban link` is board-scoped; H3's `link-ref` expresses a
        # cross-board reference. Use it when the installed CLI has it, and
        # never claim a link exists when it does not.
        target = "%s:%s" % (review_board, review_card_id)
        note = "gh-sync review card for %s#%s" % (repo, number)
        linked = False
        if ctx.caps().link_ref:
            try:
                ctx.kanban.link_ref(
                    source_ref,
                    target,
                    board=source_board,
                    repo=repo,
                    note=note,
                )
                linked = True
            except KanbanError as exc:
                # H3 rejects a duplicate reference with
                # "<task> already references <board>:<task>" (rc != 0). That is
                # the desired end state, not a failure: the reference is there.
                if "already references" in getattr(exc, "stderr", ""):
                    linked = True
                    ctx.logger.debug(
                        "link-ref %s -> %s already present"
                        % (source_ref, target),
                        extra={"event": "prs.link_ref_already_present"},
                    )
                else:
                    ctx.logger.debug(
                        "could not link-ref %s -> %s: %s"
                        % (source_ref, target, exc),
                        extra={"event": "prs.link_ref_failed"},
                    )

        # Always leave a human-readable breadcrumb naming both ids, whether or
        # not the structured reference landed.
        try:
            ctx.kanban.comment(
                source_ref,
                "Source card %s: review card %s for %s#%s lives on board %s"
                % (
                    source_ref,
                    review_card_id,
                    repo,
                    number,
                    review_board,
                ),
                board=source_board,
                repo=repo,
            )
        except KanbanError as exc:
            ctx.logger.debug(
                "could not comment cross-board link on %s: %s"
                % (source_ref, exc),
                extra={"event": "prs.link_failed"},
            )

        if linked:
            ctx.state.meta_set(
                "pr_source_link:%s!%s" % (repo, number),
                json.dumps(
                    {
                        "linked": True,
                        "mode": "link_ref",
                        "source_card": source_ref,
                        "source_board": source_board,
                        "review_board": review_board,
                    },
                    sort_keys=True,
                ),
            )
        else:
            ctx.logger.warning(
                "source card %s (board %s) cannot be linked to review card %s "
                "(board %s): no usable cross-board reference primitive"
                % (source_ref, source_board, review_card_id, review_board),
                extra={"event": "prs.cross_board_link_unsupported"},
            )
            ctx.state.meta_set(
                "pr_source_link_unsupported:%s!%s" % (repo, number),
                json.dumps(
                    {
                        "linked": False,
                        "source_card": source_ref,
                        "source_board": source_board,
                        "review_board": review_board,
                    },
                    sort_keys=True,
                ),
            )

    ctx.state.meta_set(
        "pr_source_card:%s!%s" % (repo, number), source_ref
    )

    if same_board:
        return {
            "linked": True,
            "source_card": source_ref,
            "source_board": source_board,
            "review_board": review_board,
            "reason": "linked",
        }
    return {
        "linked": linked,
        "source_card": source_ref,
        "source_board": source_board,
        "review_board": review_board,
        "reason": (
            "cross_board_ref_linked"
            if linked
            else "cross_board_link_unsupported"
        ),
    }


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
        argv,
        scrubbed_env(
            ctx.kanban.home,
            ctx.kanban.env,
            shared_home=ctx.kanban.shared_home,
        ),
    )
    rc = getattr(proc, "returncode", 0)
    if rc != 0:
        raise KanbanError(argv, rc, getattr(proc, "stderr", "") or "")
    return getattr(proc, "stdout", "") or ""


# -- small helpers --------------------------------------------------------
def _card_status_ex(ctx, card_id, board):
    """Read one card's status and whether the CLI says it does not exist.

    ``(None, False)`` means "could not read it"; ``(None, True)`` means the
    card is definitively gone and there is nothing left to close.
    """
    if not card_id:
        return None, False
    try:
        shown = ctx.kanban.show(card_id, board=board)
        return ((shown or {}).get("task") or {}).get("status"), False
    except KanbanError as exc:
        return None, _card_not_found(exc)
    except Exception as exc:  # an unreadable board must not kill the event
        ctx.logger.debug(
            "could not read card %s: %s" % (card_id, exc),
            extra={"event": "prs.card_read_failed"},
        )
        return None, False


def _card_state(ctx, card_id, board):
    """Read a card's status and whether any run is live, in one ``show`` call.

    ``in_flight`` is true when the CLI lists a run whose status is
    ``running``, even if the card's own status has already moved on. A card
    that cannot be read yields ``(None, False)``, exactly like
    :func:`_card_status`.
    """
    if not card_id:
        return None, False
    try:
        shown = ctx.kanban.show(card_id, board=board)
    except KanbanError:
        return None, False
    except Exception as exc:
        ctx.logger.debug(
            "could not read card %s: %s" % (card_id, exc),
            extra={"event": "prs.card_read_failed"},
        )
        return None, False

    shown = shown if isinstance(shown, dict) else {}
    task = shown.get("task")
    status = task.get("status") if isinstance(task, dict) else None
    runs = shown.get("runs")
    in_flight = any(
        isinstance(run, dict)
        and str(run.get("status") or "").strip().lower() == "running"
        for run in (runs if isinstance(runs, list) else [])
    )
    return status, in_flight


def _in_flight_error(exc) -> bool:
    """True for the installed CLI's real ``assign`` refusal of a claimed card.

    ``assign_task`` raises ``cannot reassign <id>: currently running
    (claimed). Wait for completion or reclaim the stale lock first.`` No other
    verb (in particular ``reclaim``) prints this wording.
    """
    return "currently running (claimed)" in str(exc).lower()


def _in_flight_outcome(ctx, entity) -> dict:
    ctx.logger.debug(
        "review card %s for %s#%s is in flight; not dispatching"
        % (entity.card_id, entity.repo, entity.number),
        extra={"event": "prs.card_in_flight"},
    )
    return {"action": "in_flight", "card_id": entity.card_id}


def _card_status(ctx, card_id, board) -> Optional[str]:
    """Read one card's status. ``None`` means "could not read it"."""
    status, _gone = _card_status_ex(ctx, card_id, board)
    return status


def _pr_title(pr) -> str:
    return (pr.get("title") or "PR #%s" % (pr.get("number") or "?")).strip()


def _title_for(number, pr, round_no) -> str:
    return "Review PR #%s — %s (round %s)" % (
        number,
        _pr_title(pr),
        round_no,
    )


def _fetch_pr(ctx, repo, number) -> Optional[dict]:
    """Read a PR. ``None`` means "could not read it" (never "still open")."""
    if ctx.gh is None:
        return None
    full_name = "%s/%s" % (ctx.config.org, repo)
    try:
        resp = ctx.gh.get(
            "/repos/%s/pulls/%s" % (full_name, int(number))
        )
        data = resp.json() or {}
        return data if isinstance(data, dict) else None
    except Exception as exc:
        ctx.logger.debug(
            "could not read PR %s#%s: %s" % (repo, number, exc),
            extra={"event": "prs.pr_read_failed"},
        )
        return None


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


def _round_sha_key(repo, number) -> str:
    return "pr_round_sha:%s!%s" % (repo, number)


def _verdict_key(repo, number) -> str:
    return "pr_verdict_sha:%s!%s" % (repo, number)


def _superseded_key(repo, number) -> str:
    return "pr_superseded:%s!%s" % (repo, number)


def _paused_key(repo, number) -> str:
    return "pr_paused:%s!%s" % (repo, number)


def _force_key(repo, number) -> str:
    return "pr_force:%s!%s" % (repo, number)


def _meta_text(ctx, key) -> Optional[str]:
    try:
        value = ctx.state.meta_get(key)
    except Exception:
        return None
    return str(value) if value else None


def _round_sha(ctx, entity) -> Optional[str]:
    """The sha the in-flight round was started for."""
    return _meta_text(
        ctx, _round_sha_key(entity.repo, entity.number)
    ) or entity.last_reviewed_sha


def _verdict_sha(ctx, entity) -> Optional[str]:
    """The sha the last successfully posted verdict was for."""
    return _meta_text(ctx, _verdict_key(entity.repo, entity.number))


def _superseded(ctx, entity) -> Optional[dict]:
    """The supersede marker, decoded, or ``None`` when none is armed."""
    raw = _meta_text(ctx, _superseded_key(entity.repo, entity.number))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clear_superseded(ctx, repo, number) -> None:
    try:
        ctx.state.conn.execute(
            "DELETE FROM meta WHERE key=?", (_superseded_key(repo, number),)
        )
    except Exception as exc:
        ctx.logger.debug(
            "could not clear superseded marker for %s#%s: %s"
            % (repo, number, exc),
            extra={"event": "prs.superseded_marker_failed"},
        )


def _force(ctx, entity) -> Optional[dict]:
    """The manual-arm marker, decoded; a corrupt value is tolerated."""
    raw = _meta_text(ctx, _force_key(entity.repo, entity.number))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clear_force(ctx, repo, number) -> None:
    try:
        ctx.state.conn.execute(
            "DELETE FROM meta WHERE key=?", (_force_key(repo, number),)
        )
    except Exception as exc:
        ctx.logger.debug(
            "could not clear the manual-arm marker for %s#%s: %s"
            % (repo, number, exc),
            extra={"event": "prs.force_marker_failed"},
        )


def _board_for(ctx, entity) -> str:
    return (
        entity.board
        or ctx.config.board_for(entity.repo)
        or ctx.config.unmapped_repo.board
    )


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


def _set_round_sha(ctx, repo, number, sha) -> None:
    try:
        ctx.state.meta_set(_round_sha_key(repo, number), sha or "")
    except Exception:
        pass


def handle_check_run(ctx, payload) -> None:
    """No-op: the due-review sweep now runs in the router tail.

    It stays registered so ``check_run`` events count as handled and reach the
    tail for every handled event (the sweep is not check-run-specific).
    """


# -- registration ---------------------------------------------------------
def register_handlers() -> None:
    router.register("pull_request", handle_pull_request)
    router.register("check_run", handle_check_run)
    router.register_tail(process_due_reviews)
    reconcile.register_reconciler("pr", reconcile_prs)


# -- ping-review CLI ------------------------------------------------------
def add_ping_parser(sub, globals_helper) -> None:
    parser = sub.add_parser(
        "ping-review", help="send a rendered #dev review ping"
    )
    globals_helper(parser, suppress=True)
    parser.add_argument("repo", help="repo short name (or org/name)")
    parser.add_argument("number", metavar="n", type=int, help="PR number")
    parser.add_argument("--verdict", required=True, metavar="X")
    parser.add_argument(
        "--one-line", dest="one_line", required=True, metavar="TEXT"
    )
    parser.add_argument("--title", default=None, metavar="TITLE")
    parser.add_argument("--url", default=None, metavar="URL")
    parser.add_argument("--card", default=None, metavar="t_xxxxxxxx")


def run_ping_review(args) -> int:
    try:
        verdict = notify_lines.normalize_verdict(
            getattr(args, "verdict", None)
        )
    except ValueError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2

    config = load_config(getattr(args, "config", None))
    config = with_overrides(
        config,
        dry_run=getattr(args, "dry_run", None),
        state_dir=getattr(args, "state_dir", None),
    )
    ctx = build_context(config)
    try:
        repo_arg = str(getattr(args, "repo", "") or "").strip().rstrip("/")
        short = repo_arg.split("/")[-1]
        full = repo_arg if "/" in repo_arg else "%s/%s" % (config.org, short)
        number = int(args.number)
        title = getattr(args, "title", None)
        url = getattr(args, "url", None)

        if not title or not url:
            if ctx.gh is None:
                print(
                    "gh-sync: --title and --url are required without a "
                    "GitHub client",
                    file=sys.stderr,
                )
                return 2
            try:
                response = ctx.gh.get(
                    "/repos/%s/pulls/%d" % (full, number)
                )
                data = response.json() or {}
            except Exception as exc:
                print(
                    "gh-sync: could not read PR %s#%d: %s"
                    % (full, number, exc),
                    file=sys.stderr,
                )
                return 2
            if not isinstance(data, dict):
                data = {}
            if not title:
                title = data.get("title")
            if not url:
                url = data.get("html_url")

        card_id = getattr(args, "card", None) or ctx.card_for(
            short, "pr", number
        )
        text = notify_lines.review_ping(
            full,
            number,
            title,
            verdict,
            getattr(args, "one_line", ""),
            url=url,
            card_id=card_id,
        )
        result = ctx.notify("dev", text, direct=True, repo=short)
        delivered = bool(result) and not ctx.dry_run
    except NotifyError as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {"delivered": False, "target": "#dev", "error": str(exc)},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        return 3
    except (GitHubError, TransportError, ValueError) as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    finally:
        ctx.close()

    payload = {"text": text, "delivered": delivered, "target": "#dev"}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        print(text)
    return 0
