from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from gh_kanban_sync import pr_comment, prs, review_post
from gh_kanban_sync.transport import TransportError
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_prs import make_ctx, pr_event

SHA1 = "abc123def456" + "0" * 28
SHA2 = "def456abc123" + "0" * 28
SHA3 = "9876543210ab"
NOW = datetime(2026, 11, 6, 12, 34, tzinfo=timezone.utc)
REVIEW_URL = (
    "https://github.com/example-org/sur9e/pull/44#pullrequestreview-987"
)
KEY = "standby_comment:sur9e#44"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    pr_comment.reset_warnings()
    yield
    pr_comment.reset_warnings()


def _enabled(config):
    return replace(
        config, reviews=replace(config.reviews, standby_comment=True)
    )


def _ctx(
    tmp_path,
    shipped_config,
    transport=None,
    *,
    enabled=True,
    dry_run=False,
):
    config = _enabled(shipped_config) if enabled else shipped_config
    return make_ctx(
        tmp_path,
        config,
        RecorderRunner(),
        transport=transport,
        dry_run=dry_run,
    )


def _seed_record(ctx, **overrides):
    record = {
        "comment_id": 900,
        "url": "https://github.com/example-org/sur9e/pull/44"
        "#issuecomment-900",
        "round": 1,
        "sha": SHA1,
        "text": "old text",
        "started_at": "2026-11-06T21:00:00Z",
        "updated_at": "2026-11-06T21:00:00Z",
    }
    record.update(overrides)
    ctx.state.meta_set(KEY, json.dumps(record, sort_keys=True))
    return record


def _comment(cid=900, **overrides):
    data = {
        "id": cid,
        "html_url": "https://github.com/example-org/sur9e/pull/44"
        "#issuecomment-%s" % cid,
        "updated_at": "2026-11-06T21:04:00Z",
    }
    data.update(overrides)
    return data


def _search(items):
    return json_response(200, items)


def _mutations(transport):
    return [
        request.method
        for request in transport.requests
        if request.method in ("POST", "PATCH")
    ]


def _body_file(tmp_path, text="Looks good.\n"):
    path = tmp_path / "report.md"
    path.write_text(text, encoding="utf-8")
    return path


# -- 1 --------------------------------------------------------------------
def test_three_rounds_post_once_and_patch_three_times(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            _search([]),
            json_response(201, _comment(900)),
            _search([]),
            json_response(200, _comment(900)),
            _search([]),
            json_response(200, _comment(900)),
            _search([]),
            json_response(200, _comment(900)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    for round_no, sha in ((1, SHA1), (2, SHA2), (3, SHA3)):
        result = pr_comment.upsert_standby(
            ctx,
            "sur9e",
            44,
            pr_comment.render_pending(round_no, sha, now=NOW),
            round_no=round_no,
            sha=sha,
        )
        assert result["action"] in ("posted", "edited")

    result = pr_comment.finalize(
        ctx,
        "sur9e",
        44,
        pr_comment.render_finished(
            3, SHA3, "Ship with nits", url=REVIEW_URL, elapsed=252
        ),
        round_no=3,
        sha=SHA3,
    )

    assert result["action"] == "edited"
    mutations = _mutations(transport)
    assert mutations == ["POST", "PATCH", "PATCH", "PATCH"]
    assert (mutations.count("POST"), mutations.count("PATCH")) == (1, 3)
    patch_urls = [
        request.url
        for request in transport.requests
        if request.method == "PATCH"
    ]
    assert all(url.endswith("/issues/comments/900") for url in patch_urls)


# -- 2 --------------------------------------------------------------------
def test_finalize_edits_the_same_comment_id_and_does_not_post(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            _search([]),
            json_response(201, _comment(777)),
            _search([]),
            json_response(200, _comment(777)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    posted = pr_comment.upsert_standby(
        ctx,
        "sur9e",
        44,
        pr_comment.render_pending(1, SHA1, now=NOW),
        round_no=1,
        sha=SHA1,
    )
    final = pr_comment.finalize(
        ctx,
        "sur9e",
        44,
        pr_comment.render_finished(
            1, SHA1, "Ship", url=REVIEW_URL, elapsed=12
        ),
        round_no=1,
        sha=SHA1,
    )

    assert posted["comment_id"] == 777
    assert final["comment_id"] == 777
    assert _mutations(transport) == ["POST", "PATCH"]
    assert _mutations(transport).count("POST") == 1
    patch = next(
        request
        for request in transport.requests
        if request.method == "PATCH"
    )
    assert patch.url.endswith("/issues/comments/777")


# -- 3 --------------------------------------------------------------------
def test_deleted_comment_is_reposted_once_and_the_record_adopts_the_new_id(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            _search([]),
            json_response(404, {}),
            json_response(201, _comment(901)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    _seed_record(ctx)

    text = pr_comment.render_finished(
        1, SHA1, "Ship", url=REVIEW_URL, elapsed=30
    )
    result = pr_comment.finalize(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )

    assert result["comment_id"] == 901
    assert _mutations(transport) == ["PATCH", "POST"]
    patch = next(
        request
        for request in transport.requests
        if request.method == "PATCH"
    )
    assert patch.url.endswith("/issues/comments/900")
    post = next(
        request
        for request in transport.requests
        if request.method == "POST"
    )
    assert post.url.endswith("/issues/44/comments")
    record = json.loads(ctx.state.meta_get(KEY))
    assert record["comment_id"] == 901
    assert record["text"] == text


# -- 4 --------------------------------------------------------------------
def test_422_on_edit_logs_one_warning_and_never_posts(
    tmp_path, shipped_config, caplog
):
    transport = FakeTransport(
        [
            _search([]),
            json_response(422, {"message": "too old"}),
            _search([]),
            json_response(422, {"message": "too old"}),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    _seed_record(ctx)
    caplog.set_level(logging.DEBUG)

    text = pr_comment.render_finished(
        1, SHA1, "Ship", url=REVIEW_URL, elapsed=30
    )
    assert (
        pr_comment.finalize(ctx, "sur9e", 44, text, round_no=1, sha=SHA1)
        is None
    )
    assert (
        pr_comment.finalize(ctx, "sur9e", 44, text, round_no=1, sha=SHA1)
        is None
    )

    assert _mutations(transport) == ["PATCH", "PATCH"]
    events = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "pr_comment.edit_failed"
    ]
    assert len(events) == 1


def test_review_posts_and_cli_exits_zero_when_the_edit_is_refused(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": SHA1}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
            _search([]),
            json_response(422, {"message": "too old"}),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.kanban.runner.responses["show"] = (
        0,
        json.dumps(
            {
                "task": {"id": "t_review", "title": "Review sur9e#44"},
                "parents": [],
            }
        ),
        "",
    )
    ctx.state.meta_set("pr_round:sur9e!44", "1")
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA1)
    _seed_record(
        ctx, text=pr_comment.render_pending(1, SHA1, now=NOW)
    )

    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    monkeypatch.setattr(
        review_post, "comment_verdict_on_source", lambda *a, **k: None
    )
    report = tmp_path / "review.json"
    report.write_text(
        json.dumps(
            {
                "repo": "sur9e",
                "number": 44,
                "head_sha": SHA1,
                "verdict": "Ship",
                "summary": "Looks good.",
            }
        ),
        encoding="utf-8",
    )
    args = SimpleNamespace(
        config=str(config_path),
        state_dir=None,
        dry_run=None,
        json=False,
        repo="sur9e",
        number=44,
        report_file=str(report),
        body_file=None,
        verdict=None,
        inline_json=None,
        event="COMMENT",
        source_card=None,
        card="t_review",
        allow_pending_security=None,
    )

    rc = review_post.run(args)

    out = capsys.readouterr().out
    assert rc == 0
    assert REVIEW_URL in out
    assert any(
        request.method == "POST"
        and request.url.endswith("/repos/example-org/sur9e/pulls/44/reviews")
        for request in transport.requests
    )


# -- 5 --------------------------------------------------------------------
def test_unchanged_round_writes_nothing(tmp_path, shipped_config):
    text = pr_comment.render_pending(1, SHA1, now=NOW)
    transport = FakeTransport(
        [
            _search(
                [
                    {
                        "id": 900,
                        "body": text,
                        "html_url": _comment(900)["html_url"],
                        "updated_at": "2026-11-06T21:04:00Z",
                        "user": {
                            "type": "Bot",
                            "login": "example-app[bot]",
                        },
                    }
                ]
            )
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"

    first = pr_comment.upsert_standby(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )
    second = pr_comment.upsert_standby(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )

    assert first["action"] == "unchanged"
    assert second["action"] == "unchanged"
    assert transport.call_count == 1
    record = json.loads(ctx.state.meta_get(KEY))
    assert record["comment_id"] == 900
    assert record["text"] == text
    assert record["round"] == 1
    assert record["sha"] == SHA1


def test_standby_marker_from_a_foreign_bot_is_never_adopted(
    tmp_path, shipped_config
):
    text = pr_comment.render_pending(1, SHA1, now=NOW)
    item = {
        "id": 900,
        "html_url": _comment(900)["html_url"],
        "updated_at": "2026-11-06T21:04:00Z",
        "body": pr_comment.MARKER + "\nround 1 queued earlier",
        "user": {"type": "Bot", "login": "github-actions[bot]"},
    }
    transport = FakeTransport(
        [_search([item]), json_response(201, _comment(901))]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"

    result = pr_comment.upsert_standby(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )

    assert _mutations(transport) == ["POST"]
    assert (
        sum(
            1
            for request in transport.requests
            if request.method == "POST"
        )
        == 1
    )
    assert not any(
        request.method == "PATCH" for request in transport.requests
    )
    assert result["comment_id"] == 901


def test_standby_marker_from_our_own_bot_is_adopted(
    tmp_path, shipped_config
):
    text = pr_comment.render_pending(1, SHA1, now=NOW)
    item = {
        "id": 900,
        "html_url": _comment(900)["html_url"],
        "updated_at": "2026-11-06T21:04:00Z",
        "body": pr_comment.MARKER + "\nround 1 queued earlier",
        "user": {"type": "Bot", "login": "example-app[bot]"},
    }
    transport = FakeTransport(
        [_search([item]), json_response(200, _comment(900))]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"

    result = pr_comment.upsert_standby(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )

    assert _mutations(transport) == ["PATCH"]
    patch = next(
        request
        for request in transport.requests
        if request.method == "PATCH"
    )
    assert patch.url.endswith("/issues/comments/900")
    assert result["comment_id"] == 900


# -- 6 --------------------------------------------------------------------
def test_unicode_comment_body_round_trips(tmp_path, shipped_config):
    transport = FakeTransport(
        [_search([]), json_response(201, _comment(900))]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    text = pr_comment.render_pending(2, SHA1, now=NOW)

    pr_comment.upsert_standby(
        ctx, "sur9e", 44, text, round_no=2, sha=SHA1
    )

    post = next(
        request
        for request in transport.requests
        if request.method == "POST"
    )
    raw = post.body.decode("utf-8")
    assert json.loads(raw)["body"] == text
    assert "\ufffd" not in raw
    assert "🤖" in text
    assert " · " in text


# -- 7 --------------------------------------------------------------------
def test_dry_run_disabled_and_missing_client_make_no_requests(
    tmp_path, shipped_config, caplog
):
    text = pr_comment.render_pending(1, SHA1, now=NOW)

    dry_transport = FakeTransport([])
    dry_ctx = _ctx(
        tmp_path, shipped_config, dry_transport, dry_run=True
    )
    assert (
        pr_comment.upsert_standby(
            dry_ctx, "sur9e", 44, text, round_no=1, sha=SHA1
        )
        is None
    )
    assert dry_transport.call_count == 0

    off_transport = FakeTransport([])
    off_ctx = _ctx(
        tmp_path, shipped_config, off_transport, enabled=False
    )
    assert (
        pr_comment.upsert_standby(
            off_ctx, "sur9e", 44, text, round_no=1, sha=SHA1
        )
        is None
    )
    assert off_transport.call_count == 0

    no_client_transport = FakeTransport([])
    no_client_ctx = _ctx(
        tmp_path, shipped_config, no_client_transport
    )
    no_client_ctx.gh = None
    caplog.set_level(logging.DEBUG)
    assert (
        pr_comment.upsert_standby(
            no_client_ctx, "sur9e", 44, text, round_no=1, sha=SHA1
        )
        is None
    )
    assert no_client_transport.call_count == 0
    assert any(
        "GitHub App not configured" in record.message
        for record in caplog.records
    )


# -- 8 --------------------------------------------------------------------
def _network_down(method, url, headers=None, body=None):
    raise TransportError("network down")


def test_search_failure_with_a_record_still_patches(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [_network_down] * 3 + [json_response(200, _comment(900))]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.sleep = lambda _s: None  # transport errors retried; don't sit out backoff
    _seed_record(ctx)

    text = pr_comment.render_finished(
        1, SHA1, "Ship", url=REVIEW_URL, elapsed=30
    )
    result = pr_comment.finalize(
        ctx, "sur9e", 44, text, round_no=1, sha=SHA1
    )

    assert result["action"] == "edited"
    assert _mutations(transport) == ["PATCH"]
    patch = next(
        request
        for request in transport.requests
        if request.method == "PATCH"
    )
    assert patch.url.endswith("/issues/comments/900")


def test_search_failure_without_a_record_does_not_post(
    tmp_path, shipped_config
):
    transport = FakeTransport([_network_down] * 3)
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.sleep = lambda _s: None  # transport errors retried; don't sit out backoff

    result = pr_comment.upsert_standby(
        ctx,
        "sur9e",
        44,
        pr_comment.render_pending(1, SHA1, now=NOW),
        round_no=1,
        sha=SHA1,
    )

    assert result is None
    assert [request.method for request in transport.requests] == ["GET", "GET", "GET"]
    assert not any(
        request.method == "POST" for request in transport.requests
    )


# -- 9 --------------------------------------------------------------------
def test_stale_round_and_sha_drop_the_write(tmp_path, shipped_config):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport)
    _seed_record(ctx, round=3, sha=SHA1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA3)

    text = pr_comment.render_finished(2, SHA1, "Ship", elapsed=5)

    # A write from an older round never overwrites the comment.
    assert (
        pr_comment.finalize(ctx, "sur9e", 44, text, round_no=2, sha=SHA1)
        == {"action": "stale"}
    )
    # Current round, but the dispatch ledger already names a different head:
    # a late finalize from a superseded worker.
    assert (
        pr_comment.finalize(ctx, "sur9e", 44, text, round_no=3, sha=SHA2)
        == {"action": "stale"}
    )
    assert (
        pr_comment.upsert_standby(
            ctx, "sur9e", 44, text, round_no=2, sha=SHA1
        )
        == {"action": "stale"}
    )
    assert transport.call_count == 0


def test_same_round_new_head_edits_the_comment(tmp_path, shipped_config):
    """A3 re-dispatches round N with the new head when no verdict posted.

    A push while the card is ready (or a superseded round) reuses the round
    number, so a differing sha inside one round is a legitimate edit. Dropping
    it would leave the PR saying the old head is still queued.
    """
    transport = FakeTransport(
        [
            _search([]),
            json_response(201, _comment(900)),
            _search([_comment(900)]),
            json_response(200, _comment(900)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA1)

    first = pr_comment.upsert_standby(
        ctx, "sur9e", 44, pr_comment.render_pending(1, SHA1), round_no=1, sha=SHA1
    )
    assert first["action"] == "posted"

    # _dispatch_round writes the new head into the ledger before the upsert.
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA2)
    second = pr_comment.upsert_standby(
        ctx, "sur9e", 44, pr_comment.render_pending(1, SHA2), round_no=1, sha=SHA2
    )

    assert second["action"] == "edited"
    assert "head def456a" in second["text"]
    assert _mutations(transport) == ["POST", "PATCH"]
    assert (
        json.loads(transport.requests[-1].body.decode("utf-8"))["body"]
        == second["text"]
    )


# -- 10 -------------------------------------------------------------------
def test_ensure_card_searches_then_posts_the_standby_comment(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"check_runs": []}),
            json_response(200, {"statuses": [], "state": "success"}),
            json_response(201, {"id": 555}),
            _search([]),
            json_response(201, _comment(900)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA1))

    requests = transport.requests
    check_index = next(
        index
        for index, request in enumerate(requests)
        if request.method == "POST" and request.url.endswith("/check-runs")
    )
    search_index = next(
        index
        for index, request in enumerate(requests)
        if "/issues/44/comments" in request.url
    )
    post_index = next(
        index
        for index, request in enumerate(requests)
        if request.method == "POST"
        and request.url.endswith("/issues/44/comments")
    )
    assert check_index < search_index < post_index
    body = json.loads(requests[post_index].body.decode("utf-8"))["body"]
    assert body.startswith(pr_comment.MARKER + "\n")
    assert "round 1" in body
    assert "head abc123d" in body
    record = json.loads(ctx.state.meta_get(KEY))
    assert record["comment_id"] == 900
    assert record["round"] == 1
    assert record["sha"] == SHA1


def test_dispatch_round_patches_the_same_comment_with_the_new_round(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"check_runs": []}),
            json_response(200, {"statuses": [], "state": "success"}),
            json_response(201, {"id": 555}),
            _search([]),
            json_response(200, _comment(900)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, card_id="t_card", board="sur9e"
    )
    _seed_record(
        ctx, text=pr_comment.render_pending(1, SHA1, now=NOW)
    )
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    data = pr_event("synchronize", head_sha=SHA2)["pull_request"]

    prs._dispatch_round(ctx, entity, data, "sur9e", "ready", 2)

    patches = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/issues/comments" in request.url
    ]
    assert len(patches) == 1
    assert patches[0].url.endswith("/issues/comments/900")
    body = json.loads(patches[0].body.decode("utf-8"))["body"]
    assert "round 2" in body
    assert "head def456a" in body
    record = json.loads(ctx.state.meta_get(KEY))
    assert record["comment_id"] == 900
    assert record["round"] == 2
    assert record["sha"] == SHA2


def test_post_review_patches_the_standby_comment_to_the_verdict(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": SHA1}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
            _search([]),
            json_response(200, _comment(900)),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.kanban.runner.responses["show"] = (
        0,
        json.dumps(
            {
                "task": {"id": "t_review", "title": "Review sur9e#44"},
                "parents": [],
            }
        ),
        "",
    )
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA1)
    _seed_record(
        ctx, text=pr_comment.render_pending(1, SHA1, now=NOW)
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        {
            "repo": "sur9e",
            "number": 44,
            "head_sha": SHA1,
            "verdict": "Ship with nits",
            "summary": "Looks good.",
        },
        card="t_review",
    )

    assert result["posted"] is True
    assert result["url"] == REVIEW_URL
    patches = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/issues/comments" in request.url
    ]
    assert len(patches) == 1
    assert patches[0].url.endswith("/issues/comments/900")
    body = json.loads(patches[0].body.decode("utf-8"))["body"]
    assert "ship with nits" in body
    assert REVIEW_URL in body


# -- 11 -------------------------------------------------------------------
def test_render_pending_is_exact():
    assert pr_comment.render_pending(2, "abc1234", now=NOW) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 2 · head abc1234 — queued 12:34 UTC"
    )


def test_render_finished_is_exact():
    assert pr_comment.render_finished(
        2,
        "abc1234",
        "Ship with nits",
        url=REVIEW_URL,
        elapsed=252,
    ) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 2 · head abc1234 — "
        "finished in 4m12s · ship with nits · " + REVIEW_URL
    )


def test_render_failed_is_exact():
    assert pr_comment.render_finished(
        2, "abc1234", None, elapsed=12, status="failed", detail="boom"
    ) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 2 · head abc1234 — "
        "failed in 12s · boom"
    )


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (12, "12s"),
        (59, "59s"),
        (60, "1m00s"),
        (252, "4m12s"),
        (3599, "59m59s"),
        (3600, "1h00m"),
        (3840, "1h04m"),
    ],
)
def test_format_duration(seconds, expected):
    assert pr_comment.format_duration(seconds) == expected


def test_unknown_sha_renders_a_question_mark():
    assert "head ?" in pr_comment.render_pending(1, None, now=NOW)


# -- A5: status / already-reviewed renderers ------------------------------
def test_render_status_is_exact():
    assert pr_comment.render_status(
        3,
        "16d27da1234",
        check="completed/success",
        verdict="Ship with nits",
    ) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 3 · head 16d27da — status · "
        "check completed/success · last verdict ship with nits"
    )


def test_render_status_paused_is_exact():
    assert pr_comment.render_status(
        2, "abc1234", check="in_progress", paused=True
    ) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 2 · head abc1234 — paused · "
        "check in_progress · last verdict none"
    )


def test_render_status_renders_unknown_for_failed_reads():
    text = pr_comment.render_status(
        1, SHA1, check="unknown", verdict="unknown"
    )
    assert "check unknown" in text
    assert "last verdict unknown" in text


def test_render_already_reviewed_is_exact():
    assert pr_comment.render_already_reviewed(
        3, "16d27da1234", verdict="Ship with nits"
    ) == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 3 · head 16d27da — already reviewed · "
        "last verdict ship with nits · use full review to review it again"
    )


def test_render_already_queued_is_exact():
    assert pr_comment.render_already_queued(3, "16d27da1234") == (
        pr_comment.MARKER
        + "\n🤖 Hermes review · round 3 · head 16d27da — already queued · "
        "use full review to review it again"
    )


def test_status_text_reads_the_round_and_sha_from_state(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config)
    ctx.state.meta_set("pr_round:sur9e!44", 3)
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA1)

    text = pr_comment.status_text(
        ctx, "sur9e", 44, check="in_progress", verdict="Ship", paused=True
    )

    assert text == pr_comment.render_status(
        3, SHA1, check="in_progress", verdict="Ship", paused=True
    )
    assert text.startswith(pr_comment.MARKER + "\n")
    assert "round 3" in text
    assert "head abc123d" in text
    assert "— paused · check in_progress · last verdict ship" in text


# -- A5: command hint ------------------------------------------------------
def test_post_hint_posts_one_comment_on_the_issue(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(201, _comment(901))])
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert pr_comment.post_hint(ctx, "sur9e", 44, "Hermes: hint") is True

    posts = [
        request for request in transport.requests if request.method == "POST"
    ]
    assert len(posts) == 1
    assert posts[0].url.endswith(
        "/repos/example-org/sur9e/issues/44/comments"
    )
    assert json.loads(posts[0].body.decode("utf-8")) == {
        "body": "Hermes: hint"
    }
    # It never touches the standby comment path.
    assert not any(
        "/issues/comments/" in request.url for request in transport.requests
    )
    assert ctx.state.meta_get(KEY) is None


def test_post_hint_is_fail_open_on_an_error_response(
    tmp_path, shipped_config, caplog
):
    transport = FakeTransport([json_response(422, {"message": "no"})])
    ctx = _ctx(tmp_path, shipped_config, transport)
    caplog.set_level(logging.DEBUG)

    assert pr_comment.post_hint(ctx, "sur9e", 44, "Hermes: hint") is None

    assert [request.method for request in transport.requests] == ["POST"]
    events = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "pr_comment.hint_failed"
    ]
    assert len(events) == 1


def test_post_hint_is_a_noop_in_dry_run_and_without_a_client(
    tmp_path, shipped_config
):
    dry_transport = FakeTransport([])
    dry_ctx = _ctx(tmp_path, shipped_config, dry_transport, dry_run=True)
    assert pr_comment.post_hint(dry_ctx, "sur9e", 44, "hint") is None
    assert dry_transport.call_count == 0

    no_client_transport = FakeTransport([])
    no_client_ctx = _ctx(tmp_path, shipped_config, no_client_transport)
    no_client_ctx.gh = None
    assert pr_comment.post_hint(no_client_ctx, "sur9e", 44, "hint") is None
    assert no_client_transport.call_count == 0
