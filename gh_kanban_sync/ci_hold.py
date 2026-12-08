"""CI hold (``prs.ci_hold``): no review while a fork head's CI awaits approval.

GitHub holds a fork PR's Actions runs at ``action_required`` until a maintainer
approves them. Such a head gets no card, no round and no ``Hermes review``
check at all: the missing required check is the merge block. Only the due pass
decides (``prs._ci_hold_gate``); this module reads CI and tells #dev and the
standby comment once per head. Messages carry validated names and ids only,
never PR text.
"""

from __future__ import annotations

import json
import re
from typing import Optional

from . import pr_comment

HELD_WORDING = "CI awaiting maintainer approval (not run)"
BRIEF_NOTE = (
    "%s: GitHub holds this fork head's workflow runs until a maintainer "
    "approves them. That is not a failing check and not a contributor finding: "
    'set `"ci": {"status": "awaiting_approval"}` in the report and add no '
    "finding for it." % HELD_WORDING
)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_MAX_PAGES = 10


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _repo_name(part) -> Optional[str]:
    repo = part.get("repo") if isinstance(part, dict) else None
    name = repo.get("full_name") if isinstance(repo, dict) else None
    return name.strip().lower() if isinstance(name, str) and name.strip() else None


def head_sha(pr) -> Optional[str]:
    head = pr.get("head") if isinstance(pr, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) and sha else None


def applies(ctx, repo, pr) -> bool:
    """Whether *pr* is gated: the hold is on and its head repo is a fork."""
    if not (ctx.config.prs.ci_hold.enabled and ctx.gh is not None and isinstance(pr, dict)):
        return False
    head = _repo_name(pr.get("head"))
    base = _repo_name(pr.get("base")) or ("%s/%s" % (ctx.config.org, repo)).lower()
    return head is not None and head != base


def held_runs(ctx, repo, sha) -> Optional[list]:
    """The held run ids when every Actions run on *sha* awaits approval.

    ``None`` when there is no run or any run started. Raises on an unreadable
    or malformed page, a short, shifted (``total_count`` moving between pages)
    or repeating listing or a malformed run: callers fail open.
    """
    path = "/repos/%s/%s/actions/runs" % (ctx.config.org, repo)
    runs, totals = [], set()
    for page in range(1, _MAX_PAGES + 1):
        data = ctx.gh.get(path, {"head_sha": sha, "per_page": 100, "page": page}).json()
        batch = data.get("workflow_runs") if isinstance(data, dict) else None
        total = data.get("total_count") if isinstance(data, dict) else None
        if not isinstance(batch, list) or not (_is_id(total) or total == 0):
            raise ValueError("%s page %d is not a workflow-run listing" % (path, page))
        runs.extend(batch)
        totals.add(total)
        if len(runs) >= total or not batch:
            break
    else:
        raise ValueError("%s lists more than %d pages" % (path, _MAX_PAGES))
    if not all(
        isinstance(r, dict) and _is_id(r.get("id")) and isinstance(r.get("status"), str)
        and _SHA.match(str(r.get("head_sha")))
        for r in runs
    ):
        raise ValueError("%s lists a malformed workflow run" % path)
    if len(totals) != 1 or len(runs) != total or len({r["id"] for r in runs}) != total:
        raise ValueError("%s is a short, shifted or repeating listing" % path)
    mine = [r for r in runs if r["head_sha"] == sha]
    held = [
        r["id"] for r in mine
        if r["status"] == "completed" and r.get("conclusion") == "action_required"
    ]
    return held if mine and len(held) == len(mine) else None


def brief_note(ctx, repo, pr) -> Optional[str]:
    """The reviewer's note when a (forced) round runs on a held fork head."""
    sha = head_sha(pr)
    if not (sha and applies(ctx, repo, pr)):
        return None
    try:
        return BRIEF_NOTE if held_runs(ctx, repo, sha) else None
    except Exception:
        return None


def _key(repo, number) -> str:
    return "pr_ci_hold:%s#%d" % (repo, int(number))


def forget(ctx, repo, number) -> None:
    """Drop the per-head ping/standby record (close or merge)."""
    ctx.state.conn.execute("DELETE FROM meta WHERE key=?", (_key(repo, number),))


def announce(ctx, repo, number, sha, run_ids) -> None:
    """One #dev ping per (PR, head), recorded once sent, and the standby line.

    A failure is retried on the next pass; a crash between a send and its record
    can repeat that send, never drop it.
    """
    key = _key(repo, number)
    try:
        rec = json.loads(ctx.state.meta_get(key) or "{}")
    except (TypeError, ValueError):
        rec = {}
    if not isinstance(rec, dict) or rec.get("sha") != sha:
        rec = {"sha": sha}  # a new head starts fresh
    owner, name, n = str(ctx.config.org or ""), str(repo or ""), int(number)
    base = "https://github.com/%s/%s" % (owner, name)
    if not (_NAME.match(owner) and _NAME.match(name)):
        base = None
    url = "%s/pull/%d" % (base, n) if base else None
    runs = ["%s/actions/runs/%d" % (base, i) for i in run_ids if base and _is_id(i)]
    approve = 'a maintainer approves it with "Approve and run workflows"%s' % (
        " on %s" % url if url else ""
    )
    if ctx.config.prs.ci_hold.ping and not rec.get("pinged"):
        text = "PR %s/%s#%d from a fork: %s; %s, and Hermes review starts once CI runs." % (
            owner, name, n, HELD_WORDING, approve
        )
        if runs:
            text += " Held run%s: %s" % ("s" if len(runs) > 1 else "", ", ".join(runs))
        try:
            ctx.notify("dev", text, direct=True, repo=repo)
            rec["pinged"] = True
            ctx.state.meta_set(key, json.dumps(rec, sort_keys=True))
        except Exception as exc:
            ctx.logger.warning(
                "could not ping #dev for held %s#%s; retrying next pass: %s" % (repo, n, exc),
                extra={"event": "prs.ci_hold_ping_failed"},
            )
    line = "🤖 Hermes review · head %s — waiting · %s · %s · %s" % (
        sha[:7], HELD_WORDING, approve, "the review starts once CI runs"
    )
    # Every held pass re-asserts the line: an unchanged one costs no write, and
    # one a `status` or `pause` replaced comes back (with the Approve link).
    pr_comment.upsert_queued(ctx, repo, n, line, round_no=None, sha=sha)
    ctx.state.meta_set(key, json.dumps(rec, sort_keys=True))
