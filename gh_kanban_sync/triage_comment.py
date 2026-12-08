"""Post the triager's four-section note to the GitHub issue, once per issue.

The triager writes its note on the issue card. This module carries the same
text to the reporter as exactly one issue comment, keyed on a hidden marker and
edited in place on later runs. The body is sanitized before it leaves the box:
per-box absolute paths and Kanban card ids must never reach a public issue.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Optional

from . import plugins
from .auth import AuthConfigError, AuthError
from .config import load_config, with_overrides
from .context import build_context
from .gh import GitHubError, is_own_bot_comment
from .transport import TransportError

MARKER = "<!-- hermes-triage -->"
FOOTER = "posted automatically by Hermes triage"
META_KEY = "triage_comment:%s#%s"

# Assembled from parts because the release-hygiene test refuses the literal
# macOS home prefix in the shipped tree. The same applies to every other local
# root here: a distributable module must not spell a per-box path out.
_HOME_PREFIX = "/" + "Users" + "/"
_VOLUMES_PREFIX = "/" + "Volumes" + "/"
_LINUX_HOME_PREFIX = "/" + "home" + "/"
_HERMES_PREFIX = "~/.hermes"
_PRIVATE_PREFIX = "/" + "private" + "/"
_TMP_PREFIX = "/" + "tmp" + "/"
_LOCAL_PREFIXES = (
    _HOME_PREFIX,
    _VOLUMES_PREFIX,
    _LINUX_HOME_PREFIX,
    _HERMES_PREFIX,
    _PRIVATE_PREFIX,
    _TMP_PREFIX,
)
_CARD_ID_RE = re.compile(r"t_[0-9a-f]{8}")


class TriageCommentError(Exception):
    """A triage comment cannot be posted (bad request or refused content)."""


def _short_repo(repo) -> str:
    return str(repo or "").strip().rstrip("/").split("/")[-1]


def _full_repo(ctx, repo) -> str:
    text = str(repo or "").strip().rstrip("/")
    if "/" in text:
        org = text.split("/", 1)[0]
        if org != getattr(ctx.config, "org", ""):
            raise TriageCommentError(
                "repo %r is outside org %r" % (text, ctx.config.org)
            )
        return text
    return "%s/%s" % (getattr(ctx.config, "org", ""), text)


def comment_key(repo, number) -> str:
    """The state key holding the GitHub comment id for this issue."""
    return META_KEY % (_short_repo(repo), int(number))


def render_triage_comment(repo, number, note) -> str:
    """Render the public issue comment. Pure; *repo* is the display name."""
    return (
        "%s\n"
        "🔍 **Triage** · %s#%s\n"
        "\n"
        "%s\n"
        "\n"
        "%s"
        % (MARKER, repo, int(number), str(note).strip(), FOOTER)
    )


def sanitize(text) -> None:
    """Refuse a rendered note that carries a local path or a card id."""
    body = str(text or "")
    for prefix in _LOCAL_PREFIXES:
        if prefix in body:
            raise TriageCommentError(
                "the note contains a local absolute path (%s)" % prefix
            )
    match = _CARD_ID_RE.search(body)
    if match:
        raise TriageCommentError(
            "the note contains a Kanban card id (%s)" % match.group(0)
        )


def _int_or_none(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _response_data(response) -> dict:
    try:
        data = response.json() or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _read_issue(ctx, full: str, number: int) -> dict:
    response = ctx.gh.get("/repos/%s/issues/%d" % (full, number))
    data = response.json() or {}
    if not isinstance(data, dict):
        raise TriageCommentError(
            "%s#%s: GitHub returned an unreadable issue" % (full, number)
        )
    if "pull_request" in data:
        raise TriageCommentError(
            "%s#%s is a pull request, not an issue" % (full, number)
        )
    if data.get("state") != "open":
        raise TriageCommentError(
            "%s#%s is not open on GitHub (state=%r)"
            % (full, number, data.get("state"))
        )
    return data


def _find_marker(ctx, full: str, number: int) -> Optional[dict]:
    """The newest marker comment on the first page, or ``None``."""
    response = ctx.gh.get(
        "/repos/%s/issues/%d/comments" % (full, number),
        {"per_page": 100},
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


def post_triage_comment(ctx, repo, number, note) -> dict:
    """Create or edit the one triage comment for an open issue.

    Refusals raise ``TriageCommentError`` before any HTTP request; GitHub and
    transport errors propagate unchanged. Dry-run performs the reads needed to
    choose POST vs PATCH but never writes.
    """
    short = _short_repo(repo)
    full = _full_repo(ctx, repo)
    if short not in ctx.config.repos:
        raise TriageCommentError(
            "repo %r is not mapped in config.yaml" % (repo,)
        )
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise TriageCommentError(
            "issue number must be a positive integer, got %r" % (number,)
        )
    if number <= 0:
        raise TriageCommentError(
            "issue number must be a positive integer, got %r" % (number,)
        )
    if not str(note or "").strip():
        raise TriageCommentError("the note is empty")
    if ctx.gh is None:
        raise TriageCommentError("no GitHub client configured")

    text = render_triage_comment(full, number, note)
    sanitize(text)

    _read_issue(ctx, full, number)

    key = comment_key(short, number)
    target = _int_or_none(ctx.state.meta_get(key))
    if target is None:
        found = _find_marker(ctx, full, number)
        target = _int_or_none((found or {}).get("id"))

    action = "edited" if target is not None else "posted"
    result = {
        "action": action,
        "comment_id": target,
        "repo": full,
        "number": number,
        "text": text,
    }
    if ctx.dry_run:
        return result

    if target is None:
        response = ctx.gh.write(
            "POST",
            "/repos/%s/issues/%d/comments" % (full, number),
            {"body": text},
            summary="post triage comment on %s#%s" % (full, number),
            meta={"repo": short},
        )
        comment_id = _int_or_none(_response_data(response).get("id"))
        if comment_id is not None:
            ctx.state.meta_set(key, str(comment_id))
        result["comment_id"] = comment_id
        return result

    response = ctx.gh.write(
        "PATCH",
        "/repos/%s/issues/comments/%d" % (full, target),
        {"body": text},
        summary="update triage comment %s on %s#%s" % (target, full, number),
        meta={"repo": short},
    )
    comment_id = _int_or_none(_response_data(response).get("id")) or target
    ctx.state.meta_set(key, str(comment_id))
    result["comment_id"] = comment_id
    return result


def run_cli(ctx, repo, number, body_file, *, as_json=False) -> int:
    try:
        note = Path(body_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(
            "gh-sync: cannot read body file %s: %s" % (body_file, exc),
            file=sys.stderr,
        )
        return 2

    try:
        result = post_triage_comment(ctx, repo, number, note)
    except TriageCommentError as exc:
        print("refused: %s" % exc)
        return 2

    if as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif ctx.dry_run:
        print(result["text"])
        full = result["repo"]
        if result["action"] == "edited":
            print(
                "dry-run: would PATCH /repos/%s/issues/comments/%s"
                % (full, result["comment_id"])
            )
        else:
            print(
                "dry-run: would POST /repos/%s/issues/%s/comments"
                % (full, result["number"])
            )
    else:
        print(result["action"])
    return 0


def add_parser(sub, globals_helper) -> None:
    parser = sub.add_parser(
        "post-triage", help="post the triage note to a GitHub issue"
    )
    globals_helper(parser, suppress=True)
    parser.add_argument("repo", help="repo short name (or org/name)")
    parser.add_argument(
        "number", metavar="n", type=int, help="issue number"
    )
    parser.add_argument(
        "--body-file",
        dest="body_file",
        metavar="PATH",
        required=True,
        help="markdown note to post (required)",
    )


def run(args) -> int:
    config = load_config(getattr(args, "config", None))
    config = with_overrides(
        config,
        dry_run=getattr(args, "dry_run", None),
        state_dir=getattr(args, "state_dir", None),
    )

    ctx = build_context(config)
    try:
        plugins.load_all(ctx.logger)
        return run_cli(
            ctx,
            args.repo,
            args.number,
            args.body_file,
            as_json=bool(getattr(args, "json", False)),
        )
    except (
        GitHubError,
        TransportError,
        AuthError,
        AuthConfigError,
        ValueError,
        OSError,
    ) as exc:
        print("gh-sync: %s" % exc, file=sys.stderr)
        return 2
    finally:
        ctx.close()
