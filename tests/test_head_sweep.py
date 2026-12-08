"""Open-PR head sweep: a head whose webhook was lost is replayed once.

The gateway-down case: a ``synchronize`` (or ``opened``) reached the forwarder
while nothing listened, so GitHub never redelivered it. The reconcile pass has
to notice the live head and run the same handler the webhook would have run.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from gh_kanban_sync import prs, reconcile
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_prs import (
    RELEASE_BRANCH,
    RELEASE_LOGIN,
    RELEASE_RUN_TITLE,
    _check_run_posts,
    _commands,
    _release_posts,
    github_responder,
    github_transport,
    make_ctx,
    pr_event,
    pr_item,
    release_transport,
)

REPO = "example-org/sur9e"
OLD_SHA = "sha000000000"
NEW_SHA = "sha111111111"
WEBHOOK_SHA = "sha222222222"
START = datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    box = [START]
    monkeypatch.setattr(prs, "utcnow", lambda: box[0])
    return box


@pytest.fixture
def replayed(monkeypatch):
    """Record which webhook action each replay used, then run the real handler."""
    calls = []
    real = prs.handle_pull_request

    def spy(ctx, payload):
        calls.append((payload["action"], payload["number"]))
        return real(ctx, payload)

    monkeypatch.setattr(prs, "handle_pull_request", spy)
    return calls


def _runner():
    runner = RecorderRunner()
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_card", "status": "ready"}}),
        "",
    )
    return runner


def _seed_reviewed_pr(ctx, number=44, head=OLD_SHA):
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        number,
        card_id="t_card",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )


def _release_item(number=47, head_sha=NEW_SHA, *, draft=False):
    """A listed Release Please PR in the shape GitHub returns it."""
    item = pr_item(
        number,
        login=RELEASE_LOGIN,
        draft=draft,
        head_ref=RELEASE_BRANCH,
        head_sha=head_sha,
    )
    item["head"]["repo"] = {"full_name": REPO}
    item["base"]["repo"] = {"full_name": REPO}
    return item


def _urls(transport):
    return [(r.method, r.url.split("?", 1)[0]) for r in transport.requests]


def _row(ctx, number=44, repo="sur9e"):
    entity = ctx.state.get_entity(repo, "pr", number)
    return (
        entity.status,
        entity.last_head_sha,
        entity.review_due_at,
        entity.card_id,
    )


def test_missed_head_is_replayed_once_and_logged(
    tmp_path, shipped_config, clock, replayed, caplog
):
    caplog.set_level(logging.INFO)
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)
    items = [pr_item(44, head_sha=NEW_SHA)]

    first = prs.sweep_open_heads(ctx, REPO, items=items)

    assert replayed == [("synchronize", 44)]
    assert first["stale"] == 1 and first["replayed"] == 1
    status, head, due, card = _row(ctx)
    assert head == NEW_SHA
    assert status == "debouncing"
    assert due == prs.iso(
        START + timedelta(seconds=ctx.config.reviews.coalesce_seconds)
    )
    assert card == "t_card"

    second = prs.sweep_open_heads(ctx, REPO, items=items)

    assert replayed == [("synchronize", 44)]
    assert second["stale"] == 0 and second["replayed"] == 0
    assert _row(ctx)[1] == NEW_SHA

    events = [
        r
        for r in caplog.records
        if getattr(r, "event", "") == "reconcile.prs_head_sweep"
    ]
    assert len(events) == 2
    assert "1 stale, 1 replayed" in events[0].getMessage()


def test_sweep_matches_the_webhook_handler_for_the_same_head(
    tmp_path, shipped_config, clock
):
    """The replay must leave exactly the state the live event would have left."""

    def run(sub, via_sweep):
        runner = _runner()
        transport = github_transport({"head_sha": NEW_SHA})
        ctx = make_ctx(tmp_path / sub, shipped_config, runner, transport=transport)
        _seed_reviewed_pr(ctx)
        if via_sweep:
            prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])
        else:
            prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=NEW_SHA))
        return _row(ctx), _commands(runner), len(_check_run_posts(transport))

    assert run("sweep", True) == run("webhook", False)


def test_unchanged_head_is_a_noop(tmp_path, shipped_config, clock, replayed):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx, head=NEW_SHA)
    before = _row(ctx)

    summary = prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == []
    assert summary["stale"] == 0
    assert _row(ctx) == before
    assert _commands(runner) == []
    assert transport.requests == []


def test_paused_pr_stays_paused_and_publishes_only_the_paused_check(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)
    prs.set_paused(ctx, "sur9e", 44, head_sha=OLD_SHA)

    prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == [("synchronize", 44)]
    status, head, due, _card = _row(ctx)
    assert status == "paused"
    assert head == NEW_SHA
    assert due is None
    assert _commands(runner) == []
    posts = _check_run_posts(transport)
    assert len(posts) == 1
    body = json.loads(posts[0].body.decode("utf-8"))
    assert body["head_sha"] == NEW_SHA
    assert body["output"]["title"] == "Review paused"


def test_pause_row_without_an_entity_never_opens_a_card(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.meta_set(prs._paused_key("sur9e", 44), prs.iso(START))

    prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == [("synchronize", 44)]
    assert _row(ctx)[0] == "paused"
    assert _commands(runner).count("create") == 0


def test_draft_pr_is_ignored(tmp_path, shipped_config, clock, replayed):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)

    summary = prs.sweep_open_heads(
        ctx,
        REPO,
        items=[
            pr_item(44, head_sha=NEW_SHA, draft=True),
            pr_item(45, head_sha=NEW_SHA, draft=True),
        ],
    )

    assert replayed == []
    assert summary["stale"] == 0
    assert _row(ctx)[1] == OLD_SHA
    assert ctx.state.get_entity("sur9e", "pr", 45) is None
    assert _commands(runner) == []
    assert transport.requests == []


def test_release_pr_is_routed_to_the_existing_skip(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)

    summary = prs.sweep_open_heads(
        ctx,
        REPO,
        items=[
            pr_item(
                44,
                head_sha=NEW_SHA,
                head_ref="release-please--branches--main",
            )
        ],
    )

    assert replayed == [("synchronize", 44)]
    assert summary["skipped"] == 1 and summary["replayed"] == 0
    assert _row(ctx)[1] == OLD_SHA
    assert _commands(runner) == []


def test_missed_opened_pr_gets_a_card_like_the_webhook(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    prs.sweep_open_heads(ctx, REPO, items=[pr_item(46, head_sha=NEW_SHA)])

    assert replayed == [("opened", 46)]
    entity = ctx.state.get_entity("sur9e", "pr", 46)
    assert entity.card_id == "t_created"
    assert entity.last_head_sha == NEW_SHA
    assert _commands(runner).count("create") == 1


def test_api_failure_in_one_repo_does_not_stop_the_others(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    repos = [
        {
            "id": 101,
            "name": "sur9e",
            "full_name": "example-org/sur9e",
            "archived": False,
            "disabled": False,
        },
        {
            "id": 103,
            "name": "hermes-finance",
            "full_name": "example-org/hermes-finance",
            "archived": False,
            "disabled": False,
        },
    ]

    def respond(method, url, headers=None, body=None):
        if "/orgs/example-org/repos" in url:
            return json_response(200, repos)
        if "/repos/example-org/sur9e/pulls" in url:
            raise RuntimeError("github is down")
        if "/repos/example-org/hermes-finance/pulls/45" in url:
            return json_response(200, pr_item(45, head_sha=NEW_SHA))
        if "/repos/example-org/hermes-finance/pulls" in url:
            return json_response(200, [pr_item(45, head_sha=NEW_SHA)])
        return json_response(200, {})

    runner = _runner()
    transport = FakeTransport([respond] * 40)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "hermes-finance",
        "pr",
        45,
        card_id="t_hf",
        board="hermes-finance",
        last_head_sha=OLD_SHA,
        last_reviewed_sha=OLD_SHA,
        status="review_requested",
    )
    monkeypatch.setattr(reconcile, "_reconcilers", {"pr": [prs.reconcile_prs]})

    summary = reconcile.run_reconcile(ctx)

    assert replayed == [("synchronize", 45)]
    assert _row(ctx, 45, repo="hermes-finance")[1] == NEW_SHA
    assert summary["repos"] == 2
    assert summary["kinds"]["pr"]["errors"] == 0


def test_missed_head_gets_its_check_on_the_next_reconcile_pass(
    tmp_path, shipped_config, clock, replayed
):
    """The #51 shape: a push lands while nothing listens, the next pass posts the check.

    Pass 1 notices the live head, arms the coalesce timer and publishes the
    queued check. Pass 2, after the timer, dispatches the round on that check.
    """
    head = "52be80a1f0e2d3c4b5a6978899aabbccddeeff00"
    runner = _runner()
    listing = [pr_item(51, head_sha=head, head_ref="feat/anything")]
    fallback = github_responder({"head_sha": head})

    def respond(method, url, headers=None, body=None):
        if "/pulls?" in url or url.endswith("/pulls"):
            return json_response(200, listing)
        return fallback(method, url, headers, body)

    transport = FakeTransport([respond] * 60)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx, number=51, head="9f1c2d3e4a5b6c7d8e9fa0b1c2d3e4f5a6b7c8d9")

    prs.reconcile_prs(ctx, "example-org/sur9e")
    assert _row(ctx, 51)[1] == head
    assert _row(ctx, 51)[0] == "debouncing"
    # The replayed push publishes its queued check right away.
    queued = _check_run_posts(transport)
    assert len(queued) == 1
    assert json.loads(queued[0].body.decode("utf-8"))["head_sha"] == head

    clock[0] = START + timedelta(seconds=ctx.config.reviews.coalesce_seconds + 1)
    prs.reconcile_prs(ctx, "example-org/sur9e")

    # The due round adopts that check instead of posting a second one.
    posts = _check_run_posts(transport)
    assert len(posts) == 1
    assert json.loads(posts[0].body.decode("utf-8"))["head_sha"] == head
    assert replayed == [("synchronize", 51)]


def test_entityless_release_pr_gets_no_state_and_one_check_across_passes(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = release_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    items = [_release_item(47)]

    first = prs.sweep_open_heads(ctx, REPO, items=items)
    posts_after_first = len(_check_run_posts(transport))
    second = prs.sweep_open_heads(ctx, REPO, items=items)

    assert first["release_checked"] == 1 and first["skipped"] == 0
    assert posts_after_first == 1
    # The stub never lists the posted run back, so the second pass relies on
    # the publish dedupe: still exactly one run on the head.
    assert len(_check_run_posts(transport)) == 1
    for summary in (first, second):
        assert summary["stale"] == 0 and summary["replayed"] == 0
        assert summary["errors"] == 0
    assert replayed == []
    assert ctx.state.get_entity("sur9e", "pr", 47) is None
    assert _commands(runner) == []


def test_entityless_release_pr_without_a_run_is_release_checked_once(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    runner = _runner()
    transport = release_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    calls = []
    monkeypatch.setattr(prs, "_release_check", lambda *args: calls.append(args))
    item = _release_item(47)

    summary = prs.sweep_open_heads(ctx, REPO, items=[item])

    assert calls == [(ctx, "sur9e", 47, item)]
    assert summary["release_checked"] == 1
    assert summary["skipped"] == 0 and summary["errors"] == 0
    # Only the run lookup: the guards' file and commit reads belong to
    # _release_check, which is stubbed here.
    assert [method for method, _url in _urls(transport)] == ["GET"]
    assert _urls(transport)[0][1].endswith("/commits/%s/check-runs" % NEW_SHA)
    assert replayed == []
    assert ctx.state.get_entity("sur9e", "pr", 47) is None
    assert _commands(runner) == []


def test_entityless_release_pr_with_a_run_reads_nothing_else(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    runner = _runner()
    transport = release_transport(runs={NEW_SHA: [{"id": 1, "status": "completed"}]})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    calls = []
    monkeypatch.setattr(prs, "_release_check", lambda *args: calls.append(args))

    summary = prs.sweep_open_heads(ctx, REPO, items=[_release_item(47)])

    assert calls == []
    assert summary["skipped"] == 1 and summary["release_checked"] == 0
    assert [method for method, _url in _urls(transport)] == ["GET"]
    assert _urls(transport)[0][1].endswith("/commits/%s/check-runs" % NEW_SHA)
    assert not any(
        url.endswith(("/files", "/commits")) for _method, url in _urls(transport)
    )
    assert replayed == []
    assert ctx.state.get_entity("sur9e", "pr", 47) is None
    assert _commands(runner) == []


def test_draft_release_pr_is_not_checked(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    runner = _runner()
    transport = release_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    calls = []
    monkeypatch.setattr(prs, "_release_check", lambda *args: calls.append(args))

    summary = prs.sweep_open_heads(ctx, REPO, items=[_release_item(47, draft=True)])

    assert calls == []
    assert summary["release_checked"] == 0
    assert transport.requests == []
    assert _commands(runner) == []


def test_entityless_generic_bot_pr_is_still_skipped(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    runner = _runner()
    transport = release_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    calls = []
    monkeypatch.setattr(prs, "_release_check", lambda *args: calls.append(args))
    item = pr_item(48, login=RELEASE_LOGIN, head_ref="chore/bump", head_sha=NEW_SHA)

    summary = prs.sweep_open_heads(ctx, REPO, items=[item])

    assert calls == []
    assert summary["skipped"] == 1 and summary["release_checked"] == 0
    assert transport.requests == []
    assert replayed == []
    assert ctx.state.get_entity("sur9e", "pr", 48) is None
    assert _commands(runner) == []


def test_failed_run_read_is_an_error_and_the_sweep_continues(
    tmp_path, shipped_config, clock, replayed, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING)
    runner = _runner()
    release = release_transport(runs_status=500)
    fallback = github_responder({"head_sha": NEW_SHA})
    failing_runs = release.responses[0]

    def respond(method, url, headers=None, body=None):
        if "/pulls/" in url:
            return fallback(method, url, headers, body)
        return failing_runs(method, url, headers, body)

    transport = FakeTransport([respond] * 20)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    calls = []
    monkeypatch.setattr(prs, "_release_check", lambda *args: calls.append(args))

    summary = prs.sweep_open_heads(
        ctx,
        REPO,
        items=[_release_item(47), pr_item(46, head_sha=NEW_SHA)],
    )

    assert calls == []
    assert summary["errors"] == 1 and summary["first_error"]
    assert summary["release_checked"] == 0 and summary["skipped"] == 0
    assert replayed == [("opened", 46)]
    assert summary["replayed"] == 1
    assert ctx.state.get_entity("sur9e", "pr", 47) is None
    assert ctx.state.get_entity("sur9e", "pr", 46) is not None
    warnings = [
        r
        for r in caplog.records
        if getattr(r, "event", "") == "reconcile.prs_head_sweep_failed"
    ]
    assert len(warnings) == 1


def test_ordinary_prs_make_no_release_lookups(
    tmp_path, shipped_config, clock, replayed
):
    """A stale ordinary PR costs one live PR GET; an unchanged head costs nothing."""
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx, number=44)
    _seed_reviewed_pr(ctx, number=45, head=NEW_SHA)

    summary = prs.sweep_open_heads(
        ctx,
        REPO,
        items=[pr_item(44, head_sha=NEW_SHA), pr_item(45, head_sha=NEW_SHA)],
    )

    assert summary["release_checked"] == 0
    assert replayed == [("synchronize", 44)]
    urls = _urls(transport)
    assert urls[0] == (
        "GET",
        "https://api.github.com/repos/example-org/sur9e/pulls/44",
    )
    # Whatever the replayed handler does afterwards, the sweep itself made no
    # release lookup: no PR 45 read, no files or commits listing.
    assert not any("/pulls/45" in url for _method, url in urls)
    assert not any(
        url.endswith(("/files", "/commits")) for _method, url in urls
    )


def test_missed_release_head_posts_the_neutral_check_once(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = release_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    items = [_release_item(47)]

    first = prs.sweep_open_heads(ctx, REPO, items=items)

    posts = _release_posts(transport)
    assert len(posts) == 1
    assert posts[0]["head_sha"] == NEW_SHA
    assert posts[0]["conclusion"] == "neutral"
    assert posts[0]["output"]["title"] == RELEASE_RUN_TITLE
    assert first["release_checked"] == 1

    # A second sweep sees the run GitHub now lists on that head and posts nothing.
    runs = {NEW_SHA: [{"id": 9001, "status": "completed"}]}
    transport2 = release_transport(runs=runs)
    ctx2 = make_ctx(tmp_path / "again", shipped_config, _runner(), transport=transport2)
    second = prs.sweep_open_heads(ctx2, REPO, items=items)

    assert second["skipped"] == 1 and second["release_checked"] == 0
    assert _release_posts(transport2) == []
    assert ctx.state.get_entity("sur9e", "pr", 47) is None
    assert replayed == []
    assert _commands(runner) == []


def test_stale_listing_does_not_roll_back_a_newer_webhook_head(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx, head=NEW_SHA)

    summary = prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=OLD_SHA)])

    assert [request.method for request in transport.requests] == ["GET"]
    assert replayed == []
    assert summary["stale"] == 0 and summary["replayed"] == 0
    assert _row(ctx)[1] == NEW_SHA
    assert _commands(runner) == []


def test_row_moved_during_live_read_is_not_rolled_back(
    tmp_path, shipped_config, clock, replayed, monkeypatch
):
    """A webhook head recorded while the live GET is in flight is never overwritten."""
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)

    def fetch_while_webhook_lands(ctx_, repo, number):
        ctx_.state.upsert_entity(
            repo, "pr", number, last_head_sha=WEBHOOK_SHA
        )
        return pr_item(number, head_sha=NEW_SHA)

    monkeypatch.setattr(prs, "_fetch_pr", fetch_while_webhook_lands)

    summary = prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == []
    assert summary["skipped"] == 1
    assert summary["stale"] == 0 and summary["replayed"] == 0
    assert _row(ctx)[1] == WEBHOOK_SHA
    assert _commands(runner) == []


def test_closed_live_pr_is_skipped_without_replay(
    tmp_path, shipped_config, clock, replayed
):
    runner = _runner()
    transport = github_transport({"head_sha": NEW_SHA, "state": "closed"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)

    summary = prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == []
    assert summary["skipped"] == 1 and summary["replayed"] == 0
    assert _row(ctx)[1] == OLD_SHA
    assert _commands(runner) == []


def test_failed_live_read_skips_the_pr_without_replay(
    tmp_path, shipped_config, clock, replayed, caplog
):
    caplog.set_level(logging.WARNING)

    def not_found(method, url, headers=None, body=None):
        return json_response(404, {"message": "Not Found"})

    runner = _runner()
    transport = FakeTransport([not_found] * 4)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_reviewed_pr(ctx)

    summary = prs.sweep_open_heads(ctx, REPO, items=[pr_item(44, head_sha=NEW_SHA)])

    assert replayed == []
    assert summary["errors"] == 1
    assert summary["stale"] == 0 and summary["replayed"] == 0
    assert summary["first_error"]
    assert _row(ctx)[1] == OLD_SHA
    assert _commands(runner) == []
    warnings = [
        r
        for r in caplog.records
        if getattr(r, "event", "") == "reconcile.prs_head_sweep_failed"
    ]
    assert len(warnings) == 1
