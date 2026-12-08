"""A PR push starts the Hermes review right away.

Background (hermes-finance#25, 2026-11-20): a ``synchronize`` was recorded
``handled`` but published nothing, and the due round only fired when the next
webhook event or the 15-minute reconcile ran. These tests pin the fix:

* the push publishes the queued ``Hermes review`` check and the standby comment
  immediately, and the round fire adopts (never duplicates) them;
* ``gh-sync due-reviews`` fires a due round with no other event and no
  reconcile, costs nothing when nothing is due, and is single-flight;
* the every-minute wrapper is silent unless something is actionable.

They drive the real handlers with the shared fake GitHub/kanban from the
acceptance suite, so they observe only HTTP requests, ``hermes kanban`` argv
and state rows.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gh_kanban_sync import checkruns, cli, duelock, prs, review_post
from gh_kanban_sync.context import build_context
from tests.test_acceptance_review_surface import (
    MARKER,
    NUMBER,
    REPO,
    SHA_A,
    SHA_B,
    SHA_C,
    _argvs,
    _check_patches,
    _check_posts,
    _comment_posts,
    _harness,
    _report,
    _round,
    _show_statuses,
    pr_event,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")


@pytest.fixture
def clock(monkeypatch):
    box = [T0]
    monkeypatch.setattr(prs, "utcnow", lambda: box[0])
    return box


def _after_window(ctx, base, extra=5):
    return base + timedelta(
        seconds=ctx.config.reviews.coalesce_seconds + extra
    )


def _reviewed_pr(tmp_path, shipped_config, clock):
    """A PR whose round 1 (head A) posted its verdict and whose card is done."""
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    review_post.post_review(ctx, REPO, NUMBER, _report(head_sha=SHA_A))
    runner.responses["show"] = _show_statuses("done")
    return ctx, runner, transport, github


def _queued_runs(github, sha):
    return [
        run
        for run in github.check_runs
        if run["head_sha"] == sha and run["status"] == "in_progress"
    ]


def _runs_on(github, sha):
    return [run for run in github.check_runs if run["head_sha"] == sha]


def _use_ctx_in_cli(monkeypatch, ctx):
    """Point ``gh-sync due-reviews`` at this test's context (and keep it open)."""
    monkeypatch.setattr(cli, "_load", lambda args: ctx.config)
    monkeypatch.setattr(cli, "build_context", lambda config: ctx)
    monkeypatch.setattr(ctx, "close", lambda: None)


# -- 1. the push publishes at once ----------------------------------------
def test_push_posts_queued_check_and_standby_before_the_window_ends(
    tmp_path, shipped_config, clock
):
    ctx, runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    comment_id = github.comments[0]["id"]
    posts_before = len(_check_posts(transport))

    clock[0] = T0 + timedelta(seconds=30)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    # No due pass has run: this is the state right after the webhook.
    queued = _queued_runs(github, SHA_B)
    assert len(queued) == 1
    assert queued[0]["name"] == checkruns.CHECK_NAME
    assert queued[0]["output"]["title"] == "Review queued · round 2"
    assert len(_check_posts(transport)) == posts_before + 1

    text = github.comments[0]["body"]
    assert MARKER in text
    assert "round 2" in text
    assert SHA_B[:7] in text
    assert "queued" in text
    assert len(github.comments) == 1
    assert github.comments[0]["id"] == comment_id

    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.review_due_at is not None
    assert entity.status == "debouncing"
    # No round has been dispatched yet.
    assert _argvs(runner, "reopen") == []
    assert _round(ctx) == 1


def test_same_sha_push_buys_no_new_check(tmp_path, shipped_config, clock):
    ctx, _runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    posts_before = len(_check_posts(transport))

    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_A))

    assert len(_check_posts(transport)) == posts_before
    assert _queued_runs(github, SHA_A) == []


def test_repeated_delivery_for_the_same_head_reuses_the_queued_check(
    tmp_path, shipped_config, clock
):
    ctx, _runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    posts = len(_check_posts(transport))

    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    assert len(_check_posts(transport)) == posts
    assert len(_runs_on(github, SHA_B)) == 1
    assert len(github.comments) == 1


def test_push_with_a_running_round_queues_the_new_head_and_leaves_the_old_alone(
    tmp_path, shipped_config, clock
):
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    runner.responses["show"] = _show_statuses("running", "running", "ready")
    comment_before = github.comments[0]["body"]

    clock[0] = T0 + timedelta(seconds=5)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    assert ctx.state.get_entity(REPO, "pr", NUMBER).status == "superseded"
    assert len(_queued_runs(github, SHA_B)) == 1
    # The in-flight round keeps its check and its standby line until the sweep
    # supersedes it; the sweep (not the push) owns the cancel and the reclaim.
    assert _check_patches(transport) == []
    assert _argvs(runner, "reclaim") == []
    assert github.comments[0]["body"] == comment_before

    results = prs.process_due_reviews(ctx, now=_after_window(ctx, clock[0]))
    assert [row["action"] for row in results] == ["reopened"]
    cancelled = [r for r in _runs_on(github, SHA_A)]
    assert [r["conclusion"] for r in cancelled] == ["cancelled"]
    assert len(_runs_on(github, SHA_B)) == 1
    assert len(github.check_runs) == 2
    assert SHA_B[:7] in github.comments[0]["body"]
    assert len(github.comments) == 1


def test_entity_missing_push_queues_check_and_standby_then_fire_reuses_them(
    tmp_path, shipped_config, clock
):
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    github.head_sha = SHA_A

    # The engine never saw `opened`: the first thing it hears is a push.
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_A))

    assert ctx.state.get_entity(REPO, "pr", NUMBER).card_id is None
    queued = _queued_runs(github, SHA_A)
    assert len(queued) == 1
    assert queued[0]["output"]["title"] == "Review queued · round 1"
    assert len(github.comments) == 1
    assert "round 1" in github.comments[0]["body"]

    results = prs.process_due_reviews(ctx, now=_after_window(ctx, T0))
    assert [row["action"] for row in results] == ["created"]
    assert len(_argvs(runner, "create")) == 1
    assert len(_runs_on(github, SHA_A)) == 1
    assert len(github.comments) == 1


def test_publish_failure_at_push_time_keeps_the_armed_timer(
    tmp_path, shipped_config, clock, monkeypatch
):
    ctx, _runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )

    def boom(*args, **kwargs):
        raise RuntimeError("github down")

    monkeypatch.setattr(checkruns, "publish_queued", boom)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.last_head_sha == SHA_B
    assert entity.review_due_at is not None
    assert entity.status == "debouncing"


def test_dry_run_push_makes_no_github_write(tmp_path, shipped_config, clock):
    ctx, _runner, transport, _github = _harness(tmp_path, shipped_config)
    ctx.dry_run = True
    before = len(transport.requests)

    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_A))

    writes = [
        r for r in transport.requests[before:] if r.method in ("POST", "PATCH")
    ]
    assert writes == []
    assert ctx.state.get_entity(REPO, "pr", NUMBER).review_due_at is not None


# -- 2. coalescing and idempotency ----------------------------------------
def test_two_quick_pushes_make_one_round_for_the_second_head(
    tmp_path, shipped_config, clock
):
    ctx, runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )

    clock[0] = T0 + timedelta(seconds=10)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    clock[0] = T0 + timedelta(seconds=25)
    github.head_sha = SHA_C
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_C))

    # Head B's push-time check is concluded, not left queued forever.
    (run_b,) = _runs_on(github, SHA_B)
    assert run_b["status"] == "completed"
    assert run_b["conclusion"] == "cancelled"
    assert "superseded by a newer push" in run_b["output"]["summary"]
    assert len(_queued_runs(github, SHA_C)) == 1
    assert len(github.comments) == 1
    assert SHA_C[:7] in github.comments[0]["body"]

    results = prs.process_due_reviews(ctx, now=_after_window(ctx, clock[0]))

    assert [row["action"] for row in results] == ["reopened"]
    assert len(_argvs(runner, "reopen")) == 1
    assert len(_argvs(runner, "edit")) == 1
    assert _round(ctx) == 2
    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.last_reviewed_sha == SHA_C
    # One run per pushed head, no fourth run from the round fire.
    assert len(_runs_on(github, SHA_B)) == 1
    assert len(_runs_on(github, SHA_C)) == 1
    assert len(_comment_posts(transport)) == 1
    # Nothing is left queued except head C's, which is now the round's run.
    assert [r["head_sha"] for r in github.check_runs if r["status"] == "in_progress"] == [SHA_C]


def test_push_time_check_and_round_fire_are_one_check_run(
    tmp_path, shipped_config, clock
):
    ctx, _runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    (queued,) = _queued_runs(github, SHA_B)
    posts = len(_check_posts(transport))

    prs.process_due_reviews(ctx, now=_after_window(ctx, T0))

    assert len(_check_posts(transport)) == posts
    (run,) = _runs_on(github, SHA_B)
    assert run["id"] == queued["id"]
    assert run["status"] == "in_progress"
    assert run["output"]["title"] == "Review queued · round 2"
    # The adopted run is the round's own: its verdict concludes this very id.
    review_post.post_review(
        ctx,
        REPO,
        NUMBER,
        _report(verdict="Ship", head_sha=SHA_B, round_no=2),
        card="t_c0de0001",
    )
    (run,) = _runs_on(github, SHA_B)
    assert run["id"] == queued["id"]
    assert run["status"] == "completed"
    assert len(github.comments) == 1


def test_round_fire_corrects_a_wrong_push_time_round_number(
    tmp_path, shipped_config, clock
):
    """Guess round 1 at push (card running), fire as round 2 (it finished)."""
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    runner.responses["show"] = _show_statuses("running")
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    (queued,) = _queued_runs(github, SHA_B)
    assert queued["output"]["title"] == "Review queued · round 1"

    # The round finishes (verdict posted) before the window ends.
    review_post.post_review(ctx, REPO, NUMBER, _report(head_sha=SHA_A))
    runner.responses["show"] = _show_statuses("done")
    prs.process_due_reviews(ctx, now=_after_window(ctx, T0))

    (run,) = _runs_on(github, SHA_B)
    assert run["id"] == queued["id"]
    assert run["output"]["title"] == "Review queued · round 2"
    assert _round(ctx) == 2


def test_pause_turns_the_queued_check_into_the_paused_run(
    tmp_path, shipped_config, clock
):
    ctx, _runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    checkruns.conclude_paused(ctx, REPO, NUMBER, expected_sha=SHA_B)

    (run,) = _runs_on(github, SHA_B)
    assert run["status"] == "completed"
    assert run["conclusion"] == "neutral"
    assert run["output"]["title"] == checkruns.PAUSED.title


def test_a_skipped_head_cancels_the_queued_check_of_the_older_push(
    tmp_path, shipped_config, clock
):
    ctx, _runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    assert len(_queued_runs(github, SHA_B)) == 1

    prs._mark_skipped(
        ctx,
        REPO,
        NUMBER,
        pr_event("synchronize", head_sha=SHA_C)["pull_request"],
        "review skipped: test",
    )

    (run_b,) = _runs_on(github, SHA_B)
    assert run_b["status"] == "completed"
    assert run_b["conclusion"] == "cancelled"


# -- 3. the due entry point -----------------------------------------------
def test_synchronize_alone_fires_its_round_through_due_reviews(
    tmp_path, shipped_config, clock, monkeypatch, capsys
):
    ctx, runner, transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    _use_ctx_in_cli(monkeypatch, ctx)

    clock[0] = T0 + timedelta(seconds=7)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    capsys.readouterr()

    # Inside the window the cron tick finds nothing due and does nothing.
    clock[0] = T0 + timedelta(seconds=30)
    assert cli.main(["due-reviews", "--json"]) == 0
    early = json.loads(capsys.readouterr().out)
    assert early["due"] == 0
    assert _argvs(runner, "reopen") == []

    # No other webhook event and no reconcile: only the due command.
    clock[0] = _after_window(ctx, T0 + timedelta(seconds=7))
    assert cli.main(["due-reviews", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)

    assert out["busy"] is False
    assert out["errors"] == []
    assert [row["action"] for row in out["results"]] == ["reopened"]
    assert len(_argvs(runner, "reopen")) == 1
    assert len(_argvs(runner, "edit")) == 1
    assert _round(ctx) == 2
    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.last_reviewed_sha == SHA_B
    assert entity.review_due_at is None
    (run,) = _runs_on(github, SHA_B)
    assert run["status"] == "in_progress"
    assert len(github.comments) == 1
    assert SHA_B[:7] in github.comments[0]["body"]
    # Nothing else ran: no repo listing, no head sweep.
    assert not any(
        "/orgs/" in r.url or r.url.endswith("/pulls") or "/pulls?" in r.url
        for r in transport.requests
    )


def test_due_reviews_with_nothing_due_touches_neither_github_nor_kanban(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    from gh_kanban_sync.transport import Transport

    class Boom(Transport):
        def __init__(self):
            self.calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("network used on a nothing-due pass")

    transport = Boom()
    runner_calls = []

    def runner(argv, env, timeout=None):
        runner_calls.append(argv)
        raise AssertionError("kanban used on a nothing-due pass")

    real_build = build_context

    def build(config):
        config = replace(config, github=replace(config.github, app_id=1))
        ctx = real_build(config, transport=transport, runner=runner)
        assert ctx.gh is not None  # a client exists, it must simply stay unused
        return ctx

    monkeypatch.setattr(cli, "build_context", build)

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--no-dry-run",
            "--json",
            "due-reviews",
        ]
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out["due"] == 0
    assert out["busy"] is False
    assert out["errors"] == [] and out["notifications"] == []
    assert transport.calls == 0
    assert runner_calls == []


def test_due_reviews_runs_one_sqlite_query_when_nothing_is_due(
    tmp_path, shipped_config
):
    ctx, runner, transport, _github = _harness(tmp_path, shipped_config)
    seen = []
    real = ctx.state.conn

    class Spy:
        def execute(self, sql, *args):
            seen.append(" ".join(sql.split()))
            return real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(real, name)

    ctx.state.conn = Spy()
    assert prs.run_due_pass(ctx) == []
    assert len(seen) == 1 and seen[0].startswith("SELECT * FROM entities")
    assert transport.requests == []
    assert runner.calls == []


# -- 4. single flight -------------------------------------------------------
def test_a_held_lock_makes_the_pass_skip_quietly(
    tmp_path, shipped_config, clock, monkeypatch, capsys
):
    ctx, runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    _use_ctx_in_cli(monkeypatch, ctx)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    clock[0] = _after_window(ctx, T0)
    capsys.readouterr()

    with duelock.try_hold(ctx) as held:
        assert held is True
        assert prs.process_due_reviews(ctx) == []
        assert prs.run_due_pass(ctx) is None
        assert cli.main(["due-reviews", "--json"]) == 0
        busy = json.loads(capsys.readouterr().out)
        assert busy["busy"] is True
        assert busy["results"] == [] and busy["errors"] == []
        assert _argvs(runner, "reopen") == []
        assert ctx.state.get_entity(REPO, "pr", NUMBER).review_due_at is not None

    # Released: the next pass dispatches the row, exactly once.
    assert [r["action"] for r in prs.process_due_reviews(ctx)] == ["reopened"]
    assert prs.process_due_reviews(ctx) == []
    assert len(_argvs(runner, "reopen")) == 1


def test_overlapping_pass_during_a_dispatch_cannot_dispatch_the_row_twice(
    tmp_path, shipped_config, clock
):
    ctx, runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    clock[0] = _after_window(ctx, T0)
    nested = []

    def edit_card(argv, env):
        # A second pass (cron, webhook tail or reconcile) starts mid-dispatch.
        nested.append(prs.process_due_reviews(ctx))
        return 0, "", ""

    runner.responses["edit"] = edit_card

    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["reopened"]
    assert nested == [[]]
    assert len(_argvs(runner, "edit")) == 1
    assert len(_argvs(runner, "reopen")) == 1


def test_the_lock_is_released_when_the_pass_raises(tmp_path, shipped_config):
    ctx, _runner, _transport, _github = _harness(tmp_path, shipped_config)

    with pytest.raises(RuntimeError):
        with duelock.try_hold(ctx):
            raise RuntimeError("pass blew up")

    with duelock.try_hold(ctx) as held:
        assert held is True


def test_a_failing_row_is_reported_once_an_hour(
    tmp_path, shipped_config, clock, monkeypatch, capsys
):
    ctx, _runner, _transport, github = _reviewed_pr(
        tmp_path, shipped_config, clock
    )
    _use_ctx_in_cli(monkeypatch, ctx)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    clock[0] = _after_window(ctx, T0)

    def boom(*args, **kwargs):
        raise RuntimeError("kanban exploded")

    monkeypatch.setattr(prs, "_sweep_one", boom)
    capsys.readouterr()

    assert cli.main(["due-reviews", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert [e for e in first["errors"] if "kanban exploded" in e]
    assert cli.main(["due-reviews", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    # Still failing and still due, but not re-reported every minute.
    assert [row["action"] for row in second["results"]] == ["error"]
    assert second["errors"] == []


# -- 5. the cron wrapper ----------------------------------------------------
DUE_SCRIPT = REPO_ROOT / "deploy" / "gh_kanban_sync_due.sh"

FAKE_DUE_CLI = """#!/usr/bin/env python3
import json, os, sys

assert sys.argv[1:] == ["due-reviews", "--json"], sys.argv
mode = os.environ.get("FAKE_DUE_MODE", "clean")
if mode == "fail":
    sys.stderr.write("gh-sync: boom\\n")
    sys.exit(3)
body = {"busy": False, "due": 0, "results": [], "errors": [], "notifications": []}
if mode == "busy":
    body["busy"] = True
elif mode == "dispatched":
    body["due"] = 1
    body["results"] = [{"repo": "x", "number": 1, "action": "reopened"}]
elif mode == "errors":
    body["due"] = 1
    body["errors"] = ["x#1: RuntimeError: kaboom"]
elif mode == "notify":
    body["notifications"] = json.loads(os.environ["FAKE_NOTIFICATIONS"])
elif mode == "garbage":
    print("not json")
    sys.exit(0)
print(json.dumps(body, sort_keys=True))
"""


def _run_due(tmp_path, mode, extra_env=None):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    shim = bindir / "gh-sync"
    shim.write_text(FAKE_DUE_CLI, encoding="utf-8")
    shim.chmod(0o755)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        GH_SYNC_BIN=str(shim), FAKE_DUE_MODE=mode, TMPDIR=str(tmpdir)
    )
    env.pop("GH_SYNC_PYTHON", None)
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(DUE_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("mode", ["clean", "busy", "dispatched"])
def test_due_wrapper_is_silent_when_clean_nothing_due_or_busy(tmp_path, mode):
    proc = _run_due(tmp_path, mode)
    assert proc.returncode == 0
    assert proc.stdout == "" and proc.stderr == ""
    assert list((tmp_path / "tmp").iterdir()) == []


def test_due_wrapper_prints_only_the_error_lines(tmp_path):
    proc = _run_due(tmp_path, "errors")
    assert proc.returncode == 0
    assert proc.stdout.splitlines() == [
        "gh-sync due-reviews error: x#1: RuntimeError: kaboom"
    ]


def test_due_wrapper_exits_two_on_cli_failure(tmp_path):
    proc = _run_due(tmp_path, "fail")
    assert proc.returncode == 2
    assert proc.stdout.splitlines() == ["gh-sync: boom"]
    assert _run_due(tmp_path, "garbage").returncode == 2


def test_due_wrapper_routes_notifications_like_the_reconcile_wrapper(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_hermes = bindir / "hermes"
    fake_hermes.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['FAKE_HERMES_SEND_LOG'], 'a') as h:\n"
        "    h.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n",
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)
    log = tmp_path / "send.log"
    notes = [
        {"kind": "dev", "target": "999", "text": "to dev", "direct": False, "dry_run": False},
        {"kind": "logs", "target": "111", "text": "to logs", "direct": False, "dry_run": False},
        {"kind": "logs", "target": "111", "text": "silent", "direct": False, "dry_run": True},
    ]
    proc = _run_due(
        tmp_path,
        "notify",
        {
            "FAKE_NOTIFICATIONS": json.dumps(notes),
            "FAKE_HERMES_SEND_LOG": str(log),
            "PATH": "%s:%s" % (bindir, os.environ["PATH"]),
        },
    )
    assert proc.returncode == 0
    assert proc.stdout.splitlines() == ["to logs"]
    sent = [json.loads(line) for line in log.read_text().splitlines()]
    assert sent == [
        {"argv": ["send", "-t", "discord:999", "-f", "-"], "stdin": "to dev"}
    ]


def test_activation_documents_the_due_cron_job():
    text = (REPO_ROOT / "deploy" / "ACTIVATE.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert 'hermes cron create "* * * * *"' in text
    assert "--script gh_kanban_sync_due.sh" in flat
    assert "--no-agent" in flat
    assert '"no_agent": true' in text
    assert '"script": "gh_kanban_sync_due.sh"' in text
    assert 'install -m 755 "<repo>/deploy/gh_kanban_sync_due.sh"' in text
    assert "script ignored" in text
    assert "script execution failed" in text
