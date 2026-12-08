"""Post a Hermes review to GitHub as a COMMENT review (C3).

Only ``event=COMMENT`` is allowed. The APPROVE / REQUEST_CHANGES path is
forbidden by design: the engine never decides a PR's fate. GitHub writes go
through ``ctx.gh.write`` so DRY_RUN records them instead of sending them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import yaml

from . import checkruns, plugins, pr_comment, render_review
from .auth import AuthConfigError, AuthError
from .config import load_config, with_overrides
from .context import build_context
from .gh import GitHubError
from .prs import find_source_card, source_card_ref
from .transport import TransportError

VERDICTS = render_review.VERDICTS
_INLINE_KEYS = {"path", "line", "body", "side"}

#: The profile that owns a diff-review card filed next to a review card.
SECURITY_ASSIGNEE = "security"
_FINISHED_STATUSES = ("done", "archived")
_TERMINAL_SECURITY_STATUSES = ("blocked", "failed", "crashed")
_VERDICT_SHA_KEY = "pr_verdict_sha:%s!%s"

DEFAULT_WAIT_TIMEOUT = 2700
DEFAULT_WAIT_INTERVAL = 30
WAIT_EXIT_CODES = {"done": 0, "blocked": 3, "timeout": 4, "unverified": 2}
WAIT_CONTRACT = (
    "wait-security makes no GitHub calls and writes no review state; it "
    "prints one JSON line. Exit 0 = every security parent finished/archived "
    "(or none); 3 = a parent blocked/failed/crashed; 4 = timeout slice (the "
    "budget was spent before a board read, or a board read hit its own "
    "timeout); 2 = the card, a parent, or the round record cannot be verified "
    "(a genuine verification failure / invalid dispatch identity). Run "
    "--timeout 540 under the terminal tool's timeout=600. One wall-clock "
    "budget covers startup and every board read: each read gets exactly the "
    "remaining seconds (no floor), and no read starts once the budget is "
    "spent. Retry exit 4 only while slices remain, at most 5 slices in "
    "total (~45 min), calling kanban_heartbeat between slices, and never "
    "post between slices; a call killed with no JSON counts as one timed-out "
    "slice (reduce the remaining budget by that slice). On the final code: "
    "0 -> fold the security findings in and post exactly once; 3 or 4 -> "
    'post exactly once with --allow-pending-security "<what happened>", '
    "saying the security review did not finish. Exit 2 = STOP and report; do "
    "not override and do not retry (it is distinct from a security-"
    "unverifiable/override case). One verdict total per round; never post "
    "twice. A security parent card must be filed with a title starting "
    "\"Security\" (the durable classifier is the assignee OR the title "
    "prefix; a reassigned card keeps the title)."
)
_MISSING = object()
_EXPLICIT_CARD_SOURCES = ("--card", "HERMES_KANBAN_TASK")


class _WaitDeadlineExceeded(Exception):
    """The wait's one wall-clock budget is spent; start no board read."""


def _short_error(exc) -> str:
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return text[:120]


class ReviewPostError(Exception):
    """A review cannot be posted (missing client, bad configuration)."""


class SourceCardMissing(Exception):
    """``--source-card`` was requested but does not exist on the kanban root."""

    def __init__(self, card_id, kanban_home) -> None:
        self.card_id = str(card_id)
        self.kanban_home = Path(kanban_home)
        super().__init__(
            "source card %s not found on kanban home %s"
            % (self.card_id, self.kanban_home)
        )


class SecurityReviewRefused(Exception):
    """A review post is refused before any GitHub or check-run write."""


class SecurityReviewPending(SecurityReviewRefused):
    """The review card still waits on an unfinished ``security`` parent card.

    Raised before any GitHub call: the round has no verdict yet, so a post now
    would be superseded by a second one once the security card finishes (two
    contradicting reviews on one head, and a check frozen on the first). The
    CLI turns this into exit ``4`` without concluding the check run.

    A parent that is ``blocked``/``failed``/``crashed`` will never wake the
    reviewer, so the message tells it to post once with the disclosed override
    instead of waiting again. A still-running parent gets the in-run
    ``wait-security`` command.
    """

    def __init__(self, target, card_id, card_source, security_card, status):
        self.target = str(target)
        self.card_id = str(card_id)
        self.card_source = str(card_source)
        self.security_card = str(security_card)
        self.status = str(status or "unknown")
        if self.status in _TERMINAL_SECURITY_STATUSES:
            advice = (
                "The security card will not finish; stop waiting. Post once "
                "with the disclosed override "
                '--allow-pending-security "<what happened>" so the review '
                "says the security review did not finish."
            )
        else:
            advice = (
                "Run `gh-sync wait-security %s`, fold its findings in, then "
                "post one verdict. Do not park the card again. Override with "
                '--allow-pending-security "<reason>" only when you must post '
                "before it finishes."
                % str(target).replace("#", " ", 1)
            )
        super().__init__(
            "not posting %s: review card %s%s still waits on security card %s "
            "(status %s). %s"
            % (
                self.target,
                self.card_id,
                " (from %s)" % self.card_source if self.card_source else "",
                self.security_card,
                self.status,
                advice,
            )
        )


class SecurityReviewUnverified(SecurityReviewRefused):
    """The board cannot prove there is no pending security parent.

    A missing/conflicting card id, unreadable card or parent, or malformed
    record is never clearance. The CLI turns this into the same no-write
    exit ``4`` as :class:`SecurityReviewPending`, and the only override is the
    disclosed ``--allow-pending-security`` reason.
    """

    def __init__(
        self,
        target,
        detail,
        *,
        card_id=None,
        security_card=None,
        card_source="",
    ):
        self.target = str(target)
        self.detail = str(detail)
        self.card_id = None if card_id is None else str(card_id)
        self.security_card = (
            None if security_card is None else str(security_card)
        )
        self.card_source = str(card_source)
        super().__init__(
            "not posting %s: cannot verify the security review state: %s. "
            'Posting requires --allow-pending-security "<reason>" stating '
            "what could not be verified."
            % (self.target, self.detail)
        )


class ReviewIdentityRefused(SecurityReviewUnverified):
    """The card/target identity is known-invalid, so no override can help.

    ``--allow-pending-security`` only covers an unavailable security/board
    read on an independently bound card (a canonical card from the round
    record, or an explicit card that was readable and named the PR before the
    failing read). An unresolved card, a card conflicting with the recorded
    round card, or a readable explicit card that does not name the PR is a
    dispatch-identity failure: posting it would bind the verdict to the wrong
    card, so it stays refused even with a stated reason.
    """

    def __init__(
        self,
        target,
        detail,
        *,
        card_id=None,
        security_card=None,
        card_source="",
    ):
        self.target = str(target)
        self.detail = str(detail)
        self.card_id = None if card_id is None else str(card_id)
        self.security_card = (
            None if security_card is None else str(security_card)
        )
        self.card_source = str(card_source)
        SecurityReviewRefused.__init__(
            self,
            "not posting %s: the review card identity cannot be verified: "
            "%s. This is not overridable by --allow-pending-security; fix "
            "the card binding or the round record and post again."
            % (self.target, self.detail),
        )


def normalize_verdict(raw) -> str:
    return render_review.normalize_verdict(raw)


def _load_report(path) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise render_review.ReviewReportError(
                "cannot parse report %s: %s" % (path, exc)
            ) from exc
    if not isinstance(data, dict):
        raise render_review.ReviewReportError(
            "report %s must contain a JSON/YAML object" % path
        )
    return data


def _short_repo(repo) -> str:
    return str(repo or "").strip().rstrip("/").split("/")[-1]


def _expected_sha(ctx, repo, number, record=None) -> Optional[str]:
    """The sha this review round was dispatched for.

    ``pr_round_sha`` is the dispatch ledger; the persisted check-run record is
    the fallback for a round dispatched before A3 (or by a hand-run review).
    """
    short = _short_repo(repo)
    try:
        raw = ctx.state.meta_get(
            "pr_round_sha:%s!%s" % (short, int(number))
        )
    except Exception:
        raw = None
    if raw:
        return str(raw)

    if record is None:
        record = checkruns.round_record(ctx, repo, number)
    if not isinstance(record, dict):
        return None
    sha = record.get("sha")
    return str(sha) if sha else None


_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def _full_head_sha(value) -> Optional[str]:
    """*value* as a lowercase full 40-hex sha, or ``None``.

    Only a string can be a sha: a JSON number (even 40 digits long) or any
    other type is malformed input, not a head commit.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _FULL_SHA_RE.fullmatch(text) else None


def _read_head_sha(ctx, full, number) -> Optional[str]:
    """The verified live PR head (full 40-hex), or None when unreadable."""
    try:
        response = ctx.gh.get(
            "/repos/%s/pulls/%d" % (full, int(number))
        )
        data = response.json() or {}
    except Exception as exc:
        ctx.logger.warning(
            "could not read PR %s#%d head before posting: %s"
            % (full, int(number), _short_error(exc)),
            extra={"event": "review_post.head_read_failed"},
        )
        return None

    head = data.get("head") if isinstance(data, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    full_sha = _full_head_sha(sha)
    if not full_sha:
        ctx.logger.warning(
            "PR %s#%d head is not a full 40-hex sha before posting: %r"
            % (full, int(number), sha),
            extra={"event": "review_post.head_read_failed"},
        )
        return None
    return full_sha


def normalize_inline(items) -> list:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError("inline comments must be a JSON list")

    normalized = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError("inline comment #%d must be an object" % index)
        unknown = set(item) - _INLINE_KEYS
        if unknown:
            raise ValueError(
                "inline comment #%d has unknown key(s): %s"
                % (index, ", ".join(sorted(unknown)))
            )
        path = item.get("path")
        line = item.get("line")
        text = item.get("body")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("inline comment #%d needs a non-empty path" % index)
        if isinstance(line, bool) or not isinstance(line, int):
            raise ValueError("inline comment #%d needs an integer line" % index)
        if not isinstance(text, str):
            raise ValueError("inline comment #%d needs a string body" % index)

        comment = {"path": path, "line": line, "body": text}
        if "side" in item:
            side = str(item["side"]).strip().upper()
            if side not in ("RIGHT", "LEFT"):
                raise ValueError(
                    "inline comment #%d side must be RIGHT or LEFT" % index
                )
            comment["side"] = side
        normalized.append(comment)
    return normalized


def _board_for(ctx, repo) -> str:
    """The Kanban board a repo's review cards live on."""
    short = _short_repo(repo)
    return (
        ctx.config.board_for(short)
        or getattr(getattr(ctx.config, "unmapped_repo", None), "board", None)
        or "default"
    )


def _canonical_card_id(record) -> Optional[str]:
    """The record's valid canonical review-card id, or ``None``.

    A readable record may carry ``card_id: null`` (the card could not be
    created or was never adopted). That is not clearance to use an arbitrary
    ``--card``/env card: the caller must bind the chosen card to the PR.
    """
    if not isinstance(record, dict):
        return None
    card = record.get("card_id")
    if isinstance(card, str) and card.strip():
        return card
    return None


def _resolve_review_card(
    ctx, repo, number, explicit=None, *, record=None, target=None
):
    """``(card_id, source)`` for the review card this post belongs to.

    Resolution order: ``--card``, then the worker's own ``HERMES_KANBAN_TASK``
    (a review card's run), then the persisted check-run record written when the
    round started. The chosen id must agree with the recorded round card when
    one exists; anything unresolved is :class:`SecurityReviewUnverified`.
    """
    if target is None:
        target = "%s#%d" % (
            _short_repo(repo) if "/" not in repo else repo,
            int(number),
        )
    if record is None:
        record = checkruns.round_record(ctx, repo, number)
    canonical = _canonical_card_id(record)

    explicit_id = str(explicit).strip() if explicit else ""
    env_id = str(os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if explicit_id:
        chosen, source = explicit_id, "--card"
    elif env_id:
        chosen, source = env_id, "HERMES_KANBAN_TASK"
    elif canonical:
        chosen, source = canonical, "check-run record"
    else:
        raise ReviewIdentityRefused(
            target,
            "the review card is unresolved: no --card, no "
            "$HERMES_KANBAN_TASK, and no card recorded for this round",
        )

    if canonical and chosen != canonical and source != "check-run record":
        raise ReviewIdentityRefused(
            target,
            "conflicting review cards: %s names %s but the round's "
            "check-run record names %s" % (source, chosen, canonical),
            card_id=chosen,
        )
    return chosen, source


def _read_review_card(ctx, card_id, board, target, *, timeout=None):
    """The review card's ``(parent ids, task)``; a bad shape refuses.

    The task record is returned from the same ``kanban show`` payload so the
    caller can bind the card to the PR without a second read.
    """
    try:
        shown = ctx.kanban.show(card_id, board=board, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise
    except Exception as exc:
        raise SecurityReviewUnverified(
            target,
            "review card %s could not be read: %s"
            % (card_id, _short_error(exc)),
            card_id=card_id,
        ) from exc
    if not isinstance(shown, dict):
        raise SecurityReviewUnverified(
            target,
            "review card %s returned a malformed payload" % card_id,
            card_id=card_id,
        )
    task = shown.get("task")
    if not isinstance(task, dict):
        raise SecurityReviewUnverified(
            target,
            "review card %s has no task record" % card_id,
            card_id=card_id,
        )
    if "parents" in shown:
        parents = shown["parents"]
    elif "parents" in task:
        parents = task["parents"]
    else:
        raise SecurityReviewUnverified(
            target,
            "review card %s has no parents list" % card_id,
            card_id=card_id,
        )
    if not isinstance(parents, list):
        raise SecurityReviewUnverified(
            target,
            "review card %s has a malformed parents list" % card_id,
            card_id=card_id,
        )
    ids = []
    for parent in parents:
        if not isinstance(parent, str) or not parent.strip():
            raise SecurityReviewUnverified(
                target,
                "review card %s has a malformed parent id %r"
                % (card_id, parent),
                card_id=card_id,
            )
        ids.append(parent)
    return ids, task


def _read_parent_card(ctx, parent_id, board, target, *, timeout=None):
    try:
        shown = ctx.kanban.show(parent_id, board=board, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise
    except Exception as exc:
        raise SecurityReviewUnverified(
            target,
            "parent card %s could not be read: %s"
            % (parent_id, _short_error(exc)),
            security_card=parent_id,
        ) from exc
    if not isinstance(shown, dict):
        raise SecurityReviewUnverified(
            target,
            "parent card %s returned a malformed record" % parent_id,
            security_card=parent_id,
        )
    task = shown.get("task")
    if not isinstance(task, dict):
        raise SecurityReviewUnverified(
            target,
            "parent card %s has no task record" % parent_id,
            security_card=parent_id,
        )
    return task


def _classify_parent(target, parent_id, task):
    """The security-parent entry for *task*, or ``None`` when it is not one.

    Unknown or unclassifiable state raises :class:`SecurityReviewUnverified`:
    a parent whose ``assignee``/``title`` is missing or unreadable cannot be
    proven non-security, so it is never silently skipped.
    """
    assignee = task.get("assignee", _MISSING)
    title = task.get("title", _MISSING)
    for name, value in (("assignee", assignee), ("title", title)):
        if value is _MISSING:
            raise SecurityReviewUnverified(
                target,
                "parent card %s has no %s, so it cannot be classified"
                % (parent_id, name),
                security_card=parent_id,
            )
        if value is not None and not isinstance(value, str):
            raise SecurityReviewUnverified(
                target,
                "parent card %s has an unreadable %s (%s)"
                % (parent_id, name, type(value).__name__),
                security_card=parent_id,
            )
    assignee_text = (assignee or "").strip().lower()
    title_text = (title or "").strip().lower()
    if assignee_text != SECURITY_ASSIGNEE and not title_text:
        raise SecurityReviewUnverified(
            target,
            "parent card %s has no title, so it cannot be classified"
            % parent_id,
            security_card=parent_id,
        )
    is_security = assignee_text == SECURITY_ASSIGNEE or (
        title_text.startswith("security")
    )
    if not is_security:
        return None
    status = str(task.get("status") or "").strip().lower()
    return {"card_id": parent_id, "status": status or "unknown"}


def _security_parents_state(
    ctx, card_id, board, *, target=None, budget=None, require_bound=None
):
    """``(parents, task)`` from one review-card read.

    A parent is a security parent when its assignee is ``security`` or its
    title starts with "Security" (case-insensitive): the assignee is mutable
    (a hand-off reassigns it), so it is not the only marker. A parent whose
    ``assignee`` or ``title`` key is absent or of an unreadable type raises
    :class:`SecurityReviewUnverified`: unknown state is never clearance. A
    present-but-blank title with an assignee other than ``security`` is also
    unverified — it cannot be classified, so a reassigned card cannot be
    skipped. ``assignee: security`` still counts with a blank title, and a
    title starting with "Security" still counts with any assignee.

    ``budget`` (an optional callable) returns the seconds each single board
    read may use, so one deadline bounds the whole poll. It raises
    :class:`_WaitDeadlineExceeded` when no time remains; no read starts then.
    ``require_bound`` (``(full_repo, number)``) checks that the review card
    names the PR right after it is read, before any parent read, so a later
    parent-read failure is still overridable on a bound explicit card.
    """
    target = target or str(card_id)
    read_timeout = budget() if budget is not None else None
    try:
        parent_ids, review_task = _read_review_card(
            ctx, card_id, board, target, timeout=read_timeout
        )
    except SecurityReviewUnverified as exc:
        if require_bound is not None and not isinstance(
            exc, ReviewIdentityRefused
        ):
            full, number = require_bound
            raise ReviewIdentityRefused(
                target,
                exc.detail,
                card_id=exc.card_id,
                security_card=exc.security_card,
            ) from exc
        raise
    if require_bound is not None:
        full, number = require_bound
        _require_card_bound(review_task, full, number, target, card_id)
    parents = []
    for parent_id in parent_ids:
        read_timeout = budget() if budget is not None else None
        task = _read_parent_card(
            ctx, parent_id, board, target, timeout=read_timeout
        )
        parent = _classify_parent(target, parent_id, task)
        if parent is not None:
            parents.append(parent)
    return parents, review_task


def security_parents(ctx, card_id, board, *, target=None):
    """Every parent of *card_id* that is a security card, with its status.

    Reads one card per parent. An unreadable or malformed review card, parent
    record, or parent list raises :class:`SecurityReviewUnverified`: unknown
    state is never clearance.
    """
    return _security_parents_state(ctx, card_id, board, target=target)[0]


def _pick_pending(parents):
    """The first unfinished parent, terminally failed ones before running."""
    running = None
    for parent in parents:
        status = parent["status"]
        if status in _FINISHED_STATUSES:
            continue
        if status in _TERMINAL_SECURITY_STATUSES:
            return parent["card_id"], status
        if running is None:
            running = parent
    if running is not None:
        return running["card_id"], running["status"]
    return None


def pending_security_parent(ctx, card_id, board, *, target=None):
    """The first unfinished ``security`` parent, terminals first.

    ``(parent_id, status)`` or ``None`` only when every security parent is
    finished (or there is none). Unreadable state raises instead of returning
    ``None``: the guard fails closed.
    """
    return _pick_pending(security_parents(ctx, card_id, board, target=target))


def _same_head(left, right) -> bool:
    """Equal ignoring case, or one is a prefix of the other (>=7 chars)."""
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 7 and long.startswith(short)


def _card_names_target(task, full, number) -> bool:
    """Whether the card's title/body names this PR as a whole token.

    The full ``org/repo#n`` form must match as a token (never as a substring
    of a different org such as ``xorg/repo#n``). The short ``repo#n`` form is
    also a token and never matches inside a qualified ``other-org/repo#n``.
    Numbers are whole tokens: ``repo#55`` is not ``repo#5``.
    """
    parts = []
    for key in ("title", "body"):
        value = task.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return False
        parts.append(value)
    text = "\n".join(parts).lower()
    org, _, short = str(full or "").partition("/")
    n = int(number)
    boundary = r"(?<![a-z0-9_.\-/])"
    tail = r"(?![0-9a-z_])"
    if org:
        qualified = ("%s/%s#%d" % (org, short, n)).lower()
        if re.search(
            boundary + re.escape(qualified) + tail, text
        ) is not None:
            return True
    unqualified = ("%s#%d" % (short, n)).lower()
    return (
        re.search(boundary + re.escape(unqualified) + tail, text)
        is not None
    )


def _require_card_bound(task, full, number, target, card_id) -> None:
    if not _card_names_target(task, full, number):
        short = str(full or "").partition("/")[2]
        raise ReviewIdentityRefused(
            target,
            "review card %s does not name %s, so it cannot be bound to "
            "this PR" % (card_id, "%s#%d" % (short, int(number))),
            card_id=card_id,
        )


def _review_card_state(
    ctx, repo, number, full, card, *, record=None, record_state=None
):
    """Resolve, read once and (when unbound) PR-bind the review card.

    Returns ``(card_id, source, parents, task, record)``. A malformed round
    record or an unbound explicit card raises :class:`SecurityReviewUnverified`
    before any GitHub call. A record with no valid canonical card id is not
    clearance for an arbitrary ``--card``/env card: the chosen card must name
    the PR.
    """
    target = "%s#%d" % (full, int(number))
    if record_state is None:
        record_state, record = checkruns.read_round_record(
            ctx, repo, number
        )
    if record_state == "malformed":
        raise SecurityReviewUnverified(
            target,
            "the round's check-run record is unreadable or malformed, so the "
            "review card cannot be verified",
        )
    card_id, source = _resolve_review_card(
        ctx, repo, number, card, record=record, target=target
    )
    require_bound = None
    if not _canonical_card_id(record) and source in _EXPLICIT_CARD_SOURCES:
        require_bound = (full, number)
    try:
        parents, task = _security_parents_state(
            ctx,
            card_id,
            _board_for(ctx, repo),
            target=target,
            require_bound=require_bound,
        )
    except subprocess.TimeoutExpired as exc:
        raise SecurityReviewUnverified(
            target,
            "a board read timed out while verifying the security review "
            "state: %s" % _short_error(exc),
        ) from exc
    return card_id, source, parents, task, record


def _review_security_guard(
    ctx,
    repo,
    number,
    full,
    card,
    allow_pending_security,
    *,
    record=None,
    record_state=None,
):
    """Resolve and audit the review card, returning ``(card, updates, record)``.

    Raises :class:`SecurityReviewPending` / :class:`SecurityReviewUnverified`
    when the post must not happen. A stated override turns either refusal into
    a report key the renderer prints in the Review info. The already-read
    dispatch record is kept on every path, including the override: the
    override may change the security disclosure, never head/round binding.
    """
    target = "%s#%d" % (full, int(number))
    reason = str(allow_pending_security or "").strip()
    updates = {}
    review_card = None
    try:
        review_card, _source, parents, _task, record = _review_card_state(
            ctx,
            repo,
            number,
            full,
            card,
            record=record,
            record_state=record_state,
        )
    except ReviewIdentityRefused:
        # A known-invalid card identity is not a security-read gap: posting
        # it would bind the verdict to the wrong card, so the disclosed
        # override cannot swallow it.
        raise
    except SecurityReviewUnverified as exc:
        if not reason:
            raise
        updates["security_override"] = {
            "card_id": exc.card_id or review_card,
            "security_card": exc.security_card,
            "security_status": "unverified: %s" % exc.detail,
            "reason": reason,
        }
        return exc.card_id or review_card, updates, record

    pending = _pick_pending(parents)
    archived = [
        parent["card_id"]
        for parent in parents
        if parent["status"] == "archived"
    ]
    if pending is not None:
        security_card, security_status = pending
        if not reason:
            raise SecurityReviewPending(
                target,
                review_card,
                _source,
                security_card,
                security_status,
            )
        updates["security_override"] = {
            "card_id": review_card,
            "security_card": security_card,
            "security_status": security_status,
            "reason": reason,
        }
    if archived:
        updates["security_archived"] = {
            "card_id": review_card,
            "security_card": archived[0],
            "security_cards": archived,
        }
    return review_card, updates, record


def _prior_verdict_sha(ctx, repo, number) -> Optional[str]:
    """The head a previous verdict was posted for, if any."""
    try:
        raw = ctx.state.meta_get(
            _VERDICT_SHA_KEY % (_short_repo(repo), int(number))
        )
    except Exception:
        return None
    return str(raw) if raw else None


def post_review(
    ctx,
    repo,
    number,
    report,
    *,
    event="COMMENT",
    card=None,
    allow_pending_security=None,
    raw_round=_MISSING,
) -> dict:
    event = (event or "COMMENT").strip().upper()
    if event != "COMMENT":
        raise ValueError(
            "only COMMENT reviews are allowed "
            "(APPROVE/REQUEST_CHANGES are forbidden by design)"
        )

    if raw_round is _MISSING:
        try:
            raw_round = report.get("round")
        except AttributeError:
            raw_round = None
    report = render_review.validate_report(report)
    verdict = report["verdict"]
    n = int(number)
    full = repo if "/" in repo else "%s/%s" % (ctx.config.org, repo)
    target = "%s#%d" % (full, n)

    if ctx.gh is None:
        raise ReviewPostError(
            "no GitHub client configured (github.app_id is null)"
        )

    record_state, round_record = checkruns.read_round_record(ctx, repo, n)
    if record_state == "malformed":
        raise SecurityReviewUnverified(
            target,
            "the round's check-run record is unreadable or malformed, so the "
            "review cannot be bound to this round",
        )

    _review_card, security_updates, round_record = _review_security_guard(
        ctx,
        repo,
        n,
        full,
        card,
        allow_pending_security,
        record=round_record,
        record_state=record_state,
    )
    if security_updates:
        report = dict(report)
        report.update(security_updates)

    expected_sha = _expected_sha(ctx, repo, n, record=round_record)
    expected_round = report["round"]
    expected_check_id = (
        round_record.get("check_id")
        if isinstance(round_record, dict)
        else None
    )

    if isinstance(round_record, dict):
        record_round = round_record.get("round_no")
        report_round = (
            raw_round
            if isinstance(raw_round, int) and not isinstance(raw_round, bool)
            else None
        )
        if (
            record_round is None
            or report_round is None
            or report_round != record_round
        ):
            raise SecurityReviewUnverified(
                target,
                "the report's round %r is not the dispatched round %s, so it "
                "cannot be bound to this round"
                % (raw_round, record_round),
            )

    record_sha = (
        str(round_record.get("sha") or "").strip()
        if isinstance(round_record, dict)
        else ""
    )
    if expected_sha and record_sha and not _same_head(
        expected_sha, record_sha
    ):
        raise SecurityReviewUnverified(
            target,
            "conflicting dispatch evidence: the ledger names head %s but "
            "the round record names head %s"
            % (str(expected_sha)[:12], record_sha[:12]),
        )

    report_sha = str(report.get("head_sha") or "").strip().lower()
    if not report_sha:
        raise SecurityReviewUnverified(
            target,
            "the report carries no head_sha, so it cannot be bound to a head",
        )
    if expected_sha and not _same_head(report_sha, expected_sha):
        raise SecurityReviewUnverified(
            target,
            "report head %s is not the dispatched head %s"
            % (report_sha[:12], str(expected_sha)[:12]),
        )

    commit_id = None
    if not ctx.dry_run:
        head_sha = _read_head_sha(ctx, full, n)
        if not head_sha:
            raise SecurityReviewUnverified(
                target,
                "the live PR head could not be verified as a full 40-hex sha, "
                "so the review cannot be pinned to a commit",
            )
        if not expected_sha and not _same_head(report_sha, head_sha):
            raise SecurityReviewUnverified(
                target,
                "the report is for head %s but the live head is %s"
                % (report_sha[:12], str(head_sha)[:12]),
            )
        if expected_sha and not _same_head(head_sha, expected_sha):
            checkruns.conclude_cancelled(
                ctx,
                repo,
                n,
                "PR head moved %s -> %s"
                % (expected_sha[:12], head_sha[:12]),
                expected_sha=expected_sha,
                expected_round=expected_round,
                expected_check_id=expected_check_id,
            )
            return {
                "posted": False,
                "cancelled": True,
                "expected_sha": expected_sha,
                "head_sha": head_sha,
                "dry_run": bool(ctx.dry_run),
                "repo": full,
                "number": n,
                "verdict": verdict,
                "review_id": None,
                "url": None,
            }
        commit_id = head_sha
    else:
        commit_id = _full_head_sha(expected_sha) or _full_head_sha(
            report_sha
        )

    payload = {
        "event": "COMMENT",
        "body": render_review.render_body(report),
    }
    if commit_id:
        payload["commit_id"] = commit_id
    inline = render_review.render_inline(report)
    if inline:
        payload["comments"] = normalize_inline(inline)

    resp = ctx.gh.write(
        "POST",
        "/repos/%s/pulls/%d/reviews" % (full, n),
        payload,
        summary="post COMMENT review on %s#%d (%s)" % (full, n, verdict),
        meta={"repo": repo},
    )

    data = {}
    if not ctx.dry_run:
        try:
            parsed = resp.json() or {}
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}

    checkruns.conclude_verdict(
        ctx,
        repo,
        n,
        verdict,
        expected_sha=expected_sha,
        expected_round=expected_round,
        expected_check_id=expected_check_id,
        revise=bool(expected_sha)
        and _prior_verdict_sha(ctx, repo, n) == str(expected_sha),
    )
    pr_comment.finalize(
        ctx,
        repo,
        n,
        pr_comment.finished_text(
            ctx, repo, n, verdict, url=data.get("html_url")
        ),
        round_no=(
            expected_round
            if isinstance(round_record, dict)
            else pr_comment.current_round(ctx, repo, n)
        ),
        sha=expected_sha,
    )

    if expected_sha:
        try:
            ctx.state.meta_set(
                "pr_verdict_sha:%s!%s" % (_short_repo(repo), n),
                expected_sha,
            )
        except Exception as exc:
            ctx.logger.debug(
                "could not record pr_verdict_sha for %s#%d: %s"
                % (_short_repo(repo), n, exc),
                extra={"event": "review_post.verdict_meta_failed"},
            )
        try:
            ctx.state.upsert_entity(
                _short_repo(repo),
                "pr",
                n,
                last_reviewed_sha=expected_sha,
            )
        except Exception as exc:
            ctx.logger.debug(
                "could not record last_reviewed_sha for %s#%d: %s"
                % (_short_repo(repo), n, exc),
                extra={"event": "review_post.verdict_meta_failed"},
            )

    return {
        "posted": not bool(ctx.dry_run),
        "dry_run": bool(ctx.dry_run),
        "repo": full,
        "number": n,
        "verdict": verdict,
        "review_id": data.get("id"),
        "url": data.get("html_url"),
    }


def wait_security(
    ctx,
    repo,
    number,
    *,
    card=None,
    timeout=DEFAULT_WAIT_TIMEOUT,
    interval=DEFAULT_WAIT_INTERVAL,
    clock=time.monotonic,
    sleep=time.sleep,
    started_at=None,
) -> dict:
    """Poll the review card's security parents in-run until a terminal state.

    Makes no GitHub calls and writes no review state. Returns one result dict
    (``state`` is ``done``/``blocked``/``timeout``/``unverified``) that the CLI
    prints as a single JSON line. ``timeout`` is one wall-clock deadline that
    includes startup and every board read: each read gets exactly the
    remaining seconds (no floor), and no read starts once the deadline is
    spent. A :class:`subprocess.TimeoutExpired` from a read is a timeout slice
    (``state="timeout"``), exactly like deadline expiry; exit ``2`` stays for
    genuine verification failures. ``started_at`` carries the clock reading
    from before context setup, so setup cannot eat the budget. The clock and
    sleep are injectable so tests do not wait 45 minutes.
    """
    if timeout <= 0 or interval <= 0:
        raise ValueError("--timeout and --interval must be positive")

    start = clock() if started_at is None else started_at
    deadline = start + timeout
    n = int(number)
    full = repo if "/" in repo else "%s/%s" % (ctx.config.org, repo)
    target = "%s#%d" % (full, n)
    record_state, record = checkruns.read_round_record(ctx, repo, n)
    base = {
        "card": None,
        "security_card": None,
        "security_status": None,
        "polls": 0,
        "waited_seconds": 0,
    }
    if record_state == "malformed":
        result = dict(base)
        result.update(
            {
                "state": "unverified",
                "card": str(card) if card else None,
                "detail": "the round's check-run record is unreadable or "
                "malformed, so the review card cannot be verified",
            }
        )
        return result

    try:
        card_id, source = _resolve_review_card(
            ctx, repo, n, card, record=record, target=target
        )
    except SecurityReviewUnverified as exc:
        result = dict(base)
        result.update(
            {
                "state": "unverified",
                "card": exc.card_id or (str(card) if card else None),
                "detail": exc.detail,
            }
        )
        return result

    board = _board_for(ctx, repo)
    polls = 0
    last_parents = []

    def waited(seconds):
        return int(max(0.0, min(seconds, timeout)))

    def timeout_result(parents, completed_polls):
        pending = _pick_pending(parents) if parents else None
        result = dict(base)
        result.update(
            {
                "state": "timeout",
                "card": card_id,
                "security_card": pending[0] if pending else None,
                "security_status": pending[1] if pending else None,
                "polls": completed_polls,
                "waited_seconds": waited(clock() - start),
            }
        )
        return result

    def read_budget():
        remaining = deadline - clock()
        if remaining <= 0:
            raise _WaitDeadlineExceeded()
        return remaining

    while True:
        if deadline - clock() <= 0:
            return timeout_result(last_parents, polls)

        try:
            parents, task = _security_parents_state(
                ctx, card_id, board, target=target, budget=read_budget
            )
        except (_WaitDeadlineExceeded, subprocess.TimeoutExpired):
            return timeout_result(last_parents, polls)
        except SecurityReviewUnverified as exc:
            result = dict(base)
            result.update(
                {
                    "state": "unverified",
                    "card": card_id,
                    "security_card": exc.security_card,
                    "polls": polls,
                    "waited_seconds": waited(clock() - start),
                    "detail": exc.detail,
                }
            )
            return result

        if (
            polls == 0
            and not _canonical_card_id(record)
            and source in _EXPLICIT_CARD_SOURCES
        ):
            try:
                _require_card_bound(
                    task, full, n, target, card_id
                )
            except SecurityReviewUnverified as exc:
                result = dict(base)
                result.update(
                    {
                        "state": "unverified",
                        "card": card_id,
                        "polls": 0,
                        "waited_seconds": waited(clock() - start),
                        "detail": exc.detail,
                    }
                )
                return result

        last_parents = parents
        polls += 1
        waited_seconds = waited(clock() - start)
        if not parents:
            result = dict(base)
            result.update(
                {
                    "state": "done",
                    "card": card_id,
                    "polls": polls,
                    "waited_seconds": waited_seconds,
                }
            )
            return result

        terminal = next(
            (
                parent
                for parent in parents
                if parent["status"] in _TERMINAL_SECURITY_STATUSES
            ),
            None,
        )
        if terminal is not None:
            result = dict(base)
            result.update(
                {
                    "state": "blocked",
                    "card": card_id,
                    "security_card": terminal["card_id"],
                    "security_status": terminal["status"],
                    "polls": polls,
                    "waited_seconds": waited_seconds,
                }
            )
            return result

        if all(
            parent["status"] in _FINISHED_STATUSES for parent in parents
        ):
            finished = parents[0]
            result = dict(base)
            result.update(
                {
                    "state": "done",
                    "card": card_id,
                    "security_card": finished["card_id"],
                    "security_status": finished["status"],
                    "polls": polls,
                    "waited_seconds": waited_seconds,
                }
            )
            return result

        elapsed = clock() - start
        if elapsed >= timeout:
            return timeout_result(parents, polls)
        sleep(max(0, min(interval, timeout - elapsed)))


def comment_verdict_on_source(
    ctx,
    repo,
    number,
    verdict,
    *,
    pr=None,
    source_card=None,
    url=None,
    strict: bool = False,
) -> Optional[str]:
    try:
        verdict = normalize_verdict(verdict)
    except ValueError:
        return None

    n = int(number)
    full = repo if "/" in repo else "%s/%s" % (ctx.config.org, repo)
    ref = source_card
    pr_data = pr

    if not ref:
        if pr_data is None:
            if ctx.gh is not None:
                try:
                    resp = ctx.gh.get("/repos/%s/pulls/%d" % (full, n))
                    pr_data = resp.json() or {}
                except Exception as exc:
                    ctx.logger.debug(
                        "could not read PR %s#%d for source card lookup: %s"
                        % (repo, n, exc),
                        extra={"event": "review_post.pr_read_failed"},
                    )
                    pr_data = {}
            else:
                pr_data = {}

        if isinstance(pr_data, dict):
            head = pr_data.get("head") or {}
            text = "%s %s" % (
                head.get("ref") or "",
                pr_data.get("body") or "",
            )
            if url is None:
                url = pr_data.get("html_url")
            ref = source_card_ref(text)
        else:
            ref = None

    if not ref:
        return None

    try:
        hit = find_source_card(ctx, ref)
    except Exception as exc:
        ctx.logger.debug(
            "source card lookup failed for %s: %s" % (ref, exc),
            extra={"event": "review_post.lookup_failed"},
        )
        hit = None

    if not hit:
        kanban_home = ctx.config.kanban_home
        ctx.logger.warning(
            "source card %s not found for %s#%d on kanban home %s; "
            "the verdict comment was not posted"
            % (ref, repo, n, kanban_home),
            extra={
                "event": "prs.source_card_missing",
                "fields": {
                    "repo": repo,
                    "number": n,
                    "card_id": ref,
                    "kanban_home": str(kanban_home),
                },
            },
        )
        if strict:
            raise SourceCardMissing(ref, kanban_home)
        return None

    source_ref, board = hit
    target = url or "posted as COMMENT review"
    text = "🤖 Review verdict for %s#%d: **%s** — %s" % (
        repo,
        n,
        verdict,
        target,
    )
    try:
        ctx.kanban.comment(source_ref, text, board=board, repo=repo)
    except Exception as exc:
        ctx.logger.debug(
            "could not comment verdict on %s: %s" % (source_ref, exc),
            extra={"event": "review_post.comment_failed"},
        )
        return source_ref
    return source_ref


# -- CLI ------------------------------------------------------------------
def add_parser(sub, globals_helper) -> None:
    parser = sub.add_parser(
        "post-review", help="post a COMMENT review to a GitHub pull request"
    )
    globals_helper(parser, suppress=True)
    parser.add_argument("repo", help="repo short name (or org/name)")
    parser.add_argument("number", metavar="n", type=int, help="PR number")
    parser.add_argument(
        "--report-file", dest="report_file", metavar="PATH",
        help="structured JSON/YAML review report (required)",
    )
    parser.add_argument(
        "--verdict", dest="verdict", default=None, metavar="X",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--body-file", dest="body_file", default=None, metavar="PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--inline-json", dest="inline_json", default=None, metavar="PATH",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--event", default="COMMENT", metavar="COMMENT")
    parser.add_argument(
        "--source-card", dest="source_card", metavar="t_xxxxxxxx"
    )
    parser.add_argument(
        "--card",
        dest="card",
        metavar="t_xxxxxxxx",
        default=None,
        help="the Kanban review card this post belongs to (default: "
        "$HERMES_KANBAN_TASK, then the round's check-run record); used to "
        "refuse while an unfinished parent card is assigned to security",
    )
    parser.add_argument(
        "--allow-pending-security",
        dest="allow_pending_security",
        metavar="REASON",
        default=None,
        help="post even though a security parent card is still open (or its "
        "board state cannot be verified); REASON is required and is printed "
        "into the review's Review info. It never overrides a known-invalid "
        "card identity: an unresolved card, a --card/$HERMES_KANBAN_TASK "
        "card conflicting with the round's recorded card, or a readable "
        "explicit card that does not name the PR all still refuse. It also "
        "never skips the round/head binding or the commit_id pin: a stale "
        "round or a malformed round record still refuses",
    )
    parser.add_argument(
        "--allow-missing-source-card",
        dest="allow_missing_source_card",
        action="store_true",
        help="exit 0 when --source-card cannot be found (the warning is still "
        "logged)",
    )


def add_wait_parser(sub, globals_helper) -> None:
    parser = sub.add_parser(
        "wait-security",
        help="poll a review card's security parents in-run; one JSON line, "
        "no GitHub calls and no review-state writes (exit 0 done, 3 "
        "blocked/failed/crashed, 4 timeout slice, 2 unverified; one verdict "
        "per round)",
        description=WAIT_CONTRACT,
    )
    globals_helper(parser, suppress=True)
    parser.add_argument("repo", help="repo short name (or org/name)")
    parser.add_argument("number", metavar="n", type=int, help="PR number")
    parser.add_argument(
        "--card",
        dest="card",
        metavar="t_xxxxxxxx",
        default=None,
        help="the Kanban review card to poll (default: $HERMES_KANBAN_TASK, "
        "then the round's check-run record)",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        metavar="SECONDS",
        help="wall-clock budget for the whole call, including startup and "
        "every board read; each read gets exactly the remaining seconds (no "
        "floor), no read starts once the budget is spent, and a board read "
        "that hits its own timeout exits 4 (a timeout slice, never 2). Use "
        "540 under the terminal tool's timeout=600; retry exit 4 at most 5 "
        "slices total, call kanban_heartbeat between slices, and never post "
        "between slices. (default: %d)" % DEFAULT_WAIT_TIMEOUT,
    )
    parser.add_argument(
        "--interval",
        dest="interval",
        type=float,
        default=DEFAULT_WAIT_INTERVAL,
        metavar="SECONDS",
        help="poll interval in seconds (default: %d)" % DEFAULT_WAIT_INTERVAL,
    )


def run_wait_security(args) -> int:
    timeout = getattr(args, "timeout", DEFAULT_WAIT_TIMEOUT)
    interval = getattr(args, "interval", DEFAULT_WAIT_INTERVAL)
    if timeout <= 0 or interval <= 0:
        print(
            json.dumps(
                {
                    "state": "unverified",
                    "card": getattr(args, "card", None),
                    "security_card": None,
                    "security_status": None,
                    "polls": 0,
                    "waited_seconds": 0,
                    "detail": "--timeout and --interval must be positive",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2

    started_at = time.monotonic()
    config = load_config(getattr(args, "config", None))
    config = with_overrides(
        config,
        dry_run=getattr(args, "dry_run", None),
        state_dir=getattr(args, "state_dir", None),
    )
    ctx = build_context(config)
    try:
        result = wait_security(
            ctx,
            args.repo,
            args.number,
            card=getattr(args, "card", None),
            timeout=timeout,
            interval=interval,
            started_at=started_at,
        )
    finally:
        ctx.close()

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return WAIT_EXIT_CODES.get(result.get("state"), 2)


def _repo_matches(cli_repo, report_repo, org) -> bool:
    def full(value):
        text = str(value or "").strip().rstrip("/")
        if "/" in text:
            return text.lower()
        return ("%s/%s" % (org, text)).lower()

    return full(cli_repo) == full(report_repo)


def run(args) -> int:
    event = (getattr(args, "event", None) or "COMMENT").strip().upper()
    if event != "COMMENT":
        print(
            "gh-sync: only COMMENT reviews are allowed "
            "(APPROVE/REQUEST_CHANGES are forbidden by design)",
            file=sys.stderr,
        )
        return 2

    for flag, attribute in (
        ("--body-file", "body_file"),
        ("--verdict", "verdict"),
        ("--inline-json", "inline_json"),
    ):
        if getattr(args, attribute, None):
            print(
                "gh-sync: %s is no longer accepted: write a structured "
                "report and pass --report-file" % flag,
                file=sys.stderr,
            )
            return 2

    report_path = getattr(args, "report_file", None)
    if not report_path:
        print(
            "gh-sync: --report-file is required: write a structured report",
            file=sys.stderr,
        )
        return 2
    allow_pending_security = getattr(args, "allow_pending_security", None)
    if allow_pending_security is not None and not str(
        allow_pending_security
    ).strip():
        print(
            "gh-sync: --allow-pending-security needs a stated reason: it is "
            "printed into the review's Review info",
            file=sys.stderr,
        )
        return 2
    try:
        raw_report = _load_report(report_path)
        raw_round = raw_report.get("round", _MISSING)
        report = render_review.validate_report(raw_report)
    except (TypeError, OSError, ValueError) as exc:
        print(
            "gh-sync: cannot read report %s: %s" % (report_path, exc),
            file=sys.stderr,
        )
        return 2

    config = load_config(getattr(args, "config", None))
    config = with_overrides(
        config,
        dry_run=getattr(args, "dry_run", None),
        state_dir=getattr(args, "state_dir", None),
    )

    report_repo = report.get("repo")
    if report_repo is not None and not _repo_matches(
        args.repo, report_repo, config.org
    ):
        print(
            "gh-sync: report repo %s does not match command target %s"
            % (report_repo, args.repo),
            file=sys.stderr,
        )
        return 2

    report_number = report.get("number")
    if report_number is not None:
        try:
            report_number = int(report_number)
        except (TypeError, ValueError):
            print(
                "gh-sync: report number %r is not an integer"
                % (report_number,),
                file=sys.stderr,
            )
            return 2
        if report_number != int(args.number):
            print(
                "gh-sync: report number %s does not match command target %s"
                % (report_number, args.number),
                file=sys.stderr,
            )
            return 2

    ctx = build_context(config)
    missing_source = None
    try:
        plugins.load_all(ctx.logger)
        result = post_review(
            ctx,
            args.repo,
            args.number,
            report,
            event="COMMENT",
            card=getattr(args, "card", None),
            allow_pending_security=allow_pending_security,
            raw_round=(
                None if raw_round is _MISSING else raw_round
            ),
        )
        if result.get("cancelled"):
            if getattr(args, "json", False):
                print(
                    json.dumps(
                        result, ensure_ascii=False, sort_keys=True
                    )
                )
            else:
                print(
                    "gh-sync: review cancelled — PR head moved %s -> %s; "
                    "nothing posted"
                    % (
                        str(result.get("expected_sha") or "")[:12],
                        str(result.get("head_sha") or "")[:12],
                    )
                )
            return 0
        source_card = getattr(args, "source_card", None)
        try:
            comment_verdict_on_source(
                ctx,
                args.repo,
                args.number,
                result.get("verdict") or report["verdict"],
                source_card=source_card,
                strict=bool(source_card)
                and not bool(getattr(args, "allow_missing_source_card", False)),
                url=result.get("url"),
            )
        except SourceCardMissing as exc:
            missing_source = exc
            print(
                "gh-sync: the review was posted but the verdict comment was "
                "not: source card %s was not found on kanban home %s. Use the "
                "shared Kanban root (kanban.shared_home) or re-run with "
                "--allow-missing-source-card to exit 0."
                % (exc.card_id, exc.kanban_home),
                file=sys.stderr,
            )
    except SecurityReviewRefused as exc:
        # Refused before any GitHub write: the round has no verdict (pending
        # security parent) or the board cannot prove there is none
        # (unverified). Do not conclude the check run or the standby comment —
        # the reviewer posts once later, with the disclosed override if needed.
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 4
    except (
        ReviewPostError,
        GitHubError,
        TransportError,
        AuthError,
        AuthConfigError,
        ValueError,
        OSError,
    ) as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        try:
            checkruns.conclude_unavailable(
                ctx, args.repo, args.number, _short_error(exc)
            )
        except Exception:
            pass
        pr_comment.finalize(
            ctx,
            args.repo,
            args.number,
            pr_comment.failure_text(
                ctx, args.repo, args.number, _short_error(exc)
            ),
        )
        return 2
    finally:
        ctx.close()

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif result.get("dry_run"):
        print(
            "dry-run: would post COMMENT review on %s#%d verdict=%s"
            % (result["repo"], result["number"], result["verdict"])
        )
    else:
        print(
            "posted COMMENT review on %s#%d verdict=%s review_id=%s url=%s"
            % (
                result["repo"],
                result["number"],
                result["verdict"],
                result.get("review_id"),
                result.get("url"),
            )
        )
    if missing_source is not None:
        return 3
    return 0
