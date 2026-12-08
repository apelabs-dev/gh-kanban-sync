"""C4 — fold-in of the legacy ``pr-watch`` cron.

Watches every open PR authored by the configured ``prwatch.author`` on repos
**outside** the configured org (org PRs are C3's job), plus anything already
tracked, and emits ``#dev`` ping lines only on actionable change. The watched
login comes from config (``prwatch.author``); with it unset the outside-repo
watch is disabled:

* merged / closed-without-merge (then the PR stops being tracked)
* a new review from someone else (a bot only counts when it requests changes)
* a new conversation or inline comment from someone else
* CI turning red (``action_required`` and ``cancelled`` never count)
* CI going green again after a red alert
* a merge conflict appearing (a known ``MERGEABLE`` -> ``CONFLICTING`` flip)

Silent on: no change, his own comments/reviews, a PR seen for the first time
(baselined), anything in the org.

Auth
----
Outside repos are **not** covered by the ``github-app`` App installation, so
this reconciler never uses :class:`gh_kanban_sync.gh.GitHub`. It shells out to
the user's own ``gh`` login, read-only: ``gh search prs``, ``gh pr view`` and a
``gh api`` GET for inline comments. The search qualifiers are passed as separate
argv elements, with the ``-org:`` exclusion after a literal ``--`` so ``gh``
does not parse it as a flag. Nothing here can mutate GitHub.

State
-----
``<state_dir>/prwatch.json`` is authoritative (atomic writes, the same shape the
legacy script used). ``<state_dir>/prwatch.db``'s ``outside_pr_watch`` table gets
a coarse mirror through :class:`gh_kanban_sync.state.State` so ``gh-sync
status`` can report what is being watched; reading it back is not required.

On the very first run the legacy ``$HERMES_HOME/watcher-state/pr-watch.json`` is
imported **read-only** as the initial baseline: the file is opened for reading,
never written, and a snapshot copy of the bytes it contained is kept next to the
new state file. Legacy keys inside the excluded org are dropped on import
because C3 owns org PRs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import notify_lines

PRWATCH_DISABLED_WARNING = (
    "pr-watch: outside-repo PR watch is disabled because `prwatch.author` is "
    "unset; set it to a GitHub login to enable the watch"
)
"""Logged once per run when no author is configured (the watch is off)."""

ORG_UNSET_WARNING = (
    "pr-watch: config 'org' is empty, so org pull requests cannot be excluded "
    "from the outside-PR watch; set `org` in the gh-kanban-sync config"
)
"""Logged once per pass when the config carries no org (no exclusion possible)."""

RED = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"})
PENDING = frozenset({"PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING"})
BOT_LOGINS = frozenset(
    {"github-actions", "dependabot", "copilot-pull-request-reviewer", "release-please"}
)
REVIEW_VERBS = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "requested changes",
    "COMMENTED": "left a review",
    "DISMISSED": "dismissed a review",
}

STATE_FILENAME = "prwatch.json"
LEGACY_SNAPSHOT_FILENAME = "prwatch-legacy-snapshot.json"
LEGACY_RELATIVE_PATH = Path("watcher-state") / "pr-watch.json"
STREAK_ALERT_EVERY = 4
TRANSPORT_ALERT_AFTER = 2
"""A pass whose every error is transport-class pages only from this streak on.

The in-call retry covers a blip of a few seconds; a TLS outage that outlives it
(2026-11-08 02:31, clean again at 02:46) should not page. Two passes in a row
(~30 min at the */15 cadence) is a real outage and still pages. Any other error
(auth, 404, rate limit, missing binary) pages on streak 1 as before.
"""
RETRY_DELAY_SECONDS = 2.0
"""Pause before re-issuing a read-only ``gh`` call that failed at transport level."""

GH_CANDIDATE_PATHS = (
    "~/.local/bin/gh",
    "/opt/homebrew/bin/gh",
    "/usr/local/bin/gh",
    "/usr/bin/gh",
)
"""Absolute fallbacks probed when ``gh`` is not on PATH (cron PATH is minimal)."""

TRANSIENT_GH_MARKERS = (
    "tls handshake timeout",
    "i/o timeout",
    "connection reset by peer",
    "connection refused",
    "unexpected eof",
    "no such host",
    "temporary failure in name resolution",
    "context deadline exceeded",
    "http2: client connection lost",
    "server closed idle connection",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)
"""Lower-cased stderr fragments that mean "the wire broke", not "the answer is no".

Every ``gh`` call here is a read-only GET, so re-issuing it is safe. Auth
failures, 401/403/404 answers and rate limits are deliberately absent: a second
call cannot fix them, and retrying only hides the real cause.
"""
SNIPPET_LEN = 160
GREEN_STATES = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})

PR_VIEW_FIELDS = (
    "state,title,url,mergedAt,mergedBy,reviews,comments,"
    "statusCheckRollup,mergeable"
)


class GhCliError(RuntimeError):
    """The ``gh`` CLI failed (auth, network, 404, ...)."""


AUTH_GH_MARKERS = (
    "requires authentication",
    "gh auth login",
    "http 401",
    "401 unauthorized",
)
"""Lower-cased stderr fragments for "gh had no usable credentials this instant".

Seen when a cron run fires while the gateway is restarting and ``gh`` cannot read
its keyring token. It is retried once, with an explicit token from the
environment as the fallback, so a restart blip does not page; a token that is
really revoked still fails the retry and pages on the first answer."""

AUTH_RETRY_DELAY_SECONDS = 5.0


def is_auth_gh_failure(stderr: str) -> bool:
    """True when *stderr* says ``gh`` ran without usable credentials."""
    text = (stderr or "").strip().lower()
    return bool(text) and any(m in text for m in AUTH_GH_MARKERS)


def fallback_gh_token(env: Optional[dict] = None, env_file: Optional[Path] = None) -> str:
    """Token for the auth-retry: ``GH_TOKEN`` / ``GITHUB_TOKEN`` env, else ~/.hermes/.env."""
    env = os.environ if env is None else env
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        if env.get(key):
            return env[key].strip()
    path = env_file or Path(os.path.expanduser("~/.hermes/.env"))
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("GITHUB_TOKEN=") or line.startswith("GH_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


def is_transient_gh_failure(stderr: str) -> bool:
    """True when *stderr* names a transport-level break worth one more attempt.

    Deliberately narrow: a TLS handshake that never completed, a dropped/reset
    connection, a DNS failure or a 5xx gateway answer. An auth failure or a
    "could not resolve to a PullRequest" is an answer, not a broken wire, and is
    never retried.
    """
    text = (stderr or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in TRANSIENT_GH_MARKERS)


def is_transport_error(message: str) -> bool:
    """True when a recorded pass error is a broken wire, not a real answer.

    Same narrow marker list as the retry decision, plus the subprocess-timeout
    message :meth:`GhCli.json` raises after its own retry.
    """
    text = (message or "").lower()
    return is_transient_gh_failure(text) or "timed out after" in text


def alert_decision(state: dict, streak: int, errors: list) -> tuple:
    """Return ``(alerted, streak_alerted)`` for a pass ending at *streak*.

    The first page of a streak goes out at streak 1 for a real error, or at
    ``TRANSPORT_ALERT_AFTER`` when every error so far this pass is transport
    class; after that, every ``STREAK_ALERT_EVERY``-th pass re-pages. A state
    file written before this flag existed was paged at streak 1 by the old
    rule, so a running streak defaults to "already paged".
    """
    if not errors:
        return False, False
    prev_streak = int(state.get("fail_streak") or 0)
    already = bool(state.get("streak_alerted", prev_streak >= 1)) and streak > 1
    transport_only = all(is_transport_error(e) for e in errors)
    first_due = not already and (
        not transport_only or streak >= TRANSPORT_ALERT_AFTER
    )
    alerted = first_due or streak % STREAK_ALERT_EVERY == 0
    return alerted, already or alerted


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def snippet(text: str, limit: int = SNIPPET_LEN) -> str:
    text = " ".join((text or "").split())
    return (text[: limit - 1] + "…") if len(text) > limit else text


def is_bot(login: str, config: Any = None) -> bool:
    """True for bot accounts.

    ``config.is_bot`` wins when a real :class:`Config` is around (it knows
    ``bots.authors`` / ``bots.suffix_pattern``); the local set keeps the pure
    functions usable without a config.
    """
    if not login:
        return False
    if config is not None:
        checker = getattr(config, "is_bot", None)
        if callable(checker) and checker(login):
            return True
    return login in BOT_LOGINS or login.endswith("[bot]")


def ci_state(rollup: Optional[Iterable[dict]]) -> str:
    """Collapse a status-check rollup into ``red`` / ``pending`` / ``green`` / ``none``."""
    if not rollup:
        return "none"
    states = []
    for check in rollup:
        if not isinstance(check, dict):
            continue
        value = (
            check.get("conclusion") or check.get("state") or check.get("status") or ""
        )
        states.append(str(value).upper())
    if not states:
        return "none"
    if any(state in RED for state in states):
        return "red"
    # action_required / cancelled / skipped are not failures and not progress.
    if any(state in PENDING for state in states):
        return "pending"
    return "green"


def _fingerprint(entry: dict) -> str:
    payload = json.dumps(
        {
            "r": sorted(entry.get("review_ids") or [], key=str),
            "c": sorted(entry.get("comment_ids") or [], key=str),
        },
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# gh CLI (user login, read-only)
# --------------------------------------------------------------------------
class GhNotFound(RuntimeError):
    """No runnable ``gh`` binary was found on this host."""


def resolve_gh_binary(
    *,
    env: Optional[dict] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    is_executable: Optional[Callable[[str], bool]] = None,
) -> str:
    """Locate ``gh`` without guessing an install prefix.

    Cron runs with a PATH that does not include ``~/.local/bin``, and the old
    fallback was a hardcoded ``/opt/homebrew/bin/gh`` that need not exist — so a
    PATH miss turned every pr-watch call into ``FileNotFoundError: /opt/homebrew/
    bin/gh`` instead of naming the real problem. Precedence: ``$PRWATCH_GH`` →
    PATH → known absolute candidates. Nothing runnable raises :class:`GhNotFound`
    so the failure names ``gh``, not a stale path.
    """
    environment = os.environ if env is None else env
    finder = shutil.which if which is None else which
    executable = (
        (lambda path: os.access(path, os.X_OK))
        if is_executable is None
        else is_executable
    )

    override = (environment.get("PRWATCH_GH") or "").strip()
    if override:
        return override
    found = finder("gh")
    if found:
        return found
    for candidate in GH_CANDIDATE_PATHS:
        path = os.path.expanduser(candidate)
        if executable(path):
            return path
    raise GhNotFound(
        "gh CLI not found (PATH, ~/.local/bin, /opt/homebrew/bin, "
        "/usr/local/bin, /usr/bin); install gh or set PRWATCH_GH"
    )


class GhCli:
    """Thin read-only wrapper around the user's ``gh`` binary.

    ``runner`` is injectable so tests can replay recorded JSON instead of
    shelling out; it must accept an argv list and return a
    ``subprocess.CompletedProcess``-shaped object.
    """

    def __init__(
        self,
        binary: Optional[str] = None,
        *,
        timeout: int = 60,
        runner: Optional[Callable[[list], Any]] = None,
        attempts: int = 2,
        retry_delay: float = RETRY_DELAY_SECONDS,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.binary = binary or resolve_gh_binary()
        self.timeout = timeout
        self._runner = runner
        self.attempts = max(1, int(attempts))
        self.retry_delay = max(0.0, float(retry_delay))
        self._sleep = sleep or time.sleep
        self._token_env: Optional[dict] = None

    def _run(self, argv: list):
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=self._token_env,
        )

    def _enable_token_fallback(self) -> None:
        token = fallback_gh_token()
        if token:
            self._token_env = {**os.environ, "GH_TOKEN": token}

    def json(self, *args: str):
        """Run one read-only ``gh`` call and parse its JSON.

        A transport-class failure (TLS handshake timeout, reset connection, DNS
        blip, 5xx gateway) is retried once after :data:`RETRY_DELAY_SECONDS`:
        one dropped handshake must not turn into a ``#logs`` page. Anything else
        (auth, 404, rate limit) raises on the first answer, because it is an
        answer and a second identical call cannot change it.
        """
        argv = [self.binary, *args]
        runner = self._runner or self._run
        label = " ".join(args[:3])
        last_error = "gh %s… failed" % label

        for attempt in range(1, self.attempts + 1):
            try:
                proc = runner(argv)
            except subprocess.TimeoutExpired:
                last_error = "gh %s… timed out after %ss" % (label, self.timeout)
                if attempt < self.attempts:
                    self._sleep(self.retry_delay)
                    continue
                raise GhCliError(last_error) from None

            if proc.returncode == 0:
                out = (proc.stdout or "").strip()
                return json.loads(out) if out else None

            stderr = (proc.stderr or "").strip()
            last_error = "gh %s… exit %s: %s" % (label, proc.returncode, stderr[:300])
            if is_transient_gh_failure(stderr) and attempt < self.attempts:
                self._sleep(self.retry_delay)
                continue
            if is_auth_gh_failure(stderr) and attempt < self.attempts:
                self._enable_token_fallback()
                self._sleep(AUTH_RETRY_DELAY_SECONDS)
                continue
            raise GhCliError(last_error)

        raise GhCliError(last_error)

    # -- endpoint helpers -------------------------------------------
    def search_open_prs(
        self, author: str, excluded_org: Optional[str] = None
    ) -> list[dict]:
        """``gh search prs`` for the required *author*, minus *excluded_org*.

        There is no fallback login: the caller must resolve ``prwatch.author``
        first. The org is the configured one (``config.org``), never a module
        constant, so an install can only exclude the org it actually maps. With
        no org there is no ``-org:`` qualifier at all (and no dangling ``--``).
        """
        author = str(author).strip()
        argv = [
            "search",
            "prs",
            "is:pr",
            "is:open",
            "author:%s" % author,
            "--limit",
            "100",
            "--json",
            "repository,number",
        ]
        org = (excluded_org or "").strip()
        if org:
            # After a literal ``--`` so ``gh`` cannot parse ``-org:`` as a flag.
            argv.extend(["--", "-org:%s" % org])
        return self.json(*argv) or []

    def pr_view(self, repo: str, number: int) -> dict:
        return (
            self.json(
                "pr", "view", str(number), "-R", repo, "--json", PR_VIEW_FIELDS
            )
            or {}
        )

    def inline_comments(self, repo: str, number: int) -> list[dict]:
        return (
            self.json(
                "api", "repos/%s/pulls/%d/comments?per_page=100" % (repo, int(number))
            )
            or []
        )


# --------------------------------------------------------------------------
# normalisation
# --------------------------------------------------------------------------
def summarise(
    repo: str,
    number: int,
    view: dict,
    inline: Iterable[dict] = (),
    *,
    author: str,
    config: Any = None,
) -> dict:
    """Turn raw ``gh pr view`` + inline-comment JSON into the tracked shape.

    Mirrors ``pr_watch.py``'s ``fetch``: the watched *author*'s own activity is
    dropped, bots are dropped except when they request changes, and every
    remaining review / comment keeps enough to render a ping line.
    """
    others_reviews = []
    for review in view.get("reviews") or []:
        login = ((review.get("author") or {}).get("login") or "")
        if login == author:
            continue
        state = (review.get("state") or "").upper()
        if is_bot(login, config) and state != "CHANGES_REQUESTED":
            continue
        others_reviews.append(
            {
                "id": review.get("id") or review.get("url"),
                "login": login,
                "state": state,
                "body": review.get("body") or "",
            }
        )

    others_comments = []
    for comment in view.get("comments") or []:
        login = ((comment.get("author") or {}).get("login") or "")
        if login == author or is_bot(login, config):
            continue
        others_comments.append(
            {
                "id": comment.get("id") or comment.get("url"),
                "login": login,
                "body": comment.get("body") or "",
                "kind": "comment",
            }
        )
    for comment in inline or []:
        login = ((comment.get("user") or {}).get("login") or "")
        if login == author or is_bot(login, config):
            continue
        others_comments.append(
            {
                "id": "inline-%s" % (comment.get("id"),),
                "login": login,
                "body": comment.get("body") or "",
                "kind": "inline",
                "path": comment.get("path"),
            }
        )

    return {
        "repo": repo,
        "number": int(number),
        "state": (view.get("state") or "").upper(),
        "title": view.get("title") or "",
        "url": view.get("url") or "https://github.com/%s/pull/%d" % (repo, int(number)),
        "merged_by": (view.get("mergedBy") or {}).get("login"),
        "reviews": others_reviews,
        "comments": others_comments,
        "ci": ci_state(view.get("statusCheckRollup")),
        "mergeable": (view.get("mergeable") or "UNKNOWN").upper(),
    }


def baseline_entry(cur: dict) -> dict:
    """State recorded for a PR seen for the first time (nothing is emitted)."""
    return {
        "state": cur["state"],
        "review_ids": [review["id"] for review in cur["reviews"]],
        "comment_ids": [comment["id"] for comment in cur["comments"]],
        "ci": cur["ci"],
        "mergeable": cur["mergeable"],
        "ci_alerted": False,
    }


def diff_lines(prev: dict, cur: dict) -> tuple[list[str], dict]:
    """Ping lines for one already-tracked PR, plus counters for the lead line."""
    lines: list[str] = []
    counts = {"merged": 0, "closed": 0, "reply": 0, "ci": 0, "conflict": 0}

    if cur["state"] == "MERGED":
        by = " by %s" % cur["merged_by"] if cur["merged_by"] else ""
        lines.append("✅ merged%s. Clean up the local clone + fork branch." % by)
        counts["merged"] += 1
        return lines, counts
    if cur["state"] == "CLOSED":
        lines.append("❌ closed without merging. Check the thread for why.")
        counts["closed"] += 1
        return lines, counts

    seen_reviews = {str(item) for item in prev.get("review_ids") or []}
    for review in cur["reviews"]:
        if str(review["id"]) in seen_reviews:
            continue
        verb = REVIEW_VERBS.get(review["state"], (review["state"] or "").lower())
        body = ': "%s"' % snippet(review["body"]) if review["body"].strip() else ""
        lines.append("👀 %s %s%s" % (review["login"], verb, body))
        # pr_watch.py only counted CHANGES_REQUESTED/COMMENTED here, so an
        # approval rendered as "status change" in the lead line. Counting every
        # new review keeps the summary honest.
        counts["reply"] += 1

    seen_comments = {str(item) for item in prev.get("comment_ids") or []}
    for comment in cur["comments"]:
        if str(comment["id"]) in seen_comments:
            continue
        where = (
            " on %s" % comment["path"]
            if comment.get("kind") == "inline" and comment.get("path")
            else ""
        )
        lines.append(
            "💬 %s commented%s: \"%s\""
            % (comment["login"], where, snippet(comment["body"]))
        )
        counts["reply"] += 1

    if cur["ci"] == "red" and not prev.get("ci_alerted"):
        lines.append("🔴 CI is failing.")
        counts["ci"] += 1
    elif cur["ci"] == "green" and prev.get("ci_alerted"):
        lines.append("🟢 CI is green again.")

    # GitHub reports UNKNOWN until it computes mergeability, so only a known
    # MERGEABLE -> CONFLICTING flip is news.
    if cur["mergeable"] == "CONFLICTING" and prev.get("mergeable") == "MERGEABLE":
        lines.append("⚠️ merge conflict with the base branch, needs a rebase.")
        counts["conflict"] += 1

    return lines, counts


def next_tracked(prev: dict, cur: dict) -> dict:
    """Updated tracking entry after a pass that emitted nothing terminal."""
    ci_alerted = bool(prev.get("ci_alerted"))
    if cur["ci"] == "red":
        ci_alerted = True
    elif cur["ci"] == "green":
        ci_alerted = False
    return {
        "state": cur["state"],
        "review_ids": sorted(
            {str(item) for item in prev.get("review_ids") or []}
            | {str(review["id"]) for review in cur["reviews"]}
        ),
        "comment_ids": sorted(
            {str(item) for item in prev.get("comment_ids") or []}
            | {str(comment["id"]) for comment in cur["comments"]}
        ),
        "ci": cur["ci"],
        "mergeable": (
            cur["mergeable"]
            if cur["mergeable"] != "UNKNOWN"
            else prev.get("mergeable")
        ),
        "ci_alerted": ci_alerted,
    }


# --------------------------------------------------------------------------
# state file
# --------------------------------------------------------------------------
def load_state(path: Any) -> dict:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    prs = raw.get("prs")
    raw["prs"] = prs if isinstance(prs, dict) else {}
    return raw


def save_state(path: Any, state: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".prwatch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def import_legacy(
    state_path: Any,
    legacy_path: Any,
    *,
    excluded_org: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """Seed our state from the legacy ``pr-watch.json``.

    The legacy file is read-only here: it is opened for reading and its bytes are
    copied to ``prwatch-legacy-snapshot.json`` next to the new state file. Legacy
    keys inside *excluded_org* (the configured org, when set) are dropped because
    C3 owns those PRs. Does nothing when our own state file already exists.
    """
    result = {"imported": 0, "dropped_org": 0, "skipped": False, "source": None}
    state_path = Path(state_path)
    legacy_path = Path(legacy_path)
    if state_path.exists():
        result["skipped"] = True
        return result
    result["source"] = str(legacy_path)
    try:
        raw_bytes = legacy_path.read_bytes()
    except OSError:
        return result

    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return result
    if not isinstance(raw, dict):
        return result

    tracked: dict[str, dict] = {}
    for key, entry in (raw.get("prs") or {}).items():
        if not isinstance(key, str) or "#" not in key or not isinstance(entry, dict):
            continue
        owner = key.rsplit("#", 1)[0].split("/")[0]
        if excluded_org and owner.lower() == excluded_org.lower():
            result["dropped_org"] += 1
            continue
        tracked[key] = {
            "state": entry.get("state") or "OPEN",
            "review_ids": [str(item) for item in entry.get("review_ids") or []],
            "comment_ids": [str(item) for item in entry.get("comment_ids") or []],
            "ci": entry.get("ci") or "none",
            "mergeable": entry.get("mergeable") or "UNKNOWN",
            "ci_alerted": bool(entry.get("ci_alerted")),
        }

    stamped = now or _now_iso()
    try:
        snapshot = state_path.parent / LEGACY_SNAPSHOT_FILENAME
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(raw_bytes)
        try:
            os.chmod(snapshot, 0o600)
        except OSError:
            pass
    except OSError:
        snapshot = None

    save_state(
        state_path,
        {
            "prs": tracked,
            "fail_streak": int(raw.get("fail_streak") or 0),
            "last_run": raw.get("last_run"),
            "legacy_imported_at": stamped,
            "legacy_source": str(legacy_path),
            "legacy_snapshot": str(snapshot) if snapshot else None,
        },
    )
    result["imported"] = len(tracked)
    return result


def _mirror(ctx, tracked: dict, checked_at: str, author: str) -> int:
    """Best-effort coarse mirror into ``state.db``'s ``outside_pr_watch`` table."""
    state = getattr(ctx, "state", None)
    upsert = getattr(state, "upsert_outside_pr", None)
    if not callable(upsert):
        return 0
    written = 0
    for key, entry in tracked.items():
        repo, _, number = key.rpartition("#")
        if not repo or not number.isdigit():
            continue
        upsert(
            repo,
            int(number),
            author=author,
            last_state=entry.get("state"),
            last_ci_state=entry.get("ci"),
            last_review_key=_fingerprint(entry),
            last_checked_at=checked_at,
        )
        written += 1
    return written


# --------------------------------------------------------------------------
# the reconciler
# --------------------------------------------------------------------------
def run(
    ctx,
    *,
    gh: Any = None,
    state_path: Any = None,
    legacy_path: Any = None,
    now: Optional[str] = None,
    author: Optional[str] = None,
    excluded_org: Optional[str] = None,
) -> dict:
    """One pr-watch pass. Returns a summary dict; emits at most one #dev ping.

    The watched author resolves explicit *author* > ``config.prwatch.author``;
    when both are unset the outside-repo watch is disabled. A disabled pass
    touches nothing — no ``gh`` client, no state file, no mirror, no notify —
    logs one warning and returns a skipped result.

    The org whose PRs C3 owns is read from the loaded config (``config.org``) at
    call time, so an install can only exclude the org it actually maps; there is
    no module-level default. Pass *excluded_org* explicitly to override (tests
    and probes). An empty org means no ``-org:`` qualifier at all and one
    warning per pass.

    Callable from ``gh-sync reconcile`` through
    :func:`gh_kanban_sync.reconcile.register_global_reconciler`. Safe to call on
    a duck-typed ctx: only ``config``, ``state``, ``logger`` and ``notify`` are
    touched.
    """
    config = getattr(ctx, "config", None)
    logger = getattr(ctx, "logger", None)
    if author is None:
        prwatch_cfg = getattr(config, "prwatch", None)
        author = getattr(prwatch_cfg, "author", None)
    author = str(author).strip() if author else ""
    if not author:
        if logger:
            logger.warning(PRWATCH_DISABLED_WARNING)
        return {
            "disabled": True,
            "skipped": True,
            "reason": "prwatch.author is unset",
            "author": None,
            "tracked": 0,
            "discovered": 0,
            "excluded_org_skipped": 0,
            "events": 0,
            "pings": 0,
            "error_count": 0,
            "errors": [],
            "fail_streak": 0,
            "alerted": False,
            "notified": [],
            "mirrored": 0,
            "legacy_import": None,
            "state_path": None,
        }
    if excluded_org is None:
        excluded_org = getattr(config, "org", "") or ""
    excluded_org = str(excluded_org).strip()
    if not excluded_org and logger:
        logger.warning(ORG_UNSET_WARNING)
    state_dir = Path(getattr(config, "state_dir", ".") or ".")
    hermes_home = Path(getattr(config, "hermes_home", state_dir) or state_dir)

    own_state_path = Path(state_path) if state_path else state_dir / STATE_FILENAME
    legacy = (
        Path(legacy_path)
        if legacy_path
        else hermes_home / LEGACY_RELATIVE_PATH
    )
    legacy_import = import_legacy(
        own_state_path, legacy, excluded_org=excluded_org, now=now
    )

    state = load_state(own_state_path)
    tracked: dict = dict(state.get("prs") or {})
    errors: list[str] = []
    blocks: list[str] = []
    counts = {"merged": 0, "closed": 0, "reply": 0, "ci": 0, "conflict": 0}

    try:
        client = gh if gh is not None else GhCli(
            timeout=getattr(getattr(config, "github", None), "timeout_seconds", 60)
        )
    except GhNotFound as exc:
        # A missing binary is reported like any other check failure, never as a
        # crash of the whole pass, and never as a silent skip.
        errors.append("gh: %s" % exc)
        if logger:
            logger.warning("pr-watch: %s" % exc, extra={"event": "prwatch.gh_missing"})
        streak = int(state.get("fail_streak") or 0) + 1
        alerted, state["streak_alerted"] = alert_decision(state, streak, errors)
        state["fail_streak"] = streak
        save_state(own_state_path, state)
        if alerted:
            ctx.notify(
                "logs",
                notify_lines.alert(
                    "pr-watch check failed (streak %d)" % streak, errors
                ),
            )
        return {
            "tracked": len(tracked),
            "discovered": 0,
            "excluded_org_skipped": 0,
            "events": 0,
            "pings": 0,
            "error_count": len(errors),
            "errors": errors,
            "fail_streak": streak,
            "alerted": alerted,
            "notified": ["logs"] if alerted else [],
            "mirrored": 0,
            "legacy_import": legacy_import,
            "state_path": str(own_state_path),
        }

    # 1. discover his open PRs outside the org (plus anything already tracked)
    open_keys: set[str] = set()
    excluded_hits = 0
    try:
        found = client.search_open_prs(author=author, excluded_org=excluded_org)
    except Exception as exc:  # noqa: BLE001 - one bad call must not kill the pass
        errors.append("search: %s" % exc)
        found = []
    for item in found or []:
        if not isinstance(item, dict):
            continue
        repo = ((item.get("repository") or {}).get("nameWithOwner") or "").strip()
        number = item.get("number")
        if not repo or number is None:
            continue
        # Defence in depth: the search query already excludes the org, but never
        # rely on GitHub search semantics alone (C3 owns org PRs).
        if excluded_org and repo.split("/")[0].lower() == excluded_org.lower():
            excluded_hits += 1
            continue
        open_keys.add("%s#%s" % (repo, int(number)))

    keys = sorted(open_keys | set(tracked))

    for key in keys:
        repo, _, number = key.rpartition("#")
        if not repo or not number.isdigit():
            if logger:
                logger.debug("dropping malformed pr-watch key %r" % key)
            tracked.pop(key, None)
            continue
        try:
            view = client.pr_view(repo, int(number))
            inline = client.inline_comments(repo, int(number))
            cur = summarise(repo, int(number), view, inline, author=author, config=config)
        except Exception as exc:  # noqa: BLE001
            errors.append("%s: %s" % (key, exc))
            continue

        prev = tracked.get(key)
        if prev is None:
            # First sighting = baseline. An already-closed PR is not tracked.
            if cur["state"] == "OPEN":
                tracked[key] = baseline_entry(cur)
            else:
                tracked.pop(key, None)
            continue

        lines, line_counts = diff_lines(prev, cur)
        if lines:
            blocks.append(
                notify_lines.prwatch_block(
                    cur["repo"], cur["number"], cur["title"], lines, cur["url"]
                )
            )
            for name, value in line_counts.items():
                counts[name] += value

        if cur["state"] in ("MERGED", "CLOSED"):
            tracked.pop(key, None)
        else:
            tracked[key] = next_tracked(prev, cur)

    checked_at = now or _now_iso()
    streak = int(state.get("fail_streak") or 0)
    streak = streak + 1 if errors else 0
    alerted, streak_alerted = alert_decision(state, streak, errors)

    save_state(
        own_state_path,
        {
            "prs": tracked,
            "fail_streak": streak,
            "streak_alerted": streak_alerted,
            "last_run": checked_at,
            "legacy_imported_at": state.get("legacy_imported_at"),
            "legacy_source": state.get("legacy_source"),
            "legacy_snapshot": state.get("legacy_snapshot"),
        },
    )
    mirrored = _mirror(ctx, tracked, checked_at, author=author)

    notified: list[str] = []
    if blocks:
        text = notify_lines.prwatch_ping(counts, blocks)
        ctx.notify("dev", text, repo=None)
        notified.append("dev")

    # Page on the first failure of a streak (deferred to streak 2 when every
    # error is transport-class), then every 4th, so a dead gh login does not page
    # twice a day. Decided in alert_decision() above.
    if alerted:
        ctx.notify(
            "logs",
            notify_lines.alert(
                "pr-watch check failed (streak %d)" % streak, errors
            ),
        )
        notified.append("logs")
    if errors and logger:
        logger.warning(
            "pr-watch pass had %d error(s)" % len(errors),
            extra={"event": "prwatch.errors"},
        )

    return {
        "tracked": len(tracked),
        "discovered": len(open_keys),
        "excluded_org_skipped": excluded_hits,
        "events": len(blocks),
        # One #dev message per pass at most, however many PRs moved.
        "pings": 1 if blocks else 0,
        "error_count": len(errors),
        "errors": errors,
        "fail_streak": streak,
        "alerted": alerted,
        "notified": notified,
        "mirrored": mirrored,
        "legacy_import": legacy_import,
        "state_path": str(own_state_path),
    }
