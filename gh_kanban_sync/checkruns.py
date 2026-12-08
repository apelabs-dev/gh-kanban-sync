"""Hermes review check runs (A2).

A dumb transport layer for GitHub check runs. Callers decide the verdict; this
module never guesses. A review that cannot publish a check run is a silent
no-op by design: the PR flow keeps working, and a *required* check on ``main``
that would otherwise be missing is published as ``neutral`` (``unavailable``)
instead of being allowed to block merges.

Every public entry point is fail-open: GitHub/transport/auth errors and any
other exception are caught, logged once per failure reason per process as a
``checkruns.unavailable`` warning, and turned into ``None``. ``verdict_conclusion``
is the one exception: an unknown verdict is a programming error, not a flow
failure, so it raises ``ValueError``.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import Optional

from .auth import AuthConfigError, AuthError
from .gh import GitHubError
from .state import utcnow_iso
from .transport import TransportError

CHECK_NAME = "Hermes review"

_WARNED: set[str] = set()
_WARNED_LOCK = threading.Lock()
_LOCK = threading.RLock()


@dataclass(frozen=True)
class Conclusion:
    conclusion: str  # GitHub conclusion: success | neutral | failure | cancelled
    title: str  # output.title on completion


CRASHED = Conclusion("failure", "Review failed")
CANCELLED = Conclusion("cancelled", "Review cancelled")
UNAVAILABLE = Conclusion("neutral", "Review unavailable")
PAUSED = Conclusion("neutral", "Review paused")
SKIPPED = Conclusion("neutral", "Review skipped — small PR, author opted out")
MERGED = Conclusion("neutral", "Review not run — PR merged")
RELEASE = Conclusion("neutral", "Review not run — release PR")

# The one verdict table: normalise to a Conclusion here, never branch elsewhere.
_VERDICTS = {
    "ship": Conclusion("success", "Finished · ship"),
    "ship with nits": Conclusion("success", "Finished · ship with nits"),
    "changes requested": Conclusion("neutral", "Finished · changes needed"),
    "changes needed": Conclusion("neutral", "Finished · changes needed"),
    "blocked": Conclusion("neutral", "Finished · changes needed"),
}


def _configured_map(ctx) -> Optional[dict]:
    """``reviews.verdict_map`` as ``{normalised verdict: conclusion}``.

    ``None`` means the install did not override anything and the built-in table
    applies. The override changes the *conclusion* only: the run title stays the
    one this module publishes for that verdict, so a configured map cannot make
    the check say something different from the review card.
    """
    reviews = getattr(getattr(ctx, "config", None), "reviews", None)
    pairs = getattr(reviews, "verdict_map", None)
    if not pairs:
        return None
    table = {}
    for verdict, conclusion in pairs:
        key = " ".join(str(verdict or "").strip().lower().split())
        if key:
            table[key] = conclusion
    return table or None


def verdict_conclusion(verdict, table=None) -> Conclusion:
    """Map a review verdict onto a check-run conclusion.

    Case/whitespace-insensitive and alias-aware (``changes requested`` and
    ``blocked`` both land on the review card's ``Changes needed`` row).
    ``table`` optionally overrides the conclusion per verdict.
    """
    key = " ".join(str(verdict or "").strip().lower().split())
    override = (table or {}).get(key)
    if override:
        base = _VERDICTS.get(key)
        title = base.title if base is not None else "Finished · %s" % key
        return Conclusion(override, title)
    try:
        return _VERDICTS[key]
    except KeyError:
        raise ValueError(
            "unknown review verdict %r (known: %s)"
            % (verdict, ", ".join(sorted(_VERDICTS)))
        )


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
    return "check_run:%s#%s" % (_short_repo(repo), int(number))


def _normalized_repo(value) -> str:
    return str(value or "").strip().strip("/").lower()


def _record_owner_matches(ctx, repo, record: dict) -> bool:
    """Whether *record* belongs to this command's full ``org/name`` repo.

    A record written before the owner was stored has no ``repo`` field; it is
    legacy and stays readable so an in-flight round is not stranded. A record
    whose ``repo`` field is present must match exactly (case-insensitive,
    qualified form): the state key itself uses only the short repo name, so
    without this check a same-named repository under another owner would be
    trusted.
    """
    stored = record.get("repo")
    if stored is None:
        return True
    if not isinstance(stored, str):
        return False
    return _normalized_repo(stored) == _normalized_repo(
        _full_repo(ctx, repo)
    )


def _queued_key(repo, number) -> str:
    # Deliberately NOT under the ``check_run:`` prefix: ``pending()`` and
    # ``_find_record()`` scan that prefix for the round's own record, and the
    # push-time queued run must never be mistaken for (or overwrite) the
    # in-flight round's record.
    return "check_run_queued:%s#%s" % (_short_repo(repo), int(number))


def _paused_key(repo, number) -> str:
    return "check_run_paused:%s#%s" % (_short_repo(repo), int(number))


def _skipped_key(repo, number) -> str:
    return "check_run_skipped:%s#%s" % (_short_repo(repo), int(number))


def _release_key(repo, number) -> str:
    return "check_run_release:%s#%s" % (_short_repo(repo), int(number))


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


def _warn_once(ctx, key: str, message: str) -> None:
    with _WARNED_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    try:
        ctx.logger.warning(
            message, extra={"event": "checkruns.unavailable"}
        )
    except Exception:
        pass


def _warn_failure(ctx, exc, action: str) -> None:
    _warn_once(
        ctx,
        _reason_key(exc),
        "%s unavailable: %s" % (action, _short_error(exc)),
    )


def _debug(ctx, message: str, event: str) -> None:
    try:
        ctx.logger.debug(message, extra={"event": event})
    except Exception:
        pass


def _parse_record(raw) -> Optional[dict]:
    if not raw:
        return None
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
            "check-run state unavailable: %s" % _short_error(exc),
        )
        return key, None
    record = _parse_record(raw)
    if record is not None and not _record_owner_matches(ctx, repo, record):
        _debug(
            ctx,
            "%s belongs to another repo owner; not using it for %s"
            % (key, _full_repo(ctx, repo)),
            "checkruns.owner_mismatch",
        )
        return key, None
    return key, record


def _write_record(ctx, key: str, record: dict) -> bool:
    try:
        ctx.state.meta_set(key, json.dumps(record, sort_keys=True))
        return True
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "could not persist check-run state: %s" % _short_error(exc),
        )
        return False


def _find_record(ctx, repo, check_id):
    """The persisted record whose ``check_id`` matches, without touching others."""
    prefix = "check_run:%s#" % _short_repo(repo)
    try:
        items = ctx.state.meta_items(prefix)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "check-run state unavailable: %s" % _short_error(exc),
        )
        return None, None
    for key, raw in items:
        record = _parse_record(raw)
        if record is None:
            continue
        if str(record.get("check_id")) == str(check_id):
            return key, record
    return None, None


def pending(ctx, repo) -> list[tuple[int, dict]]:
    """Every unfinished check-run record for *repo*, as ``(number, record)``.

    Records without a sha are skipped: a run that never learned its head cannot
    be matched to a posted review. State failures are warned once and treated
    as "nothing pending" (fail-open, like every other entry point here).
    """
    prefix = "check_run:%s#" % _short_repo(repo)
    try:
        items = ctx.state.meta_items(prefix)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "check-run state unavailable: %s" % _short_error(exc),
        )
        return []

    records = []
    for key, raw in items:
        record = _parse_record(raw)
        if record is None or record.get("completed"):
            continue
        if not record.get("sha"):
            continue
        try:
            number = int(str(key).split("#", 1)[1])
        except (IndexError, ValueError):
            continue
        records.append((number, record))
    return records


def round_card_id(ctx, repo, number) -> Optional[str]:
    """The review card recorded for this PR's round, or ``None``.

    Read from the persisted ``check_run:<repo>#<number>`` record, which
    :func:`start` (and :func:`_adopt_queued`) write with the round's card id.
    ``None`` means there is no record, it is unreadable, or it carries no card
    — callers must not treat that as "the card is finished".
    """
    _key, record = _read_record(ctx, repo, number)
    if record is None:
        return None
    card = record.get("card_id")
    return str(card) if card else None


def round_record(ctx, repo, number) -> Optional[dict]:
    """The persisted ``check_run:<repo>#<n>`` record, or ``None``.

    Public read helper for callers that must bind a conclusion to the round
    and check id they reviewed. Unreadable/absent state is ``None``; callers
    must not treat that as a completed record.
    """
    _key, record = _read_record(ctx, repo, number)
    return record


_ROUND_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
_ROUND_CARD_RE = re.compile(r"t_[0-9a-fA-F]+")


def _valid_round_binding(record: dict) -> bool:
    """Whether *record* carries the fields a post binds a round to."""
    round_no = record.get("round_no")
    if isinstance(round_no, bool) or not isinstance(round_no, int):
        return False
    sha = record.get("sha")
    if not isinstance(sha, str) or _ROUND_SHA_RE.fullmatch(sha) is None:
        return False
    card_id = record.get("card_id")
    if card_id is not None and (
        not isinstance(card_id, str)
        or _ROUND_CARD_RE.fullmatch(card_id) is None
    ):
        return False
    return True


def read_round_record(ctx, repo, number) -> tuple[str, Optional[dict]]:
    """``("ok" | "absent" | "malformed", record)`` for this PR's round.

    :func:`round_record` collapses every failure to ``None``, which callers
    cannot tell apart from "this PR has no round yet". A security guard that
    binds a review card to the round must: a state read error, an empty or
    whitespace-only stored value, unparseable raw JSON, a non-object record,
    or a record whose ``round_no``, ``sha`` or ``card_id`` has the wrong type
    or shape is **malformed**, never absent. Only a genuinely unset value
    (``None``) is absent.

    The state key carries only the short repo name, so a record whose ``repo``
    field names a different owner (full ``org/name``) is malformed too. A
    record written before this field existed has no ``repo``: it is legacy and
    is accepted, so an in-flight round is not stranded by the deploy.
    """
    key = _record_key(repo, number)
    try:
        raw = ctx.state.meta_get(key)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "check-run state unavailable: %s" % _short_error(exc),
        )
        return "malformed", None
    if raw is None:
        return "absent", None
    if not isinstance(raw, str) or not raw.strip():
        return "malformed", None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return "malformed", None
    if not isinstance(record, dict):
        return "malformed", None
    if not _valid_round_binding(record):
        return "malformed", None
    if not _record_owner_matches(ctx, repo, record):
        return "malformed", None
    return "ok", record


def _record_summary(record: dict, reason: str) -> str:
    round_no = record.get("round_no")
    return "Hermes review — card %s · round %s · %s" % (
        record.get("card_id") or "unassigned",
        "?" if round_no is None else round_no,
        reason or "concluded",
    )


def _fallback_summary(ctx, repo, number, reason: str) -> str:
    card = "unassigned"
    round_no = "?"
    short = _short_repo(repo)
    try:
        entity = ctx.state.get_entity(short, "pr", int(number))
        if entity is not None and entity.card_id:
            card = entity.card_id
    except Exception:
        pass
    try:
        round_no = ctx.state.meta_get(
            "pr_round:%s#%s" % (short, int(number)), "?"
        ) or "?"
    except Exception:
        pass
    return "Hermes review — card %s · round %s · %s" % (
        card,
        round_no,
        reason or "review unavailable",
    )


def _check_id_from(response):
    try:
        data = response.json() or {}
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    check_id = data.get("id")
    if check_id is None:
        return None
    try:
        return int(check_id)
    except (TypeError, ValueError):
        return None


# -- transport ------------------------------------------------------------
def _queued_output(sha, rnd, card_id) -> dict:
    return {
        "title": "Review queued · round %s" % rnd,
        "summary": "Hermes review — card %s · round %s · head %s"
        % (card_id or "unassigned", rnd, sha),
    }


def _queued_payload(full, number, sha, rnd, card_id) -> dict:
    return {
        "name": CHECK_NAME,
        "head_sha": sha,
        "status": "in_progress",
        "started_at": utcnow_iso(),
        "details_url": "https://github.com/%s/pull/%s" % (full, number),
        "output": _queued_output(sha, rnd, card_id),
    }


def start(
    ctx, repo, number, sha, round_no, *, card_id=None
) -> Optional[int]:
    """POST an in-progress check run for *sha*; persist its id for finishing.

    A run already published for *sha* at push time (:func:`publish_queued`) is
    adopted instead of posting a second ``Hermes review`` run on the head.
    """
    try:
        if not sha:
            return None
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not started",
            )
            return None

        full = _full_repo(ctx, repo)
        n = int(number)
        rnd = int(round_no or 1)
        adopted = _adopt_queued(ctx, repo, n, sha, rnd, card_id)
        if adopted is not None:
            return adopted
        payload = _queued_payload(full, n, sha, rnd, card_id)
        response = ctx.gh.write(
            "POST",
            "/repos/%s/check-runs" % full,
            payload,
            summary="start Hermes review check on %s#%s" % (full, n),
            meta={"repo": _short_repo(repo)},
        )
        check_id = _check_id_from(response)
        if check_id is None:
            _warn_once(
                ctx,
                "no-id",
                "GitHub returned no check-run id for %s#%s" % (full, n),
            )
            return None

        record = {
            "check_id": check_id,
            "sha": sha,
            "round_no": rnd,
            "card_id": card_id,
            "repo": _full_repo(ctx, repo),
            "completed": False,
        }
        _write_record(ctx, _record_key(repo, n), record)
        return check_id
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review check start")
        return None


def finish(
    ctx, repo, check_id, *, conclusion, title, summary
) -> Optional[int]:
    """PATCH exactly *check_id* to completed; never consult another id."""
    try:
        if check_id is None:
            return None
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not finished",
            )
            return None

        check_id = int(check_id)
        with _LOCK:
            key, record = _find_record(ctx, repo, check_id)
            if record is not None and record.get("completed"):
                _debug(
                    ctx,
                    "check run %s is already completed; not patching again"
                    % (check_id,),
                    "checkruns.already_completed",
                )
                return None

            full = _full_repo(ctx, repo)
            payload = {
                "status": "completed",
                "conclusion": conclusion,
                "completed_at": utcnow_iso(),
                "output": {"title": title, "summary": summary},
            }
            ctx.gh.write(
                "PATCH",
                "/repos/%s/check-runs/%s" % (full, check_id),
                payload,
                summary="finish Hermes review check %s on %s"
                % (check_id, full),
                meta={"repo": _short_repo(repo)},
            )
            if record is not None:
                record["completed"] = True
                _write_record(ctx, key, record)
            return check_id
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review check finish")
        return None


def _revise_completed(
    ctx, repo, record: dict, conclusion: Conclusion, reason: str
) -> Optional[int]:
    """Re-conclude an already completed run with a superseding verdict.

    A second review on one head is the round's last word, so the first attempt
    must not stay in ``output``. GitHub's "Update a check run" endpoint accepts
    ``status``/``conclusion``/``output`` on an existing run, completed
    included, so this PATCHes the run the first verdict concluded instead of
    leaving it frozen. Caller holds ``_LOCK``.
    """
    check_id = record.get("check_id")
    if check_id is None:
        return None
    full = _full_repo(ctx, repo)
    ctx.gh.write(
        "PATCH",
        "/repos/%s/check-runs/%s" % (full, check_id),
        {
            "status": "completed",
            "conclusion": conclusion.conclusion,
            "completed_at": utcnow_iso(),
            "output": {
                "title": conclusion.title,
                "summary": _record_summary(record, reason),
            },
        },
        summary="re-conclude Hermes review check %s on %s"
        % (check_id, full),
        meta={"repo": _short_repo(repo)},
    )
    return int(check_id)


# -- push-time queued run -------------------------------------------------
_SUPERSEDED_REASON = "review cancelled: superseded by a newer push (gh-sync)"


def _clear_queued(ctx, repo, number) -> None:
    try:
        ctx.state.conn.execute(
            "DELETE FROM meta WHERE key=?", (_queued_key(repo, number),)
        )
    except Exception as exc:
        _debug(
            ctx,
            "could not clear the queued check record for %s#%s: %s"
            % (_short_repo(repo), number, exc),
            "checkruns.queued_clear_failed",
        )


def _patch_queued_output(ctx, repo, check_id, sha, rnd, card_id) -> bool:
    full = _full_repo(ctx, repo)
    try:
        ctx.gh.write(
            "PATCH",
            "/repos/%s/check-runs/%s" % (full, check_id),
            {"output": _queued_output(sha, rnd, card_id)},
            summary="refresh queued Hermes review check %s on %s"
            % (check_id, full),
            meta={"repo": _short_repo(repo)},
        )
        return True
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review queued check refresh")
        return False


def _finish_queued(
    ctx,
    repo,
    number,
    conclusion: Conclusion,
    reason: str,
    *,
    only_sha=None,
    except_sha=None,
) -> Optional[int]:
    """Conclude the unfinished push-time run, if it matches the sha filters.

    Caller holds ``_LOCK`` and has checked ``ctx.gh``/``dry_run``.
    """
    key = _queued_key(repo, number)
    record = _read_once_record(ctx, key)
    if record is None or record.get("completed"):
        return None
    sha = record.get("sha")
    if only_sha is not None and sha != only_sha:
        return None
    if except_sha is not None and sha == except_sha:
        return None
    check_id = record.get("check_id")
    if check_id is None:
        return None
    full = _full_repo(ctx, repo)
    ctx.gh.write(
        "PATCH",
        "/repos/%s/check-runs/%s" % (full, check_id),
        {
            "status": "completed",
            "conclusion": conclusion.conclusion,
            "completed_at": utcnow_iso(),
            "output": {
                "title": conclusion.title,
                "summary": _record_summary(record, reason),
            },
        },
        summary="conclude queued Hermes review check %s on %s"
        % (check_id, full),
        meta={"repo": _short_repo(repo)},
    )
    record["completed"] = True
    _write_record(ctx, key, record)
    return int(check_id)


def publish_queued(
    ctx, repo, number, sha, round_no, *, card_id=None
) -> Optional[int]:
    """Post (or refresh) the queued ``Hermes review`` run for a fresh push.

    Called when a round is *armed*, before the coalesce window ends. The run is
    recorded under its own key so it never touches the in-flight round's
    record. It is idempotent per head: a repeat for the same *sha* reuses the
    run (refreshing its round/card text only when they changed), and a run left
    from an older head is concluded as superseded first. The later round fire
    adopts it through :func:`start`. Never raises; ``None`` means nothing was
    published (dry-run, no client, a failed call).
    """
    try:
        if not sha:
            return None
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not queued",
            )
            return None

        n = int(number)
        rnd = int(round_no or 1)
        full = _full_repo(ctx, repo)
        key = _queued_key(repo, n)
        with _LOCK:
            try:
                _finish_queued(
                    ctx,
                    repo,
                    n,
                    CANCELLED,
                    _SUPERSEDED_REASON,
                    except_sha=sha,
                )
            except Exception as exc:
                _warn_failure(ctx, exc, "Hermes review queued check cancel")

            record = _read_once_record(ctx, key)
            if (
                record is not None
                and not record.get("completed")
                and record.get("sha") == sha
                and record.get("check_id") is not None
            ):
                card = card_id or record.get("card_id")
                if record.get("round_no") != rnd or record.get("card_id") != card:
                    _patch_queued_output(
                        ctx, repo, record["check_id"], sha, rnd, card
                    )
                    record["round_no"] = rnd
                    record["card_id"] = card
                    _write_record(ctx, key, record)
                return int(record["check_id"])

            _key, main = _read_record(ctx, repo, n)
            if (
                main is not None
                and not main.get("completed")
                and main.get("sha") == sha
                and main.get("check_id") is not None
            ):
                # A round already runs this head and owns a live run for it.
                return int(main["check_id"])

            response = ctx.gh.write(
                "POST",
                "/repos/%s/check-runs" % full,
                _queued_payload(full, n, sha, rnd, card_id),
                summary="queue Hermes review check on %s#%s" % (full, n),
                meta={"repo": _short_repo(repo)},
            )
            check_id = _check_id_from(response)
            if check_id is None:
                _warn_once(
                    ctx,
                    "no-id",
                    "GitHub returned no check-run id for %s#%s" % (full, n),
                )
                return None
            _write_record(
                ctx,
                key,
                {
                    "check_id": check_id,
                    "sha": sha,
                    "round_no": rnd,
                    "card_id": card_id,
                    "completed": False,
                },
            )
            return check_id
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review check queue")
        return None


def _adopt_queued(ctx, repo, number, sha, rnd, card_id) -> Optional[int]:
    """Turn the push-time run for *sha* into the round's own run.

    Moves it under the round's ``check_run:`` record (so a verdict can conclude
    it) and refreshes its round/card text if the dispatch differs from the
    push-time guess. A run left from another head is concluded as superseded.
    Returns the adopted check id, or ``None`` when there is nothing to adopt.
    """
    with _LOCK:
        try:
            _finish_queued(
                ctx,
                repo,
                number,
                CANCELLED,
                _SUPERSEDED_REASON,
                except_sha=sha,
            )
        except Exception as exc:
            _warn_failure(ctx, exc, "Hermes review queued check cancel")

        record = _read_once_record(ctx, _queued_key(repo, number))
        if (
            record is None
            or record.get("completed")
            or record.get("sha") != sha
            or record.get("check_id") is None
        ):
            return None

        check_id = int(record["check_id"])
        card = card_id or record.get("card_id")
        if record.get("round_no") != rnd or record.get("card_id") != card:
            _patch_queued_output(ctx, repo, check_id, sha, rnd, card)
        _write_record(
            ctx,
            _record_key(repo, number),
            {
                "check_id": check_id,
                "sha": sha,
                "round_no": rnd,
                "card_id": card,
                "repo": _full_repo(ctx, repo),
                "completed": False,
            },
        )
        _clear_queued(ctx, repo, number)
        return check_id


def conclude_queued(
    ctx, repo, number, conclusion: Conclusion, reason, *, only_sha=None
) -> Optional[int]:
    """Conclude the push-time run when no round will run (pause, skip, draft).

    Never raises; ``None`` means there was no unfinished queued run.
    """
    try:
        if ctx.dry_run or ctx.gh is None:
            return None
        with _LOCK:
            return _finish_queued(
                ctx, repo, number, conclusion, reason, only_sha=only_sha
            )
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review queued check conclusion")
        return None


def cancel_queued(
    ctx, repo, number, reason, *, only_sha=None
) -> Optional[int]:
    return conclude_queued(
        ctx,
        repo,
        number,
        CANCELLED,
        "review cancelled: %s" % (reason or "no round will run"),
        only_sha=only_sha,
    )


# -- concluding helpers ---------------------------------------------------
def _single_shot(
    ctx, repo, number, conclusion, reason, expected_sha
) -> Optional[int]:
    sha = expected_sha
    if not sha:
        try:
            entity = ctx.state.get_entity(
                _short_repo(repo), "pr", int(number)
            )
            sha = entity.last_head_sha if entity is not None else None
        except Exception as exc:
            _warn_once(
                ctx,
                "state",
                "check-run state unavailable: %s" % _short_error(exc),
            )
            sha = None
    if not sha:
        return None

    full = _full_repo(ctx, repo)
    payload = {
        "name": CHECK_NAME,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion.conclusion,
        "completed_at": utcnow_iso(),
        "details_url": "https://github.com/%s/pull/%s" % (full, number),
        "output": {
            "title": conclusion.title,
            "summary": _fallback_summary(ctx, repo, number, reason),
        },
    }
    response = ctx.gh.write(
        "POST",
        "/repos/%s/check-runs" % full,
        payload,
        summary="publish %s check on %s#%s"
        % (conclusion.title, full, number),
        meta={"repo": _short_repo(repo)},
    )
    check_id = _check_id_from(response)
    if check_id is None:
        _warn_once(
            ctx,
            "no-id",
            "GitHub returned no check-run id for %s#%s" % (full, number),
        )
        return None
    return check_id


def _conclude(
    ctx,
    repo,
    number,
    conclusion: Conclusion,
    *,
    expected_sha=None,
    expected_round=None,
    expected_check_id=None,
    reason: str,
    create_if_missing: bool = False,
    revise: bool = False,
) -> Optional[int]:
    """PATCH this round's run only when the evidence still matches.

    The REAL binding is report ``head_sha`` == dispatched/ledger sha == live
    head, plus the round number: ``post_review`` refuses before this call when
    they disagree. ``expected_check_id`` is not that binding — it comes from
    the same record re-read here and only proves the record was not swapped
    between the guard read and this locked re-read. A same-record consistency
    check, nothing more.
    """
    try:
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not concluded",
            )
            return None

        with _LOCK:
            _key, record = _read_record(ctx, repo, number)
            if record is None:
                if not create_if_missing:
                    _debug(
                        ctx,
                        "no persisted check run for %s#%s; not concluding"
                        % (_short_repo(repo), number),
                        "checkruns.no_record",
                    )
                    return None
                return _single_shot(
                    ctx, repo, number, conclusion, reason, expected_sha
                )

            if expected_round is not None:
                if record.get("round_no") != int(expected_round):
                    _debug(
                        ctx,
                        "check run %s belongs to round %s, not %s; dropping "
                        "conclusion"
                        % (
                            record.get("check_id"),
                            record.get("round_no"),
                            expected_round,
                        ),
                        "checkruns.round_mismatch",
                    )
                    return None
            if expected_check_id is not None and str(
                record.get("check_id")
            ) != str(expected_check_id):
                _debug(
                    ctx,
                    "check run %s is not the reviewed run %s; dropping "
                    "conclusion"
                    % (record.get("check_id"), expected_check_id),
                    "checkruns.check_id_mismatch",
                )
                return None

            if record.get("completed"):
                if (
                    revise
                    and expected_sha is not None
                    and record.get("sha") == expected_sha
                    and (
                        expected_round is None
                        or record.get("round_no") == int(expected_round)
                    )
                    and (
                        expected_check_id is None
                        or str(record.get("check_id"))
                        == str(expected_check_id)
                    )
                ):
                    # A second verdict on this head supersedes the first: the
                    # check must say what the round ended up concluding.
                    return _revise_completed(
                        ctx, repo, record, conclusion, reason
                    )
                _debug(
                    ctx,
                    "check run %s is already completed; not concluding again"
                    % (record.get("check_id"),),
                    "checkruns.already_completed",
                )
                return None
            if expected_sha is not None and record.get("sha") != expected_sha:
                _debug(
                    ctx,
                    "check run %s belongs to sha %s, not %s; dropping stale "
                    "conclusion" % (
                        record.get("check_id"),
                        record.get("sha"),
                        expected_sha,
                    ),
                    "checkruns.stale",
                )
                return None

            check_id = record.get("check_id")
            if check_id is None:
                return None
            return finish(
                ctx,
                repo,
                check_id,
                conclusion=conclusion.conclusion,
                title=conclusion.title,
                summary=_record_summary(record, reason),
            )
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review check conclusion")
        return None


def conclude_verdict(
    ctx,
    repo,
    number,
    verdict,
    *,
    expected_sha=None,
    expected_round=None,
    expected_check_id=None,
    revise=False,
) -> Optional[int]:
    try:
        conclusion = verdict_conclusion(verdict, table=_configured_map(ctx))
    except ValueError:
        _warn_once(
            ctx,
            "verdict",
            "unknown review verdict %r; check run left unchanged" % (verdict,),
        )
        return None
    return _conclude(
        ctx,
        repo,
        number,
        conclusion,
        expected_sha=expected_sha,
        expected_round=expected_round,
        expected_check_id=expected_check_id,
        reason="verdict %s" % str(verdict).strip(),
        revise=bool(revise),
    )


def conclude_crashed(
    ctx, repo, number, reason, *, expected_sha=None
) -> Optional[int]:
    return _conclude(
        ctx,
        repo,
        number,
        CRASHED,
        expected_sha=expected_sha,
        reason="review crashed: %s" % (reason or "unknown error"),
    )


def conclude_unavailable(
    ctx,
    repo,
    number,
    reason,
    *,
    expected_sha=None,
    create_if_missing: bool = True,
) -> Optional[int]:
    return _conclude(
        ctx,
        repo,
        number,
        UNAVAILABLE,
        expected_sha=expected_sha,
        reason="review unavailable: %s" % (reason or "unknown error"),
        create_if_missing=create_if_missing,
    )


def conclude_cancelled(
    ctx,
    repo,
    number,
    reason,
    *,
    expected_sha=None,
    expected_round=None,
    expected_check_id=None,
) -> Optional[int]:
    return _conclude(
        ctx,
        repo,
        number,
        CANCELLED,
        expected_sha=expected_sha,
        expected_round=expected_round,
        expected_check_id=expected_check_id,
        reason="review cancelled: %s" % (reason or "unknown error"),
    )


def _list_review_runs(ctx, repo, sha) -> list:
    """Every Hermes review run on *sha* (the check-name filtered listing).

    ``filter=all`` is required: the endpoint defaults to ``latest``, which
    returns only one run per name and would leave an older in-flight round
    hanging when the PR closes.
    """
    full = _full_repo(ctx, repo)
    response = ctx.gh.get(
        "/repos/%s/commits/%s/check-runs" % (full, sha),
        {"check_name": CHECK_NAME, "filter": "all", "per_page": 100},
    )
    data = response.json() or {}
    runs = data.get("check_runs") if isinstance(data, dict) else data
    return [run for run in (runs or []) if isinstance(run, dict)]


def _patch_closed(ctx, repo, check_id, conclusion, summary) -> int:
    full = _full_repo(ctx, repo)
    payload = {
        "status": "completed",
        "conclusion": conclusion.conclusion,
        "completed_at": utcnow_iso(),
        "output": {"title": conclusion.title, "summary": summary},
    }
    ctx.gh.write(
        "PATCH",
        "/repos/%s/check-runs/%s" % (full, check_id),
        payload,
        summary="conclude Hermes review check %s on %s" % (check_id, full),
        meta={"repo": _short_repo(repo)},
    )
    return int(check_id)


def _mark_completed(ctx, repo, check_id) -> None:
    key, record = _find_record(ctx, repo, check_id)
    if record is None:
        return
    record["completed"] = True
    _write_record(ctx, key, record)


def conclude_pr_closed(
    ctx,
    repo,
    number,
    *,
    reason,
    expected_sha=None,
    merged=False,
) -> Optional[int]:
    """Close out the check lane for a closed PR. Never raises.

    Finishes the persisted round when one is still in progress, then sweeps
    every ``Hermes review`` run left non-completed on the head sha. When GitHub
    has no run at all, publishes one completed run so a required check is never
    missing on a closed PR.
    """
    conclusion = MERGED if merged else CANCELLED
    try:
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not concluded",
            )
            return None

        n = int(number)
        with _LOCK:
            key, record = _read_record(ctx, repo, n)
            sha = expected_sha
            if not sha and record is not None:
                sha = record.get("sha")
            if not sha:
                try:
                    entity = ctx.state.get_entity(
                        _short_repo(repo), "pr", n
                    )
                    sha = entity.last_head_sha if entity is not None else None
                except Exception as exc:
                    _warn_once(
                        ctx,
                        "state",
                        "check-run state unavailable: %s" % _short_error(exc),
                    )
                    sha = None
            if not sha:
                return None

            concluded = None
            try:
                # The push-time queued run (any head) ends with the PR.
                concluded = _finish_queued(
                    ctx, repo, n, conclusion, reason
                )
            except Exception as exc:
                _warn_failure(ctx, exc, "Hermes review queued check close-out")
            if (
                record is not None
                and not record.get("completed")
                and record.get("sha") == sha
                and record.get("check_id") is not None
            ):
                check_id = record.get("check_id")
                concluded = _patch_closed(
                    ctx,
                    repo,
                    check_id,
                    conclusion,
                    _record_summary(record, reason),
                )
                record["completed"] = True
                _write_record(ctx, key, record)

            try:
                runs = _list_review_runs(ctx, repo, sha)
            except Exception as exc:
                _warn_failure(ctx, exc, "Hermes review check listing")
                return concluded

            for run in runs:
                if str(run.get("status") or "").lower() == "completed":
                    continue
                try:
                    run_id = int(run.get("id"))
                except (TypeError, ValueError):
                    continue
                if concluded is not None and run_id == concluded:
                    continue
                _patch_closed(
                    ctx,
                    repo,
                    run_id,
                    conclusion,
                    _fallback_summary(ctx, repo, n, reason),
                )
                _mark_completed(ctx, repo, run_id)
                if concluded is None:
                    concluded = run_id

            if not runs and concluded is None:
                return _single_shot(
                    ctx, repo, n, conclusion, reason, sha
                )
            return concluded
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review check close-out")
        return None


# -- paused / skipped surface (A5) ---------------------------------------
def _read_once_record(ctx, key):
    try:
        raw = ctx.state.meta_get(key)
    except Exception as exc:
        _warn_once(
            ctx,
            "state",
            "check-run state unavailable: %s" % _short_error(exc),
        )
        return None
    return _parse_record(raw)


def _read_paused(ctx, repo, number):
    return _read_once_record(ctx, _paused_key(repo, number))


def _publish_once(
    ctx, repo, number, sha, conclusion, reason, key_fn, what
) -> Optional[int]:
    """POST one completed run for *sha*, deduped on ``key_fn(repo, number)``.

    The review round's own ``check_run:<repo>#<number>`` record is never
    written here: it belongs to the round, and a verdict must still be able to
    conclude it.
    """
    try:
        if not sha:
            try:
                entity = ctx.state.get_entity(
                    _short_repo(repo), "pr", int(number)
                )
            except Exception:
                entity = None
            sha = entity.last_head_sha if entity is not None else None
        if not sha:
            return None
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; %s review check not published"
                % what,
            )
            return None

        n = int(number)
        key = key_fn(repo, n)
        with _LOCK:
            record = _read_once_record(ctx, key)
            if record is not None and str(record.get("sha")) == str(sha):
                check_id = record.get("check_id")
                if check_id is not None:
                    try:
                        return int(check_id)
                    except (TypeError, ValueError):
                        return None

            check_id = _single_shot(ctx, repo, n, conclusion, reason, sha)
            if check_id is None:
                return None
            try:
                ctx.state.meta_set(
                    key,
                    json.dumps(
                        {"sha": str(sha), "check_id": check_id},
                        sort_keys=True,
                    ),
                )
            except Exception as exc:
                _warn_once(
                    ctx,
                    "state",
                    "could not persist %s check state: %s"
                    % (what, _short_error(exc)),
                )
            return check_id
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review %s check" % what)
        return None


def publish_paused(
    ctx, repo, number, sha, *, round_no=None
) -> Optional[int]:
    """POST one completed neutral ``Review paused`` run for *sha*.

    Dedupes on ``check_run_paused:<repo>#<number>`` so a repeated pause or a
    repeated push on the same head cannot spam runs.
    """
    return _publish_once(
        ctx, repo, number, sha, PAUSED, "review paused", _paused_key, "paused"
    )


def publish_skipped(
    ctx, repo, number, sha, *, reason="review skipped"
) -> Optional[int]:
    """POST one completed neutral ``Review skipped`` run for *sha*.

    The small-PR author opt-out (``reviews.skip``). Dedupes on
    ``check_run_skipped:<repo>#<number>`` per head, so a repeated event for the
    same head cannot spam runs while every new skipped head still gets the
    required ``Hermes review`` context.
    """
    return _publish_once(
        ctx, repo, number, sha, SKIPPED, reason, _skipped_key, "skipped"
    )


def publish_release(ctx, repo, number, sha, *, reason) -> Optional[int]:
    """POST one completed neutral ``Review not run — release PR`` run for *sha*.

    Only the release-PR check path (``prs.release_check``) calls this, and only
    after every guard has passed. Dedupes on ``check_run_release:<repo>#<number>``
    per head, so a regenerated head (new sha) gets its own run.
    """
    return _publish_once(
        ctx, repo, number, sha, RELEASE, reason, _release_key, "release"
    )


def review_run_exists(ctx, repo, sha) -> bool:
    """True when a ``Hermes review`` run already exists on *sha*, in any state.

    Reads GitHub, so it raises when the listing fails; callers fail closed.
    """
    return bool(_list_review_runs(ctx, repo, sha))


def conclude_paused(
    ctx, repo, number, reason="review paused", *, expected_sha=None
) -> Optional[int]:
    """Conclude the in-flight round as paused, or publish a paused run.

    A completed record is never downgraded: a verdict already on the head is
    the last word until a new round starts.
    """
    try:
        if ctx.dry_run:
            return None
        if ctx.gh is None:
            _warn_once(
                ctx,
                "no-client",
                "GitHub App not configured; Hermes review check not concluded",
            )
            return None

        with _LOCK:
            # A push-time queued run on this head becomes the paused run (no
            # second ``Hermes review`` run on the sha); one left from an older
            # head is superseded.
            if expected_sha is not None:
                _finish_queued(
                    ctx,
                    repo,
                    number,
                    CANCELLED,
                    _SUPERSEDED_REASON,
                    except_sha=expected_sha,
                )
            queued = _finish_queued(
                ctx, repo, number, PAUSED, reason, only_sha=expected_sha
            )
            if queued is not None:
                return queued

            _key, record = _read_record(ctx, repo, number)
            if record is None:
                return publish_paused(ctx, repo, number, expected_sha)
            if record.get("completed"):
                _debug(
                    ctx,
                    "check run %s is completed; not downgrading it to paused"
                    % (record.get("check_id"),),
                    "checkruns.already_completed",
                )
                return None
            if (
                expected_sha is not None
                and record.get("sha") != expected_sha
            ):
                # The in-flight round belongs to another head. Leave it alone
                # and give the paused head its own completed neutral run.
                return publish_paused(ctx, repo, number, expected_sha)
            return _conclude(
                ctx,
                repo,
                number,
                PAUSED,
                expected_sha=expected_sha,
                reason=reason,
            )
    except Exception as exc:
        _warn_failure(ctx, exc, "Hermes review paused conclusion")
        return None


# -- status ---------------------------------------------------------------
def available(ctx) -> tuple[bool, str]:
    """Whether this App may publish check runs, and a short reason either way."""
    if getattr(ctx, "gh", None) is None:
        return False, "no GitHub App configured"
    try:
        permissions = ctx.gh.app_permissions()
    except Exception as exc:
        return False, "cannot read app permissions (%s)" % _short_error(exc)
    if isinstance(permissions, dict) and permissions.get("checks") == "write":
        return True, "enabled"
    return False, "app lacks checks:write"


def status_line(ctx) -> str:
    ok, reason = available(ctx)
    if ok:
        return "checks: enabled"
    return "checks: unavailable (%s)" % reason
