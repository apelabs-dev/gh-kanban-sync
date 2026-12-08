"""Operator commands on a pull request (A5).

Five verbs, announced by a mention and matched against the *whole* comment:
``review``, ``full review``, ``pause``, ``resume`` and ``status``. Ordinary
prose that merely mentions the bot produces no write at all; a credible
near-miss attempt from a trusted operator gets exactly one short hint comment.

The command path is deliberately narrow: it may react ``+1`` on the command
comment, edit the A4 standby comment, publish/conclude check runs, and post the
single hint comment above. It never posts a review, never approves, never
merges and never pushes. The heavy lifting stays in :mod:`prs`,
:mod:`checkruns` and :mod:`pr_comment`; this module only translates a command
into those calls.

Every entry point is fail-open where it talks to GitHub: a refused reaction or
standby write is one warning, never an exception out of the handler.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import Optional

from . import checkruns, pr_comment, prs, render_review, router

# Generic handles only. An install's own bot handle is configuration
# (``reviews.commands_mentions``), never a literal in a distributable tree.
# The generic handle is a fallback: it is still accepted, but once an install
# names its own handle that is the one gh-sync tells people to use, because
# ``@hermes-review`` is someone else's GitHub account and mentioning it pings
# a stranger.
MENTIONS = ("@hermes-review",)
VERBS = ("review", "full review", "pause", "resume", "status")

_ALLOWED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}

_VERB_PATTERN = r"(review|full\s+review|pause|resume|status)"


@functools.lru_cache(maxsize=32)
def _command_re(mentions) -> "re.Pattern[str]":
    names = "|".join(re.escape(m.lstrip("@")) for m in mentions)
    return re.compile(
        r"^\s*@(%s)\s+%s\s*$" % (names, _VERB_PATTERN),
        re.IGNORECASE,
    )


def _normalized(handles) -> tuple:
    ordered = []
    for mention in handles:
        mention = str(mention).strip()
        if mention and not mention.startswith("@"):
            mention = "@" + mention
        if mention and mention.lower() not in [m.lower() for m in ordered]:
            ordered.append(mention)
    return tuple(ordered)


def _configured(ctx) -> tuple:
    reviews = getattr(ctx.config, "reviews", None)
    return _normalized(getattr(reviews, "commands_mentions", ()) or ())


def mentions_for(ctx) -> tuple:
    """Every accepted handle: this install's own first, then the default."""
    return _normalized(_configured(ctx) + tuple(MENTIONS))


def advertised_mentions(ctx) -> tuple:
    """The handles gh-sync names in replies: the install's own, if it has any.

    The generic default is only advertised on an install that configured no
    handle of its own.
    """
    return _configured(ctx) or _normalized(MENTIONS)


@dataclass(frozen=True)
class Command:
    verb: str  # "review" | "full review" | "pause" | "resume" | "status"
    mention: str  # the matched mention, lowercased


def parse(body, mentions=MENTIONS) -> Optional[Command]:
    """Parse a whole comment body into a command, or ``None``.

    Only a comment that consists of a mention and a known verb is a command.
    Anything containing inline code or a fence is rejected outright, so a
    command quoted inside documentation never triggers.
    """
    if not isinstance(body, str):
        return None
    text = body.strip()
    if not text:
        return None
    if "`" in text or "~~~" in text:
        return None

    match = _command_re(tuple(mentions)).fullmatch(text)
    if match is None:
        return None

    verb = " ".join(match.group(2).lower().split())
    if verb not in VERBS:
        return None
    return Command(verb=verb, mention="@" + match.group(1).lower())


def _single_line(body) -> Optional[str]:
    """The body as one stripped line, or ``None`` when it cannot be an attempt.

    A command is a whole-comment one-liner; inline code and fences are quoted
    text, never a command.
    """
    if not isinstance(body, str):
        return None
    text = body.strip()
    if not text:
        return None
    if "`" in text or "~~~" in text:
        return None
    if len(text.splitlines()) != 1:
        return None
    return text


def _edit_distance(left: str, right: str) -> int:
    """Levenshtein distance between two short strings."""
    if left == right:
        return 0
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, 1):
        current = [i]
        for j, right_char in enumerate(right, 1):
            insert = current[j - 1] + 1
            delete = previous[j] + 1
            replace = previous[j - 1] + (left_char != right_char)
            current.append(min(insert, delete, replace))
        previous = current
    return previous[-1]


def _near_miss(handle, mentions) -> bool:
    """True when ``handle`` plausibly meant one of ``mentions``.

    A near miss either belongs to the same family (its core contains
    ``hermes``) or is within two edits of an accepted handle's core. Other
    bots' and people's handles are not near misses.
    """
    if not isinstance(handle, str):
        return False
    core = handle.strip().lower().lstrip("@")
    if not core:
        return False
    if "hermes" in core:
        return True
    for mention in mentions:
        accepted = str(mention).strip().lower().lstrip("@")
        if accepted and _edit_distance(core, accepted) <= 2:
            return True
    return False


def _hint_text(ctx, body) -> Optional[str]:
    """A one-line hint for a credible command attempt that did not parse.

    Only two narrow shapes count: a known handle followed by anything (the
    verb part is wrong), or a near miss of an accepted handle followed by
    exactly one known verb. Everything else, including another bot's or
    person's handle, is ordinary prose and gets no reply. The text never
    echoes the commenter's own words.
    """
    text = _single_line(body)
    if text is None:
        return None

    mentions = mentions_for(ctx)
    accepted = ", ".join(advertised_mentions(ctx))
    verbs = ", ".join(VERBS)
    tokens = text.split()
    first = tokens[0].lower().rstrip(",:")
    rest = " ".join(tokens[1:]).lower()

    if first in {mention.lower() for mention in mentions}:
        return (
            "Hermes: unrecognized command. Valid verbs: %s. The whole comment "
            "must be exactly one accepted handle plus one verb (accepted "
            "handles: %s)." % (verbs, accepted)
        )
    if first.startswith("@") and rest in VERBS and _near_miss(first, mentions):
        return (
            "Hermes: that @handle is not one of this install's command "
            "handles. Accepted handles: %s. Use one of these plus a verb."
            % accepted
        )
    return None


# -- entry point ---------------------------------------------------------
def _skip(ctx, message: str) -> None:
    ctx.logger.debug(message, extra={"event": "commands.skip"})
    raise router.SkipEvent(message)


def _warn(ctx, message: str) -> None:
    try:
        ctx.logger.warning(message, extra={"event": "commands.failed"})
    except Exception:
        pass


def handle_issue_comment(ctx, payload) -> None:
    """Handle one ``issue_comment.created`` delivery."""
    payload = payload or {}

    if payload.get("action") != "created":
        _skip(
            ctx,
            "issue_comment action %r is not handled" % (payload.get("action"),),
        )

    full_name = (
        ((payload.get("repository") or {}).get("full_name") or "").strip()
    )
    repo = prs.repo_name(payload)
    expected = "%s/%s" % (ctx.config.org, repo)
    if not repo or full_name.lower() != expected.lower():
        _skip(
            ctx,
            "issue_comment repository %r is not %r" % (full_name, expected),
        )

    if ctx.config.board_for(repo) is None:
        _skip(ctx, "issue_comment repo %r is not mapped to a board" % (repo,))

    issue = payload.get("issue") or {}
    if not isinstance(issue, dict) or issue.get("pull_request") is None:
        _skip(ctx, "issue_comment is not on a pull request")
    number = issue.get("number")
    if not number:
        _skip(ctx, "issue_comment payload has no issue number")

    reviews = getattr(getattr(ctx, "config", None), "reviews", None)
    if not bool(getattr(reviews, "commands", True)):
        _skip(ctx, "PR commands are disabled")

    comment = payload.get("comment") or {}
    user = comment.get("user") or {}
    login = user.get("login") or ""
    if ctx.config.is_bot(login) or user.get("type") == "Bot":
        _skip(ctx, "issue_comment author %r is a bot" % (login,))
    association = comment.get("author_association")
    if association not in _ALLOWED_ASSOCIATIONS:
        _skip(
            ctx,
            "issue_comment author association %r is not trusted"
            % (association,),
        )

    command = parse(comment.get("body"), mentions_for(ctx))
    if command is None:
        hint = _hint_text(ctx, comment.get("body"))
        if hint:
            pr_comment.post_hint(ctx, repo, int(number), hint)
        _skip(ctx, "comment is not a command")

    full = "%s/%s" % (ctx.config.org, repo)
    n = int(number)
    _execute(ctx, repo, n, full, command.verb)
    _react(ctx, repo, full, comment.get("id"))


def _execute(ctx, repo, number, full, verb) -> None:
    if verb in ("review", "full review"):
        _review(ctx, repo, number, full, verb)
    elif verb == "pause":
        _pause(ctx, repo, number, full)
    elif verb == "resume":
        _resume(ctx, repo, number, full)
    elif verb == "status":
        _status(ctx, repo, number, full)


# -- verbs ---------------------------------------------------------------
def _review(ctx, repo, number, full, verb) -> None:
    live = _head_sha(_read_pr(ctx, full, number))
    dispatched = prs.round_sha_for(ctx, repo, number)

    if verb == "review" and live and dispatched == live:
        # This head already went to a reviewer (the dispatch ledger, not just
        # `last_reviewed_sha`: a card created by its first dispatch has no
        # `last_reviewed_sha` yet). Answer instead of buying an identical
        # round; `full review` is the override.
        round_no = prs.current_round_for(ctx, repo, number)
        verdict = _verdict_text(ctx, full, number)
        if verdict and verdict != "unknown":
            text = pr_comment.render_already_reviewed(
                round_no, live, verdict=verdict
            )
        else:
            text = pr_comment.render_already_queued(round_no, live)
        pr_comment.upsert_standby(ctx, repo, number, text)
        return

    prs.arm_round_now(
        ctx,
        repo,
        number,
        mode=("full" if verb == "full review" else None),
        head_sha=live,
    )


def _pause(ctx, repo, number, full) -> None:
    pr = _read_pr(ctx, full, number)
    head = _head_sha(pr)
    prs.set_paused(ctx, repo, number, head_sha=head)

    entity = ctx.state.get_entity(repo, "pr", number)
    sha = head or (entity.last_head_sha if entity is not None else None)
    # A CI-held head has no check, and that gap is the merge block: a neutral
    # "paused" check would pass it. Only a known hold skips (``prs.ci_hold``).
    if prs.ci_held_runs(ctx, repo, number, pr) is None:
        checkruns.conclude_paused(ctx, repo, number, expected_sha=sha)

    check = _check_text(ctx, full, sha)
    verdict = _verdict_text(ctx, full, number)
    round_no = prs.current_round_for(ctx, repo, number)
    pr_comment.upsert_standby(
        ctx,
        repo,
        number,
        pr_comment.render_status(
            round_no, sha, check=check, verdict=verdict, paused=True
        ),
    )


def _resume(ctx, repo, number, full) -> None:
    head = _head_sha(_read_pr(ctx, full, number))
    reviewed = prs.verdict_sha_for(ctx, repo, number)
    prs.clear_paused(ctx, repo, number)
    # Pause concludes an in-flight round as "Review paused" without a verdict,
    # so the dispatch ledger alone would make a same-head resume a noop. Force
    # the round unless this head really posted a verdict.
    mode = None if head and reviewed == head else "full"
    prs.arm_round_now(ctx, repo, number, mode=mode, head_sha=head, resume=True)


def _status(ctx, repo, number, full) -> None:
    live = _head_sha(_read_pr(ctx, full, number))
    entity = ctx.state.get_entity(repo, "pr", number)
    # The live head wins: `status` is the surface that tells the operator what
    # GitHub really has, even when the engine missed a push.
    head = live or (
        entity.last_head_sha if entity is not None else None
    )

    check = _check_text(ctx, full, head)
    verdict = _verdict_text(ctx, full, number)
    round_no = prs.current_round_for(ctx, repo, number)
    pr_comment.upsert_standby(
        ctx,
        repo,
        number,
        pr_comment.render_status(
            round_no,
            head,
            check=check,
            verdict=verdict,
            paused=prs.paused(ctx, repo, number),
        ),
    )


# -- reads ---------------------------------------------------------------
def _read_pr(ctx, full, number):
    if ctx.gh is None:
        return None
    try:
        response = ctx.gh.get(
            "/repos/%s/pulls/%d" % (full, int(number))
        )
        data = response.json() or {}
        return data if isinstance(data, dict) else None
    except Exception as exc:
        ctx.logger.debug(
            "could not read PR %s#%s for a command: %s"
            % (full, number, exc),
            extra={"event": "commands.pr_read_failed"},
        )
        return None


def _head_sha(pr) -> Optional[str]:
    if not isinstance(pr, dict):
        return None
    head = pr.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    return str(sha) if sha else None


def _newest_check(runs):
    newest = None
    newest_id = None
    for run in runs:
        if not isinstance(run, dict):
            continue
        if run.get("name") != checkruns.CHECK_NAME:
            continue
        raw_id = run.get("id")
        try:
            value = int(raw_id)
        except (TypeError, ValueError):
            value = None
        if newest is None or (
            value is not None and (newest_id is None or value > newest_id)
        ):
            newest = run
            if value is not None:
                newest_id = value
    return newest


def _check_text(ctx, full, sha) -> Optional[str]:
    """The live ``Hermes review`` check segment, ``None`` for no run, or
    ``"unknown"`` when GitHub cannot be read."""
    if ctx.gh is None or not sha:
        return "unknown"
    try:
        response = ctx.gh.get(
            "/repos/%s/commits/%s/check-runs" % (full, sha)
        )
        data = response.json() or {}
        runs = data.get("check_runs") if isinstance(data, dict) else None
    except Exception:
        return "unknown"
    if not isinstance(runs, list):
        return "unknown"

    newest = _newest_check(runs)
    if newest is None:
        return None

    status = str(newest.get("status") or "").strip()
    conclusion = str(newest.get("conclusion") or "").strip()
    if status == "completed" and conclusion:
        text = "completed/%s" % conclusion
        output = newest.get("output")
        title = output.get("title") if isinstance(output, dict) else None
        if conclusion == "neutral" and title == checkruns.PAUSED.title:
            text += " · %s" % title
        return text
    return status or None


def _verdict_text(ctx, full, number) -> Optional[str]:
    """The verdict of the newest Hermes review, lowercased, or ``None``."""
    if ctx.gh is None:
        return "unknown"
    try:
        response = ctx.gh.get(
            "/repos/%s/pulls/%d/reviews" % (full, int(number)),
            {"per_page": 100},
        )
        reviews = response.json() or []
    except Exception:
        return "unknown"
    if not isinstance(reviews, list):
        return "unknown"

    newest = None
    newest_id = None
    for item in reviews:
        if not isinstance(item, dict):
            continue
        body = item.get("body")
        if not isinstance(body, str):
            continue
        verdict = render_review.verdict_from_body(body)
        if verdict is None:
            continue
        raw_id = item.get("id")
        try:
            value = int(raw_id)
        except (TypeError, ValueError):
            value = None
        if newest is None or (
            value is not None and (newest_id is None or value > newest_id)
        ):
            newest = verdict
            if value is not None:
                newest_id = value
    if newest is None:
        return None
    return newest.lower()


# -- acknowledgement -----------------------------------------------------
def _react(ctx, repo, full, comment_id) -> None:
    if comment_id is None or ctx.gh is None:
        return
    try:
        ctx.gh.write(
            "POST",
            "/repos/%s/issues/comments/%s/reactions" % (full, comment_id),
            {"content": "+1"},
            summary="react +1 to a PR command on %s" % (full,),
            meta={"repo": repo},
        )
    except Exception as exc:
        _warn(
            ctx,
            "could not react to command comment %s on %s: %s"
            % (comment_id, full, exc),
        )


# -- registration ---------------------------------------------------------
def register_handlers() -> None:
    router.register("issue_comment", handle_issue_comment)
