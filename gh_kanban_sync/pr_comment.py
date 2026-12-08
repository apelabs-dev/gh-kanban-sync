"""Standby comment on a pull request (A4).

Exactly one comment per PR, keyed on a hidden marker and edited in place every
round: a queued line when the round is dispatched, then the outcome when the
review posts or crashes. A burst of pushes therefore edits one comment instead
of posting a new one per push.

The module also reports queued pings for *adopted* PRs (no local state): the
marker survives every edit, so a comment posted before a state loss is found
again on the next write.

Every public entry point is fail-open: GitHub/transport/auth errors and any
other exception are caught, logged once per failure reason per process as a
``pr_comment.unavailable`` warning (a refused edit is
``pr_comment.edit_failed``), and turned into ``None``. The review flow must
never fail because the standby comment did.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from .auth import AuthConfigError, AuthError
from .gh import GitHubError, is_own_bot_comment
from .state import utcnow_iso
from .transport import TransportError

MARKER = "<!-- hermes-review:standby -->"

_WARNED: set[str] = set()
_WARNED_LOCK = threading.Lock()
_LOCK = threading.RLock()

_PENDING_SEP = " · "


def reset_warnings() -> None:
    """Forget the process-wide warning dedupe set (tests only)."""
    with _WARNED_LOCK:
        _WARNED.clear()


# -- small helpers --------------------------------------------------------
def _short_repo(repo) -> str:
    return str(repo or "").strip().rstrip("/").split("/")[-1]


def _full_repo(ctx, repo) -> str:
    text = str(repo or "").strip().rstrip("/")
    if "/" in text:
        return text
    return "%s/%s" % (getattr(ctx.config, "org", ""), text)


def _record_key(repo, number) -> str:
    return "standby_comment:%s#%s" % (_short_repo(repo), int(number))


# Duplicated from prs.py on purpose (D9): prs imports this module, so importing
# the key builders back would create a cycle. The format is part of the shared
# state contract and must not drift.
def _round_key(repo, number) -> str:
    return "pr_round:%s!%s" % (_short_repo(repo), int(number))


def _round_sha_key(repo, number) -> str:
    return "pr_round_sha:%s!%s" % (_short_repo(repo), int(number))


def _int_or_none(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_or_none(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _short_error(exc) -> str:
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return text[:120]


def _reason_key(exc) -> str:
    if isinstance(exc, GitHubError):
        return str(exc.status)
    if isinstance(exc, TransportError):
        return "transport"
    if isinstance(exc, (AuthError, AuthConfigError)):
        return "auth"
    return "error:%s" % type(exc).__name__


def _warn_once(ctx, key: str, message: str, event: str) -> None:
    with _WARNED_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    try:
        ctx.logger.warning(message, extra={"event": event})
    except Exception:
        pass


def _warn_failure(ctx, exc, action: str) -> None:
    _warn_once(
        ctx,
        _reason_key(exc),
        "%s unavailable: %s" % (action, _short_error(exc)),
        "pr_comment.unavailable",
    )


def _debug(ctx, message: str, event: str) -> None:
    try:
        ctx.logger.debug(message, extra={"event": event})
    except Exception:
        pass


# -- rendering ------------------------------------------------------------
def _now(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _clock(now=None) -> str:
    return _now(now).strftime("%H:%M")


def format_duration(seconds) -> str:
    """``12s`` / ``4m12s`` / ``1h04m``."""
    if isinstance(seconds, timedelta):
        total = int(seconds.total_seconds())
    else:
        try:
            total = int(seconds or 0)
        except (TypeError, ValueError):
            total = 0
    if total < 0:
        total = 0
    if total < 60:
        return "%ds" % total
    if total < 3600:
        return "%dm%02ds" % (total // 60, total % 60)
    return "%dh%02dm" % (total // 3600, (total % 3600) // 60)


def _head(sha) -> str:
    text = str(sha or "").strip()
    return text[:7] if text else "?"


def _round(round_no) -> str:
    if round_no is None:
        return "?"
    try:
        return str(int(round_no))
    except (TypeError, ValueError):
        return str(round_no)


def _clean(text) -> str:
    return " ".join(str(text or "").split())


def _body(line: str) -> str:
    return "%s\n%s" % (MARKER, line)


def render_pending(round_no, sha, *, now=None) -> str:
    """The queued line for a round, as the full comment body."""
    line = "🤖 Hermes review · round %s · head %s — queued %s UTC" % (
        _round(round_no),
        _head(sha),
        _clock(now),
    )
    return _body(line)


def render_finished(
    round_no,
    sha,
    verdict,
    *,
    url=None,
    elapsed=None,
    status="finished",
    detail=None,
) -> str:
    """The outcome line for a round, as the full comment body."""
    segments = []
    label = _clean(status) or "finished"
    if elapsed is not None:
        label = "%s in %s" % (label, format_duration(elapsed))
    segments.append(label)

    reason = _clean(detail)
    if reason:
        segments.append(reason)
    else:
        result = _clean(verdict).lower()
        if result:
            segments.append(result)

    link = str(url or "").strip()
    if link:
        segments.append(link)

    line = "🤖 Hermes review · round %s · head %s — %s" % (
        _round(round_no),
        _head(sha),
        _PENDING_SEP.join(segments),
    )
    return _body(line)


def render_status(
    round_no, sha, *, check=None, verdict=None, paused=False, now=None
) -> str:
    """The one-line status (or paused) surface, as the full comment body."""
    segments = [
        "paused" if paused else "status",
        "check %s" % (_clean(check) or "none"),
        "last verdict %s" % (_clean(verdict).lower() or "none"),
    ]
    line = "🤖 Hermes review · round %s · head %s — %s" % (
        _round(round_no),
        _head(sha),
        _PENDING_SEP.join(segments),
    )
    return _body(line)


def render_already_reviewed(round_no, sha, *, verdict=None) -> str:
    """The "nothing new to review" answer, as the full comment body."""
    segments = [
        "already reviewed",
        "last verdict %s" % (_clean(verdict).lower() or "none"),
        "use full review to review it again",
    ]
    line = "🤖 Hermes review · round %s · head %s — %s" % (
        _round(round_no),
        _head(sha),
        _PENDING_SEP.join(segments),
    )
    return _body(line)


def render_already_queued(round_no, sha) -> str:
    """The answer for a head that was already handed to a reviewer, no verdict."""
    segments = [
        "already queued",
        "use full review to review it again",
    ]
    line = "🤖 Hermes review · round %s · head %s — %s" % (
        _round(round_no),
        _head(sha),
        _PENDING_SEP.join(segments),
    )
    return _body(line)


# -- config / state -------------------------------------------------------
def enabled(ctx) -> bool:
    """Whether the standby comment is switched on (default: on)."""
    try:
        reviews = getattr(getattr(ctx, "config", None), "reviews", None)
        return bool(getattr(reviews, "standby_comment", True))
    except Exception:
        return True


def _parse_record(raw) -> Optional[dict]:
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _read_record(ctx, repo, number):
    key = _record_key(repo, number)
    try:
        raw = ctx.state.meta_get(key)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "standby comment state unavailable: %s" % _short_error(exc),
            "pr_comment.unavailable",
        )
        return key, None
    return key, _parse_record(raw)


def _write_record(ctx, key: str, record: dict) -> bool:
    try:
        ctx.state.meta_set(key, json.dumps(record, sort_keys=True))
        return True
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "could not persist standby comment state: %s" % _short_error(exc),
            "pr_comment.unavailable",
        )
        return False


def current_round(ctx, repo, number) -> Optional[int]:
    """The persisted round for this PR, or ``None`` when state is unreadable."""
    try:
        return int(ctx.state.meta_get(_round_key(repo, number), 1) or 1)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "standby comment state unavailable: %s" % _short_error(exc),
            "pr_comment.unavailable",
        )
        return None


def _state_sha(ctx, repo, number) -> Optional[str]:
    try:
        value = ctx.state.meta_get(_round_sha_key(repo, number))
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "standby comment state unavailable: %s" % _short_error(exc),
            "pr_comment.unavailable",
        )
        return None
    return _text_or_none(value)


def _started_at(record: dict) -> Optional[datetime]:
    text = record.get("started_at")
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _now(parsed)


def _elapsed_seconds(record: dict, now=None) -> Optional[int]:
    started = _started_at(record)
    if started is None:
        return None
    seconds = int((_now(now) - started).total_seconds())
    return seconds if seconds >= 0 else 0


# -- transport ------------------------------------------------------------
def _response_data(response) -> dict:
    try:
        data = response.json() or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _comment_id(data: dict) -> Optional[int]:
    return _int_or_none(data.get("id"))


def _since_cursor(updated_at) -> Optional[str]:
    text = _text_or_none(updated_at)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    cursor = parsed.astimezone(timezone.utc) - timedelta(seconds=2)
    return cursor.isoformat(timespec="seconds").replace("+00:00", "Z")


def _find_marker(ctx, full: str, number: int, updated_at=None) -> Optional[dict]:
    """The newest marker comment on the first page, or ``None``."""
    params = {"per_page": 100}
    cursor = _since_cursor(updated_at)
    if cursor:
        params["since"] = cursor
    response = ctx.gh.get(
        "/repos/%s/issues/%d/comments" % (full, int(number)), params
    )
    data = response.json() or []
    if not isinstance(data, list):
        raise ValueError("GitHub returned a non-list comment page")

    login = None
    login_resolved = False
    newest = None
    newest_id: Optional[int] = None
    for item in data:
        if not isinstance(item, dict):
            continue
        body = item.get("body")
        if not isinstance(body, str) or MARKER not in body:
            continue
        if not login_resolved:
            login = ctx.gh.bot_login()
            login_resolved = True
        if not is_own_bot_comment(item, login):
            continue
        comment_id = _int_or_none(item.get("id"))
        if comment_id is None:
            continue
        if newest_id is None or comment_id > newest_id:
            newest = item
            newest_id = comment_id
    return newest


def _build_record(
    previous,
    *,
    comment_id,
    url,
    round_no,
    sha,
    text,
    updated_at,
) -> dict:
    now_iso = utcnow_iso()
    prev = previous if isinstance(previous, dict) else {}
    prev_round = _int_or_none(prev.get("round"))
    prev_sha = _text_or_none(prev.get("sha"))
    prev_started = prev.get("started_at")

    round_unchanged = round_no is None or prev_round == round_no
    sha_unchanged = sha is None or (
        prev_sha is not None and prev_sha == str(sha)
    )
    if prev and prev_started and round_unchanged and sha_unchanged:
        started_at = prev_started
    else:
        started_at = now_iso

    effective_round = round_no
    if effective_round is None:
        effective_round = prev_round if prev_round is not None else 1
    effective_sha = sha if sha is not None else prev_sha

    return {
        "comment_id": comment_id
        if comment_id is not None
        else _int_or_none(prev.get("comment_id")),
        "url": url or prev.get("url"),
        "round": effective_round,
        "sha": effective_sha,
        "text": text,
        "started_at": started_at,
        "updated_at": updated_at or now_iso,
    }


def _result(action: str, record: dict, text: str) -> dict:
    return {
        "action": action,
        "comment_id": record.get("comment_id"),
        "round": record.get("round"),
        "sha": record.get("sha"),
        "text": text,
    }


def _post(
    ctx,
    full: str,
    repo,
    number: int,
    text: str,
    *,
    previous,
    round_no,
    sha,
    action: str = "posted",
):
    try:
        response = ctx.gh.write(
            "POST",
            "/repos/%s/issues/%d/comments" % (full, int(number)),
            {"body": text},
            summary="post Hermes standby comment on %s#%s" % (full, number),
            meta={"repo": _short_repo(repo)},
        )
    except Exception as exc:
        _warn_failure(ctx, exc, "standby comment post")
        return None

    data = _response_data(response)
    comment_id = _comment_id(data)
    record = _build_record(
        previous,
        comment_id=comment_id,
        url=data.get("html_url"),
        round_no=round_no,
        sha=sha,
        text=text,
        updated_at=data.get("updated_at"),
    )
    _write_record(ctx, _record_key(repo, number), record)
    if comment_id is None:
        _warn_once(
            ctx,
            "no-id",
            "GitHub returned no comment id for %s#%s" % (full, number),
            "pr_comment.unavailable",
        )
    return _result(action, record, text)


def _write(
    ctx,
    repo,
    number,
    text,
    *,
    round_no=None,
    sha=None,
    accept_new_head=False,
):
    try:
        if not enabled(ctx):
            return None
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes standby comment not written",
                "pr_comment.unavailable",
            )
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        if not text.startswith(MARKER):
            text = _body(text)

        n = int(number)
        full = _full_repo(ctx, repo)
        requested_round = _int_or_none(round_no)
        requested_sha = _text_or_none(sha)

        with _LOCK:
            key, previous = _read_record(ctx, repo, n)
            prev = previous if isinstance(previous, dict) else None
            prev_round = _int_or_none(prev.get("round")) if prev else None
            prev_sha = _text_or_none(prev.get("sha")) if prev else None

            if (
                requested_round is not None
                and prev_round is not None
                and prev_round > requested_round
            ):
                _debug(
                    ctx,
                    "standby comment is round %s, not %s; dropping stale write"
                    % (prev_round, requested_round),
                    "pr_comment.stale",
                )
                return {"action": "stale"}
            if (
                not accept_new_head
                and requested_sha is not None
                and prev_sha is not None
                and prev_sha != requested_sha
            ):
                # A different head inside the same round is legitimate: a round
                # that never posted a verdict does not advance its number, so
                # A3's supersede re-dispatch writes round N with the new sha.
                # The dispatch ledger decides instead: the write is stale only
                # when the ledger already names a different head.
                ledger_sha = _state_sha(ctx, repo, n)
                if ledger_sha is not None and ledger_sha != requested_sha:
                    _debug(
                        ctx,
                        "standby comment belongs to sha %s, not %s; dropping "
                        "stale write" % (prev_sha, requested_sha),
                        "pr_comment.stale",
                    )
                    return {"action": "stale"}

            if prev is not None and prev.get("text") == text:
                same_round = (
                    requested_round is None or prev_round == requested_round
                )
                same_sha = (
                    requested_sha is None or prev_sha == requested_sha
                )
                if same_round and same_sha:
                    _debug(
                        ctx,
                        "standby comment for %s#%s is unchanged; not writing"
                        % (_short_repo(repo), n),
                        "pr_comment.unchanged",
                    )
                    record = _build_record(
                        prev,
                        comment_id=_int_or_none(prev.get("comment_id")),
                        url=prev.get("url"),
                        round_no=requested_round,
                        sha=requested_sha,
                        text=text,
                        updated_at=prev.get("updated_at"),
                    )
                    return _result("unchanged", record, text)

            effective_round = requested_round
            if effective_round is None:
                effective_round = prev_round
            if effective_round is None:
                effective_round = current_round(ctx, repo, n) or 1
            effective_sha = requested_sha or prev_sha
            if effective_sha is None:
                effective_sha = _state_sha(ctx, repo, n)

            recorded_id = (
                _int_or_none(prev.get("comment_id")) if prev else None
            )
            updated_at = prev.get("updated_at") if prev else None
            search_failed = None
            found = None
            try:
                found = _find_marker(ctx, full, n, updated_at)
            except Exception as exc:
                search_failed = exc
                _warn_failure(ctx, exc, "standby comment search")

            found_id = _comment_id(found) if found else None
            if found_id is not None:
                target = found_id
                if prev is not None and recorded_id != found_id:
                    prev["comment_id"] = target
                    _write_record(ctx, key, prev)
                    _debug(
                        ctx,
                        "adopted standby comment %s for %s#%s"
                        % (target, _short_repo(repo), n),
                        "pr_comment.adopted",
                    )
                if isinstance(found.get("body"), str) and found["body"] == text:
                    record = _build_record(
                        prev,
                        comment_id=target,
                        url=found.get("html_url"),
                        round_no=effective_round,
                        sha=effective_sha,
                        text=text,
                        updated_at=found.get("updated_at"),
                    )
                    _write_record(ctx, key, record)
                    return _result("unchanged", record, text)
            elif recorded_id is not None:
                # The PATCH is the authority on existence; a failed search
                # must not turn an edit into a second comment.
                target = recorded_id
            elif search_failed is not None:
                return None
            else:
                target = None

            if target is None:
                return _post(
                    ctx,
                    full,
                    repo,
                    n,
                    text,
                    previous=prev,
                    round_no=effective_round,
                    sha=effective_sha,
                )

            try:
                response = ctx.gh.write(
                    "PATCH",
                    "/repos/%s/issues/comments/%d" % (full, target),
                    {"body": text},
                    summary="update Hermes standby comment %s on %s#%s"
                    % (target, full, n),
                    meta={"repo": _short_repo(repo)},
                )
            except GitHubError as exc:
                if exc.status == 404:
                    return _post(
                        ctx,
                        full,
                        repo,
                        n,
                        text,
                        previous=prev,
                        round_no=effective_round,
                        sha=effective_sha,
                        action="reposted",
                    )
                if exc.status == 422:
                    _warn_once(
                        ctx,
                        "edit_failed",
                        "standby comment edit refused for %s#%s: %s"
                        % (_short_repo(repo), n, _short_error(exc)),
                        "pr_comment.edit_failed",
                    )
                    return None
                _warn_failure(ctx, exc, "standby comment edit")
                return None
            except Exception as exc:
                _warn_failure(ctx, exc, "standby comment edit")
                return None

            data = _response_data(response)
            comment_id = _comment_id(data) or target
            record = _build_record(
                prev,
                comment_id=comment_id,
                url=data.get("html_url"),
                round_no=effective_round,
                sha=effective_sha,
                text=text,
                updated_at=data.get("updated_at"),
            )
            _write_record(ctx, key, record)
            return _result("edited", record, text)
    except Exception as exc:
        _warn_failure(ctx, exc, "standby comment write")
        return None


def post_hint(ctx, repo, number, text):
    """Post one short hint comment, fail-open.

    A hint is acknowledgement only: it never touches the standby comment, never
    needs its marker, and is a no-op in dry-run or without a GitHub client.
    Returns ``True`` after the POST and ``None`` for a no-op or a failure.
    """
    try:
        if getattr(ctx, "dry_run", False):
            return None
        if ctx.gh is None:
            return None
        if not isinstance(text, str) or not text.strip():
            return None

        full = _full_repo(ctx, repo)
        n = int(number)
        ctx.gh.write(
            "POST",
            "/repos/%s/issues/%d/comments" % (full, n),
            {"body": text},
            summary="post Hermes command hint on %s#%s" % (full, n),
            meta={"repo": _short_repo(repo)},
        )
        return True
    except Exception as exc:
        _warn_once(
            ctx,
            "hint",
            "command hint post unavailable: %s" % _short_error(exc),
            "pr_comment.hint_failed",
        )
        return None


def upsert_standby(
    ctx, repo, number, text, *, round_no=None, sha=None
):
    """Create or edit the standby comment for a dispatched round."""
    return _write(ctx, repo, number, text, round_no=round_no, sha=sha)


def upsert_queued(ctx, repo, number, text, *, round_no, sha):
    """Edit the standby comment to the queued line for a freshly pushed head.

    Written at push time, before the round's dispatch ledger names the new
    head, so the usual "the ledger names another head" stale-write guard is
    waived (the round-number guard still applies). The dispatch later edits the
    same comment again with the ledger in place.
    """
    return _write(
        ctx,
        repo,
        number,
        text,
        round_no=round_no,
        sha=sha,
        accept_new_head=True,
    )


def finalize(ctx, repo, number, text, *, round_no=None, sha=None):
    """Edit the standby comment to its outcome, never posting a second one."""
    return _write(ctx, repo, number, text, round_no=round_no, sha=sha)


def _record_for_text(ctx, repo, number):
    _key, record = _read_record(ctx, repo, number)
    return record if isinstance(record, dict) else {}


def finished_text(ctx, repo, number, verdict, *, url=None, now=None):
    """The finished line for the round recorded in state (no bookkeeping)."""
    try:
        record = _record_for_text(ctx, repo, number)
        round_no = _int_or_none(record.get("round"))
        if round_no is None:
            round_no = current_round(ctx, repo, number)
        sha = _text_or_none(record.get("sha")) or _state_sha(
            ctx, repo, number
        )
        return render_finished(
            round_no,
            sha,
            verdict,
            url=url,
            elapsed=_elapsed_seconds(record, now),
            status="finished",
        )
    except Exception as exc:
        _warn_failure(ctx, exc, "standby comment text")
        return None


def failure_text(ctx, repo, number, reason, *, now=None):
    """The failed line for the round recorded in state (no bookkeeping)."""
    try:
        record = _record_for_text(ctx, repo, number)
        round_no = _int_or_none(record.get("round"))
        if round_no is None:
            round_no = current_round(ctx, repo, number)
        sha = _text_or_none(record.get("sha")) or _state_sha(
            ctx, repo, number
        )
        return render_finished(
            round_no,
            sha,
            None,
            elapsed=_elapsed_seconds(record, now),
            status="failed",
            detail=reason,
        )
    except Exception as exc:
        _warn_failure(ctx, exc, "standby comment text")
        return None


def status_text(
    ctx, repo, number, *, check=None, verdict=None, paused=False
) -> str:
    """The status line for the round/head recorded in state (no bookkeeping)."""
    try:
        record = _record_for_text(ctx, repo, number)
        round_no = _int_or_none(record.get("round"))
        if round_no is None:
            round_no = current_round(ctx, repo, number)
        sha = _text_or_none(record.get("sha")) or _state_sha(
            ctx, repo, number
        )
        return render_status(
            round_no, sha, check=check, verdict=verdict, paused=paused
        )
    except Exception as exc:
        _warn_failure(ctx, exc, "standby comment text")
        return None
