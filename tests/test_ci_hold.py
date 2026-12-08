"""CI hold, minimal (``prs.ci_hold``): no Hermes check while fork CI awaits approval.

A fork PR head whose GitHub Actions runs all wait for a maintainer's approval
(``action_required``) gets no card, no round and no ``Hermes review`` check of
any kind: the missing required check is the merge block. #dev and the standby
comment are told once per head; the due pass re-reads the head every
``recheck_seconds`` and reviews it as usual once CI runs.

These tests drive the real webhook handlers, commands and due pass against a
stateful fake GitHub and observe HTTP requests, kanban argv and state rows.
"""

from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from gh_kanban_sync import checkruns, ci_hold, prs, render_review
from gh_kanban_sync.config import CiHoldConfig, ConfigError, _build_prs
from gh_kanban_sync.notify import NotifyError
from gh_kanban_sync.transport import Response
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_commands import comment_event
from tests.test_prs import make_ctx, pr_event
from tests.test_render_review import REPORT

REPO = "sur9e"
BASE = "example-org/sur9e"
FORK = "contrib/sur9e"
NUMBER = 44
SHA_A = "aa11" * 10
SHA_B = "bb22" * 10
PR_URL = "https://github.com/example-org/sur9e/pull/44"
HELD_WORDING = "CI awaiting maintainer approval (not run)"
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
CARD_WRITES = {"create", "assign", "edit", "reopen", "promote", "unblock"}


def held_run(run_id=5001, sha=SHA_A):
    return {
        "id": run_id,
        "name": "CI",
        "status": "completed",
        "conclusion": "action_required",
        "head_sha": sha,
    }


def started_run(run_id=5001, sha=SHA_A):
    run = held_run(run_id, sha)
    run.update(status="in_progress", conclusion=None)
    return run


class FakeGitHub:
    """GitHub as the gate sees it: one PR, Actions runs, checks and comments."""

    def __init__(self, *, fork=True):
        self.pr = {"head": SHA_A, "fork": fork, "state": "open", "merged": False}
        self.runs = {SHA_A: [held_run()]}
        self.run_pages = {}  # sha -> [body bytes | dict], served verbatim per page
        self.ci_down = 0
        self.pr_down = 0
        self.race = []  # heads pushed right after the next PR reads, one per read
        self.comment_down = False
        self.comments = []
        self.log = []  # (method, path, payload)

    def pr_payload(self):
        data = dict(pr_event(number=NUMBER, head_sha=self.pr["head"])["pull_request"])
        data.update(state=self.pr["state"], merged=self.pr["merged"])
        data["head"] = {
            "sha": self.pr["head"],
            "ref": "feat/x",
            "repo": {"full_name": FORK if self.pr["fork"] else BASE},
        }
        data["base"] = {"sha": "def456abc123", "ref": "main", "repo": {"full_name": BASE}}
        data["author_association"] = "FIRST_TIME_CONTRIBUTOR"
        return data

    def event(self, action):
        return {
            "action": action,
            "number": NUMBER,
            "pull_request": self.pr_payload(),
            "repository": {"name": REPO, "full_name": BASE},
        }

    def check_writes(self):
        return [
            (method, path)
            for method, path, _ in self.log
            if method in ("POST", "PATCH") and "/check-runs" in path
        ]

    def comment_posts(self):
        return [
            payload
            for method, path, payload in self.log
            if method == "POST" and path.endswith("/issues/%d/comments" % NUMBER)
        ]

    def __call__(self, method, url, headers=None, body=None):
        parts = urlsplit(url)
        path, query = parts.path, parse_qs(parts.query)
        payload = json.loads(body.decode("utf-8")) if body else None
        self.log.append((method, path, payload))

        if method == "GET" and path.endswith("/actions/runs"):
            if self.ci_down:
                self.ci_down -= 1
                raise RuntimeError("actions api is down")
            sha = (query.get("head_sha") or [""])[0]
            page = int((query.get("page") or ["1"])[0])
            if sha in self.run_pages:
                pages = self.run_pages[sha]
                served = pages[min(page, len(pages)) - 1]  # past the end: the last page again
                if isinstance(served, bytes):
                    return Response(
                        status=200, headers={"Content-Type": "application/json"}, body=served
                    )
                return json_response(200, served)
            runs = list(self.runs.get(sha, []))
            batch = runs[(page - 1) * 100 : page * 100]
            return json_response(200, {"total_count": len(runs), "workflow_runs": batch})
        if method == "GET" and path.endswith("/pulls/%d" % NUMBER):
            if self.pr_down:
                self.pr_down -= 1
                raise RuntimeError("pulls api is down")
            served = json_response(200, self.pr_payload())
            if self.race:  # the contributor pushes right after this read
                self.pr["head"] = self.race.pop(0)
            return served
        if method == "GET" and path.endswith("/pulls"):
            open_prs = [self.pr_payload()] if self.pr["state"] == "open" else []
            return json_response(200, open_prs)
        if method == "POST" and path.endswith("/check-runs"):
            return json_response(201, {"id": 7001, "head_sha": payload.get("head_sha")})
        if method == "PATCH" and "/check-runs/" in path:
            return json_response(200, {"id": int(path.rsplit("/", 1)[-1])})
        if method == "GET" and "/commits/" in path and path.endswith("/check-runs"):
            return json_response(200, {"total_count": 0, "check_runs": []})
        if method == "GET" and path.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "pending"})
        if method == "POST" and path.endswith("/reactions"):
            return json_response(201, {"id": 1})
        if method == "PATCH" and "/issues/comments/" in path:
            for comment in self.comments:
                if comment["id"] == int(path.rsplit("/", 1)[-1]):
                    comment["body"] = payload.get("body")
                    return json_response(200, dict(comment))
            return json_response(404, {})
        if "/issues/" in path and path.endswith("/comments"):
            if method == "POST":
                if self.comment_down:
                    return json_response(503, {"message": "Service Unavailable"})
                comment = {
                    "id": 900 + len(self.comments),
                    "body": payload.get("body"),
                    "html_url": PR_URL + "#issuecomment-%d" % (900 + len(self.comments)),
                    "updated_at": "2026-12-08T12:00:00Z",
                    "user": {"type": "Bot", "login": "example-app[bot]"},
                }
                self.comments.append(comment)
                return json_response(201, dict(comment))
            return json_response(200, [dict(c) for c in self.comments])
        if method == "GET" and (path.endswith("/files") or path.endswith("/commits")):
            return json_response(200, [])
        if method == "GET" and path.endswith("/reviews"):
            return json_response(200, [])
        return json_response(200, {})


@contextmanager
def no_checkruns(allow=()):
    """Every ``checkruns`` function records its call and raises while held.

    *allow* names read-only entry points left real; each runs against the
    untrapped module, so its own private helpers work.
    """
    calls = []
    saved = {
        name: fn
        for name, fn in vars(checkruns).items()
        if inspect.isfunction(fn) and fn.__module__ == checkruns.__name__
    }

    def trap(name):
        def raiser(*args, **kwargs):
            calls.append(name)
            raise AssertionError("checkruns.%s called while CI is held" % name)

        return raiser

    def real(name):
        def run(*args, **kwargs):
            vars(checkruns).update(saved)
            try:
                return saved[name](*args, **kwargs)
            finally:
                vars(checkruns).update(traps)

        return run

    traps = {name: real(name) if name in allow else trap(name) for name in saved}
    vars(checkruns).update(traps)
    try:
        yield calls
    finally:
        vars(checkruns).update(saved)


class Harness:
    def __init__(self, tmp_path, shipped_config, clock, *, fork=True, enabled=True, ping=True):
        self.github = FakeGitHub(fork=fork)
        self.clock = clock
        self.pings = []
        self.ping_errors = []
        self.runner = RecorderRunner()
        self.runner.responses["create"] = (0, json.dumps({"id": "t_c0de0001"}), "")
        reviews = replace(
            shipped_config.reviews,
            standby_comment=True,
            commands_mentions=("@acme-review",),
            coalesce_seconds=60,  # the shipped default
        )
        hold = CiHoldConfig(enabled=enabled, ping=ping, recheck_seconds=60)
        config = replace(
            shipped_config, reviews=reviews, prs=replace(shipped_config.prs, ci_hold=hold)
        )

        def notify_fn(context, kind, text, *, direct=False, repo=None):
            if self.ping_errors:
                raise self.ping_errors.pop(0)
            self.pings.append({"kind": kind, "text": text})
            return text

        self.ctx = make_ctx(
            tmp_path,
            config,
            self.runner,
            transport=FakeTransport([self.github] * 2000),
            notify_fn=notify_fn,
        )
        self.ctx.gh.sleep = lambda seconds: None

    def webhook(self, action):
        try:
            prs.handle_pull_request(self.ctx, self.github.event(action))
        except Exception as exc:  # router.SkipEvent for skipped deliveries
            if type(exc).__name__ != "SkipEvent":
                raise

    def command(self, text):
        from gh_kanban_sync import commands

        commands.handle_issue_comment(self.ctx, comment_event("@acme-review %s" % text))

    def push(self, sha, runs=None):
        self.github.pr["head"] = sha
        self.github.runs[sha] = [held_run(sha=sha)] if runs is None else runs
        self.webhook("synchronize")

    def due_pass(self, seconds=65):
        self.clock[0] = self.clock[0] + timedelta(seconds=seconds)
        return [row["action"] for row in prs.run_due_pass(self.ctx)]

    def approve(self, sha=SHA_A):
        self.github.runs[sha] = [started_run(sha=sha)]

    def card_writes(self):
        return [c for c in self.runner.calls if c["command"] in CARD_WRITES]

    def card_creates(self):
        return [c for c in self.runner.calls if c["command"] == "create"]

    def row(self):
        return self.ctx.state.get_entity(REPO, "pr", NUMBER)

    def standby_bodies(self):
        return [c["body"] for c in self.github.comments]


@pytest.fixture
def clock(monkeypatch):
    box = [T0]
    monkeypatch.setattr(prs, "utcnow", lambda: box[0])
    return box


@pytest.fixture
def h(tmp_path, shipped_config, clock):
    return Harness(tmp_path, shipped_config, clock)


def _held(h):
    with no_checkruns() as calls:
        h.webhook("opened")
        assert h.due_pass() == ["ci_held"]
    assert calls == []


# -- the hold ----------------------------------------------------------------
def test_fork_open_holds_with_no_card_no_round_and_no_check_write(h):
    with no_checkruns() as calls:
        h.webhook("opened")
        assert h.card_writes() == []
        assert h.row().review_due_at is not None  # the due pass decides

        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.github.check_writes() == []
    assert h.card_writes() == []
    row = h.row()
    assert row.status == "ci_held"
    assert row.review_due_at == prs.iso(h.clock[0] + timedelta(seconds=60))
    [ping] = h.pings
    assert ping["kind"] == "dev"
    assert PR_URL in ping["text"] and "Approve and run workflows" in ping["text"]
    assert "https://github.com/example-org/sur9e/actions/runs/5001" in ping["text"]
    [standby] = h.standby_bodies()
    assert HELD_WORDING in standby and PR_URL in standby


def test_a_held_head_is_rechecked_every_pass_without_repeating_anything(h):
    _held(h)

    with no_checkruns() as calls:
        for _ in range(3):
            assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert len(h.pings) == 1
    assert len(h.github.comment_posts()) == 1
    assert h.card_writes() == []
    reads = [p for m, p, _ in h.github.log if m == "GET" and p.endswith("/actions/runs")]
    assert len(reads) == 4


def test_approval_releases_the_head_into_a_normal_round(h):
    _held(h)
    h.approve()

    assert h.due_pass() == ["created"]

    assert len(h.card_creates()) == 1
    assert ("POST", "/repos/%s/check-runs" % BASE) in h.github.check_writes()
    assert h.row().review_due_at is None


def test_fork_push_publishes_nothing_until_the_due_pass_decides(h):
    _held(h)
    with no_checkruns() as calls:
        h.push(SHA_B)
        assert h.github.check_writes() == []
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.card_writes() == []
    # The new head is classified fresh: its own ping and standby line.
    assert len(h.pings) == 2 and SHA_B[:7] in h.standby_bodies()[-1]


def test_a_fork_head_first_seen_on_a_push_publishes_nothing_either(h):
    with no_checkruns() as calls:
        h.webhook("synchronize")  # the engine missed `opened`
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.github.check_writes() == [] and h.card_writes() == []


def test_a_close_the_webhook_missed_is_still_closed_by_the_due_pass(h):
    _held(h)
    h.github.pr["state"] = "closed"  # no `closed` delivery

    assert h.due_pass() == ["closed"]
    assert h.row().review_due_at is None


def test_a_head_that_already_went_to_a_reviewer_is_never_held(h):
    _held(h)
    h.command("full review")
    h.due_pass(seconds=5)
    assert len(h.card_creates()) == 1

    h.webhook("synchronize")  # a redelivered push for the same head
    actions = h.due_pass()

    assert actions and "ci_held" not in actions
    assert h.row().status != "ci_held"


# -- the dispatch is bound to the head the gate classified --------------------
SHA_C = "cc33" * 10


def _check_posts_for(h, sha):
    return [
        payload
        for method, path, payload in h.github.log
        if method == "POST" and path.endswith("/check-runs") and payload.get("head_sha") == sha
    ]


def test_a_head_pushed_after_the_gate_read_is_left_to_the_next_pass(h):
    h.approve()  # A's CI runs: the gate lets A through
    h.webhook("opened")
    h.github.runs[SHA_B] = [held_run(sha=SHA_B)]
    h.github.race = [SHA_B]  # B lands between the gate's read and the dispatch read

    with no_checkruns() as calls:
        assert h.due_pass() == ["deferred"]

    assert calls == []
    assert h.card_writes() == []
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) is None
    assert h.row().review_due_at is not None  # still due

    with no_checkruns() as calls:
        assert h.due_pass() == ["ci_held"]  # the next pass classifies B

    assert calls == []
    assert h.card_writes() == [] and h.github.check_writes() == []
    assert h.row().status == "ci_held"
    assert SHA_B[:7] in h.standby_bodies()[-1] and len(h.pings) == 1


def test_a_head_the_gate_could_not_read_is_left_to_the_next_pass(h):
    h.github.pr_down = 1  # the gate's PR read fails; the dispatch read succeeds
    h.webhook("opened")

    with no_checkruns() as calls:
        assert h.due_pass() == ["deferred"]
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.card_writes() == [] and h.github.check_writes() == []


def test_a_head_pushed_during_a_supersede_is_not_dispatched_either(h, monkeypatch):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    h.approve()
    h.webhook("opened")
    assert h.due_pass() == ["created"]  # round 1 runs on A
    shows = iter(["running", "running"])  # the push's read, then the due pass's
    h.runner.responses["show"] = lambda argv, env: (
        0,
        json.dumps({"task": {"id": "t_c0de0001", "status": next(shows, "ready")}}),
        "",
    )
    h.push(SHA_B, runs=[started_run(sha=SHA_B)])
    h.github.runs[SHA_C] = [held_run(sha=SHA_C)]
    h.github.race = [SHA_C]  # C lands between the gate's read of B and the dispatch read
    writes = len(h.card_writes())

    assert h.due_pass() == ["deferred"]

    assert len(h.card_writes()) == writes
    assert _check_posts_for(h, SHA_B) == [] and _check_posts_for(h, SHA_C) == []
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) == SHA_A
    assert h.due_pass() == ["ci_held"]
    assert len(h.card_writes()) == writes and _check_posts_for(h, SHA_C) == []


def test_a_same_repo_head_pushed_after_the_gate_read_is_dispatched_as_today(
    tmp_path, shipped_config, clock
):
    h = Harness(tmp_path, shipped_config, clock, fork=False)
    h.webhook("synchronize")  # the engine missed `opened`: the due pass creates the card
    h.github.race = [SHA_B]

    assert h.due_pass() == ["created"]
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) == SHA_B


SHA_D = "dd44" * 10
# A webhook can move the row between the dispatch's write of the live head and its
# read-back. The round is built from that row, so it must hold the gated head.


def _card(h, *statuses, then):
    shows = iter(statuses)
    h.runner.responses["show"] = lambda argv, env: (
        0,
        json.dumps({"task": {"id": "t_c0de0001", "status": next(shows, then)}}),
        "",
    )


def _round_one_on_c(h, monkeypatch):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    h.github.pr["head"] = SHA_C
    h.approve(SHA_C)
    h.webhook("opened")
    h.due_pass()  # a fork's round 1 starts here, a same-repo PR's at open
    assert len(h.card_creates()) == 1
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) == SHA_C


def _a_with_its_webhook_in_flight(h):
    h.github.pr["head"] = SHA_A  # both of the due pass's reads see A, the row does not
    h.approve(SHA_A)


def _push_lands_after_the_refresh(h, monkeypatch, sha):
    """*sha*'s push webhook runs right after the dispatch writes A back to the row.

    The read-back then returns *sha*: the row the round would be built from.
    """
    real = h.ctx.state.upsert_entity

    def upsert(repo, kind, number, **fields):
        real(repo, kind, number, **fields)
        if fields == {"last_head_sha": SHA_A}:  # the dispatch's refresh write
            monkeypatch.setattr(h.ctx.state, "upsert_entity", real)
            h.push(sha)

    monkeypatch.setattr(h.ctx.state, "upsert_entity", upsert)


def _nothing_dispatched_for_b(h, writes):
    assert len(h.card_writes()) == writes  # no brief, no reopen
    assert _check_posts_for(h, SHA_B) == []
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) == SHA_C
    assert prs.current_round_for(h.ctx, REPO, NUMBER) == 1
    assert not any(SHA_B[:7] in " ".join(c["argv"]) for c in h.runner.calls)
    row = h.row()
    assert row.last_head_sha == SHA_B and row.review_due_at is not None  # still due
    with no_checkruns() as calls:
        assert h.due_pass() == ["ci_held"]  # the next pass classifies B
    assert calls == [] and len(h.card_writes()) == writes


@pytest.mark.parametrize("card", ["ready", "review", "done", "archived"])
def test_a_row_head_moved_after_the_refresh_is_never_dispatched(h, monkeypatch, card):
    _round_one_on_c(h, monkeypatch)
    _card(h, then=card)
    h.push(SHA_D)  # D's CI is held: the row is re-checked every minute
    assert h.due_pass() == ["ci_held"]
    _a_with_its_webhook_in_flight(h)
    writes = len(h.card_writes())
    _push_lands_after_the_refresh(h, monkeypatch, SHA_B)

    assert h.due_pass() == ["deferred"]

    _nothing_dispatched_for_b(h, writes)


def test_a_row_head_moved_during_a_supersede_is_never_dispatched(h, monkeypatch):
    _round_one_on_c(h, monkeypatch)
    _card(h, "running", "running", then="ready")  # D's push read, the due pass's, reclaimed
    h.push(SHA_D, runs=[started_run(sha=SHA_D)])
    _a_with_its_webhook_in_flight(h)
    writes = len(h.card_writes())
    _push_lands_after_the_refresh(h, monkeypatch, SHA_B)

    assert h.due_pass() == ["deferred"]

    assert [c["command"] for c in h.runner.calls].count("reclaim") == 1
    _nothing_dispatched_for_b(h, writes)


def test_a_same_repo_row_head_moved_after_the_refresh_is_dispatched_as_today(
    tmp_path, shipped_config, clock, monkeypatch
):
    h = Harness(tmp_path, shipped_config, clock, fork=False)
    _round_one_on_c(h, monkeypatch)
    _card(h, then="ready")
    h.push(SHA_D)
    _a_with_its_webhook_in_flight(h)
    _push_lands_after_the_refresh(h, monkeypatch, SHA_B)

    assert h.due_pass() == ["reopened"]
    assert prs.round_sha_for(h.ctx, REPO, NUMBER) == SHA_B


# -- fail open ---------------------------------------------------------------
@pytest.mark.parametrize(
    "pages",
    [
        [b"null"],
        [b"{}"],
        [b"[]"],
        [{"total_count": 2, "workflow_runs": [held_run()]}, {"total_count": 2, "workflow_runs": []}],
        [{"total_count": True, "workflow_runs": [held_run()]}],
        [{"total_count": 2, "workflow_runs": [held_run(), dict(started_run(5002), head_sha=None)]}],
        [{"total_count": 1, "workflow_runs": [dict(held_run(), id=True)]}],
        [{"total_count": 2, "workflow_runs": [held_run()]}, {"total_count": 2, "workflow_runs": [held_run()]}],
        [{"total_count": 1, "workflow_runs": [held_run(), held_run()]}],
        [{"total_count": 3, "workflow_runs": [held_run()]}, {"total_count": 2, "workflow_runs": [held_run(5002)]}],
    ],
    ids=[
        "null", "empty-object", "bare-list", "truncated", "bool-count", "no-head-sha", "bool-id",
        "repeated-id", "repeated-id-one-page", "shifted-total",
    ],
)
def test_malformed_ci_state_never_holds(h, pages, caplog):
    h.github.run_pages[SHA_A] = pages
    h.webhook("opened")

    assert h.due_pass() == ["created"]

    assert len(h.card_creates()) == 1
    assert h.pings == []
    assert any(getattr(r, "event", None) == "prs.ci_hold_check_failed" for r in caplog.records)


def test_a_listing_that_ends_short_is_rejected_where_it_ends(h):
    h.github.run_pages[SHA_A] = [
        {"total_count": 2, "workflow_runs": [held_run()]},
        {"total_count": 2, "workflow_runs": []},
    ]

    with pytest.raises(ValueError):
        ci_hold.held_runs(h.ctx, REPO, SHA_A)

    assert [p for _, p, _ in h.github.log if p.endswith("/actions/runs")] == [
        "/repos/%s/actions/runs" % BASE
    ] * 2


def test_unreadable_ci_state_never_holds(h, caplog):
    h.github.ci_down = 1
    h.webhook("opened")

    assert h.due_pass() == ["created"]

    assert len(h.card_creates()) == 1
    assert any(getattr(r, "event", None) == "prs.ci_hold_check_failed" for r in caplog.records)


# -- what is never gated -----------------------------------------------------
@pytest.mark.parametrize(
    "runs",
    [[], [started_run()], [held_run(5001), started_run(5002)]],
    ids=["no-workflows", "runs-started", "one-started"],
)
def test_heads_without_an_all_held_ci_are_reviewed_as_usual(h, runs):
    h.github.runs[SHA_A] = runs
    h.webhook("opened")

    assert h.due_pass() == ["created"]
    assert h.pings == []


def test_same_repo_pr_is_dispatched_on_open_as_today(tmp_path, shipped_config, clock):
    h = Harness(tmp_path, shipped_config, clock, fork=False)

    h.webhook("opened")

    assert len(h.card_creates()) == 1
    assert not any(p.endswith("/actions/runs") for _, p, _ in h.github.log)


def test_disabled_hold_reviews_a_fork_pr_on_open_as_today(tmp_path, shipped_config, clock):
    h = Harness(tmp_path, shipped_config, clock, enabled=False)

    h.webhook("opened")
    h.push(SHA_B)

    assert len(h.card_creates()) == 1
    assert ("POST", "/repos/%s/check-runs" % BASE) in h.github.check_writes()


# -- commands ----------------------------------------------------------------
@pytest.mark.parametrize("verb", ["review", "full review"])
def test_review_command_forces_a_round_on_the_held_head(h, verb):
    _held(h)

    h.command(verb)
    h.due_pass(seconds=5)

    [create] = h.card_creates()
    brief = create["body"] or ""
    assert HELD_WORDING in brief
    assert '"awaiting_approval"' in brief


def test_a_force_for_an_older_head_does_not_lift_the_hold(h):
    _held(h)
    h.command("review")  # issued against SHA_A
    h.push(SHA_B)

    with no_checkruns() as calls:
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.card_writes() == []


def test_pause_and_resume_on_a_held_head_write_no_check_of_any_kind(h):
    _held(h)

    # Trapped from the first pause through the end. `pending` is reconcile's
    # local read of unfinished check records; it never writes.
    with no_checkruns(allow=("pending",)) as calls:
        h.command("pause")
        assert h.row().review_due_at is None  # pause wins over the recheck
        assert h.due_pass() == []
        prs.reconcile_prs(h.ctx, BASE)

        h.command("resume")
        assert h.due_pass(seconds=5) == ["ci_held"]
        prs.reconcile_prs(h.ctx, BASE)
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.github.check_writes() == []  # the missing check still blocks merge
    assert h.row().status == "ci_held" and not prs.paused(h.ctx, REPO, NUMBER)
    assert len(h.pings) == 1
    assert h.card_writes() == []


def _paused_check_posts(h):
    return [
        payload
        for method, path, payload in h.github.log
        if method == "POST" and path.endswith("/check-runs")
        and payload.get("conclusion") == "neutral"
        and (payload.get("output") or {}).get("title") == "Review paused"
    ]


@pytest.mark.parametrize("ci", ["unreadable", "approved"])
def test_pause_posts_the_paused_check_as_today_unless_the_head_is_known_held(h, ci):
    _held(h)
    if ci == "unreadable":
        h.github.ci_down = 1
    else:
        h.approve()

    h.command("pause")

    [check] = _paused_check_posts(h)
    assert check["head_sha"] == SHA_A
    assert prs.paused(h.ctx, REPO, NUMBER)


def _held_line(body):
    return HELD_WORDING in body and "Approve and run workflows" in body and PR_URL in body


def _comment_writes(h):
    return [
        m for m, p, _ in h.github.log
        if m in ("POST", "PATCH") and "/comments" in p and not p.endswith("/reactions")
    ]


def test_status_on_a_held_head_keeps_the_approve_instructions(h):
    _held(h)

    h.command("status")
    assert h.due_pass() == ["ci_held"]

    [body] = h.standby_bodies()
    assert _held_line(body)
    writes = len(_comment_writes(h))
    assert h.due_pass() == ["ci_held"]
    assert len(_comment_writes(h)) == writes  # restored once, not rewritten every pass
    assert len(h.pings) == 1


def test_resume_on_a_held_head_restores_the_held_line_over_the_paused_text(h):
    _held(h)
    h.command("pause")
    assert "— paused" in h.standby_bodies()[-1]

    h.command("resume")
    assert h.due_pass(seconds=5) == ["ci_held"]

    [body] = h.standby_bodies()
    assert _held_line(body) and "paused" not in body
    assert len(h.pings) == 1


def test_close_clears_the_hold(h):
    _held(h)

    h.github.pr["state"] = "closed"
    h.webhook("closed")

    row = h.row()
    assert row.status == "closed" and row.review_due_at is None
    assert h.ctx.state.meta_get("pr_ci_hold:%s#%d" % (REPO, NUMBER)) is None
    assert h.due_pass() == []


def test_reopen_of_a_held_fork_pr_goes_back_through_the_due_pass(h):
    _held(h)
    h.github.pr["state"] = "closed"
    h.webhook("closed")
    h.github.pr["state"] = "open"

    with no_checkruns() as calls:
        h.webhook("reopened")
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.card_writes() == []


def test_reconcile_backfill_leaves_a_fork_pr_to_the_due_pass(h):
    with no_checkruns() as calls:
        prs.backfill_open_prs(h.ctx, BASE)
        assert h.card_writes() == []
        assert h.due_pass() == ["ci_held"]

    assert calls == []
    assert h.card_writes() == []


# -- delivery ----------------------------------------------------------------
def test_a_failed_ping_or_comment_is_retried_and_recorded_only_once_sent(h):
    h.ping_errors.append(NotifyError("discord is down"))
    h.github.comment_down = True
    h.webhook("opened")

    assert h.due_pass() == ["ci_held"]
    assert h.pings == [] and h.standby_bodies() == []
    h.github.comment_down = False

    assert h.due_pass() == ["ci_held"]
    assert h.due_pass() == ["ci_held"]

    assert len(h.pings) == 1
    assert len(h.standby_bodies()) == 1


def test_ping_off_still_posts_the_standby_line(tmp_path, shipped_config, clock):
    h = Harness(tmp_path, shipped_config, clock, ping=False)
    h.webhook("opened")

    assert h.due_pass() == ["ci_held"]

    assert h.pings == []
    assert len(h.standby_bodies()) == 1


# -- reviewer wording and config ---------------------------------------------
def test_report_ci_awaiting_approval_renders_the_held_wording():
    report = dict(REPORT, ci={"status": "awaiting_approval"})

    assert HELD_WORDING in render_review.render_body(report)
    assert render_review.validate_report(report)["ci"] == {"status": "awaiting_approval"}
    with pytest.raises(render_review.ReviewReportError):
        render_review.validate_report(dict(REPORT, ci={"status": "failing"}))


def test_ci_hold_config_defaults_off_and_rejects_bad_values():
    assert _build_prs({}).ci_hold == CiHoldConfig(enabled=False, ping=True, recheck_seconds=60)
    built = _build_prs({"ci_hold": {"enabled": True, "ping": False, "recheck_seconds": 120}})
    assert built.ci_hold == CiHoldConfig(enabled=True, ping=False, recheck_seconds=120)
    for bad in (
        {"enabled": "yes"},
        {"ping": "text"},
        {"recheck_seconds": 0},
        {"recheck": 60},
    ):
        with pytest.raises(ConfigError):
            _build_prs({"ci_hold": bad})
