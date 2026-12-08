"""The small-PR author opt-out (``reviews.skip``).

A trusted author's PR whose body carries the marker and whose diff stays
within both caps gets no review round for that head; the required
``Hermes review`` check is published completed/neutral instead. Everything
else (untrusted author, over a cap, unknown size, feature off) is reviewed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import timedelta

import pytest

from gh_kanban_sync import prs
from gh_kanban_sync.config import (
    ConfigError,
    DEFAULT_SKIP_MARKER,
    SkipReviewConfig,
    _build_reviews,
)
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_prs import _check_run_posts, _commands, make_ctx, pr_event

MARKER = DEFAULT_SKIP_MARKER
SKIP_TITLE = "Review skipped — small PR, author opted out"


def _pr(box) -> dict:
    data = dict(
        pr_event(
            head_sha=box.get("head_sha", "abc123def456"),
            body=box.get("body", "Fix a typo\n\n%s" % MARKER),
        )["pull_request"]
    )
    for key in ("author_association", "additions", "deletions", "changed_files"):
        if box.get(key, "absent") != "absent":
            data[key] = box[key]
    return data


def _responder(box):
    def respond(method, url, headers=None, body=None):
        if method == "GET" and "/pulls/" in url:
            if box.get("pr_read_fails"):
                raise RuntimeError("github is down")
            return json_response(200, _pr(box))
        if method == "GET" and (url.endswith("/pulls") or "/pulls?" in url):
            return json_response(200, list(box.get("list") or []))
        if method in ("POST", "PATCH") and "check-runs" in url:
            return json_response(201, {"id": 9001})
        if "check-runs" in url:
            return json_response(200, {"check_runs": []})
        if url.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    return respond


def _box(**overrides) -> dict:
    box = {
        "author_association": "OWNER",
        "additions": 3,
        "deletions": 1,
        "changed_files": 1,
    }
    box.update(overrides)
    return box


def _event(action="opened", box=None, **kwargs):
    event = pr_event(action, **kwargs)
    pull = event["pull_request"]
    for key in ("author_association", "additions", "deletions", "changed_files"):
        value = (box or {}).get(key, "absent")
        if value != "absent":
            pull[key] = value
    return event


def _ctx(tmp_path, config, box, *, runner=None, dry_run=False, skip=None):
    if skip is not None:
        config = replace(config, reviews=replace(config.reviews, skip=skip))
    transport = FakeTransport([_responder(box)] * 80)
    ctx = make_ctx(
        tmp_path,
        config,
        runner or RecorderRunner(),
        transport=transport,
        dry_run=dry_run,
    )
    return ctx, transport


def _posted_checks(transport):
    return [json.loads(request.body) for request in _check_run_posts(transport)]


# -- opened ---------------------------------------------------------------
def test_trusted_small_pr_with_marker_gets_no_card_and_a_skipped_check(
    tmp_path, shipped_config
):
    box = _box()
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.handle_pull_request(
        ctx, _event("opened", box, body="Fix typo\n\n%s" % MARKER)
    )

    assert "create" not in _commands(runner)
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "skipped"
    assert entity.card_id is None
    assert entity.review_due_at is None
    checks = _posted_checks(transport)
    assert len(checks) == 1
    assert checks[0]["status"] == "completed"
    assert checks[0]["conclusion"] == "neutral"
    assert checks[0]["output"]["title"] == SKIP_TITLE
    assert checks[0]["head_sha"] == "abc123def456"
    assert "4 lines, 1 files" in checks[0]["output"]["summary"]


def test_marker_is_case_insensitive(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.handle_pull_request(
        ctx, _event("opened", box, body="docs only [SKIP Hermes-Review]")
    )

    assert "create" not in _commands(runner)
    assert ctx.state.get_entity("sur9e", "pr", 44).status == "skipped"


@pytest.mark.parametrize(
    "overrides, why",
    [
        ({"additions": 90, "deletions": 11}, "101 changed lines exceed"),
        ({"changed_files": 11}, "11 changed files exceed"),
        ({"author_association": "CONTRIBUTOR"}, "is not trusted"),
        ({"author_association": "NONE"}, "is not trusted"),
    ],
)
def test_marker_is_refused_over_a_cap_or_from_an_untrusted_author(
    tmp_path, shipped_config, caplog, overrides, why
):
    box = _box(**overrides)
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)

    with caplog.at_level(logging.INFO, logger="tests.prs"):
        prs.handle_pull_request(
            ctx, _event("opened", box, body="small\n%s" % MARKER)
        )

    assert _commands(runner).count("create") == 1
    assert ctx.state.get_entity("sur9e", "pr", 44).status == "review_requested"
    assert all(c["output"]["title"] != SKIP_TITLE for c in _posted_checks(transport))
    refused = [r for r in caplog.records if r.__dict__.get("event") == "prs.skip_refused"]
    assert len(refused) == 1 and why in refused[0].getMessage()


def test_unknown_size_fails_closed_after_one_fetch(tmp_path, shipped_config):
    # The webhook payload lacks the size and the PR read fails: review it.
    box = _box(pr_read_fails=True)
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)
    event = _event("opened", {"author_association": "OWNER"}, body=MARKER)

    prs.handle_pull_request(ctx, event)

    assert _commands(runner).count("create") == 1
    reads = [r for r in transport.requests if r.method == "GET" and "/pulls/44" in r.url]
    assert len(reads) == 1


def test_missing_size_is_read_from_the_pr(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.handle_pull_request(ctx, _event("opened", None, body=MARKER))

    assert "create" not in _commands(runner)
    assert ctx.state.get_entity("sur9e", "pr", 44).status == "skipped"


def test_no_marker_is_reviewed_without_any_extra_read(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.handle_pull_request(ctx, _event("opened", box, body="tiny fix"))

    assert _commands(runner).count("create") == 1
    assert not [r for r in transport.requests if "/pulls/44" in r.url]


def test_disabled_opt_out_reviews_marked_prs(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(
        tmp_path,
        shipped_config,
        box,
        runner=runner,
        skip=SkipReviewConfig(enabled=False),
    )

    prs.handle_pull_request(ctx, _event("opened", box, body=MARKER))

    assert _commands(runner).count("create") == 1


def test_custom_marker_and_caps(tmp_path, shipped_config):
    box = _box(additions=20, deletions=0, changed_files=2)
    runner = RecorderRunner()
    ctx, _ = _ctx(
        tmp_path,
        shipped_config,
        box,
        runner=runner,
        skip=SkipReviewConfig(
            marker="hermes: no review", max_changed_lines=19, max_changed_files=5
        ),
    )

    prs.handle_pull_request(ctx, _event("opened", box, body="hermes: no review"))

    # 20 lines is over the custom 19-line cap.
    assert _commands(runner).count("create") == 1


def test_dry_run_records_the_skip_but_posts_nothing(tmp_path, shipped_config):
    box = _box()
    ctx, transport = _ctx(tmp_path, shipped_config, box, dry_run=True)

    prs.handle_pull_request(ctx, _event("opened", box, body=MARKER))

    assert ctx.state.get_entity("sur9e", "pr", 44).status == "skipped"
    assert _check_run_posts(transport) == []


# -- synchronize ----------------------------------------------------------
def test_push_with_marker_arms_no_round_and_posts_one_check_per_head(
    tmp_path, shipped_config
):
    box = _box()
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.handle_pull_request(ctx, _event("opened", box, body="x", head_sha="sha1"))
    assert _commands(runner).count("create") == 1

    for _ in range(2):  # a duplicate delivery for the same head
        prs.handle_pull_request(
            ctx, _event("synchronize", box, body=MARKER, head_sha="sha2")
        )

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "skipped"
    assert entity.review_due_at is None
    assert entity.last_head_sha == "sha2"
    assert ctx.state.meta_get("pr_superseded:sur9e!44") is None
    skipped = [c for c in _posted_checks(transport) if c["output"]["title"] == SKIP_TITLE]
    assert [c["head_sha"] for c in skipped] == ["sha2"]

    prs.handle_pull_request(
        ctx, _event("synchronize", box, body=MARKER, head_sha="sha3")
    )
    skipped = [c for c in _posted_checks(transport) if c["output"]["title"] == SKIP_TITLE]
    assert [c["head_sha"] for c in skipped] == ["sha2", "sha3"]
    assert _commands(runner).count("create") == 1


def test_push_while_a_round_runs_does_not_supersede_it(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)
    prs.handle_pull_request(ctx, _event("opened", box, body="x", head_sha="sha1"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "running"}}),
        "",
    )

    prs.handle_pull_request(
        ctx, _event("synchronize", box, body=MARKER, head_sha="sha2")
    )

    assert ctx.state.meta_get("pr_superseded:sur9e!44") is None
    assert "reclaim" not in _commands(runner)
    assert ctx.state.get_entity("sur9e", "pr", 44).review_due_at is None


def test_dropping_the_marker_on_the_next_push_reviews_again(
    tmp_path, shipped_config
):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)
    prs.handle_pull_request(ctx, _event("opened", box, body=MARKER, head_sha="sha1"))
    assert "create" not in _commands(runner)

    box.update(body="now a real change", head_sha="sha2")
    prs.handle_pull_request(
        ctx, _event("synchronize", box, body="now a real change", head_sha="sha2")
    )
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "debouncing" and entity.review_due_at

    results = prs.process_due_reviews(
        ctx, now=prs.utcnow() + timedelta(hours=1)
    )

    assert [row["action"] for row in results] == ["created"]
    assert _commands(runner).count("create") == 1


def test_sweep_honours_a_marker_added_before_the_timer_fires(
    tmp_path, shipped_config
):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, last_head_sha="abc123def456",
        status="debouncing", review_due_at=prs.iso(prs.utcnow()),
    )

    results = prs.process_due_reviews(ctx, now=prs.utcnow() + timedelta(minutes=1))

    assert [row["action"] for row in results] == ["skipped_opt_out"]
    assert "create" not in _commands(runner)


def test_explicit_review_command_beats_the_opt_out(tmp_path, shipped_config):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)
    prs.handle_pull_request(ctx, _event("opened", box, body=MARKER))
    assert "create" not in _commands(runner)

    prs.arm_round_now(ctx, "sur9e", 44, head_sha="abc123def456")
    results = prs.process_due_reviews(ctx, now=prs.utcnow() + timedelta(minutes=1))

    assert [row["action"] for row in results] == ["created"]
    assert _commands(runner).count("create") == 1


# -- reconcile backfill ---------------------------------------------------
def test_backfill_skips_a_marked_small_pr_and_reviews_the_rest(
    tmp_path, shipped_config
):
    marked = dict(pr_event(number=44, body=MARKER)["pull_request"])
    plain = dict(pr_event(number=45, body="real change")["pull_request"])
    box = _box(list=[marked, plain])  # the list endpoint carries no size
    runner = RecorderRunner()
    ctx, transport = _ctx(tmp_path, shipped_config, box, runner=runner)

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert ctx.state.get_entity("sur9e", "pr", 44).status == "skipped"
    assert ctx.state.get_entity("sur9e", "pr", 45).status == "review_requested"
    assert _commands(runner).count("create") == 1
    skipped = [c for c in _posted_checks(transport) if c["output"]["title"] == SKIP_TITLE]
    assert len(skipped) == 1


# -- close ----------------------------------------------------------------
def test_closing_a_skipped_pr_does_not_warn_about_a_missing_card(
    tmp_path, shipped_config, caplog
):
    box = _box()
    runner = RecorderRunner()
    ctx, _ = _ctx(tmp_path, shipped_config, box, runner=runner)
    prs.handle_pull_request(ctx, _event("opened", box, body=MARKER))

    with caplog.at_level(logging.WARNING, logger="tests.prs"):
        prs.handle_pull_request(
            ctx, _event("closed", box, body=MARKER, merged=True, state="closed")
        )

    assert not [
        r for r in caplog.records if r.__dict__.get("event") == "prs.closed_without_card"
    ]


# -- config ---------------------------------------------------------------
def test_skip_config_defaults():
    reviews = _build_reviews(None)
    assert reviews.skip == SkipReviewConfig()
    assert reviews.skip.enabled is True
    assert reviews.skip.marker == "[skip hermes-review]"
    assert (reviews.skip.max_changed_lines, reviews.skip.max_changed_files) == (100, 10)


def test_skip_config_parses_overrides():
    reviews = _build_reviews(
        {
            "skip": {
                "enabled": False,
                "marker": "  no-review  ",
                "max_changed_lines": 40,
                "max_changed_files": 3,
            }
        }
    )
    assert reviews.skip == SkipReviewConfig(
        enabled=False, marker="no-review", max_changed_lines=40, max_changed_files=3
    )


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"skip": {"max_lines": 5}}, "unknown reviews.skip config key"),
        ({"skip": {"marker": ""}}, "reviews.skip.marker"),
        ({"skip": {"marker": 7}}, "reviews.skip.marker"),
        ({"skip": {"max_changed_lines": 0}}, "reviews.skip.max_changed_lines"),
        ({"skip": {"max_changed_files": "3"}}, "reviews.skip.max_changed_files"),
        ({"skip": {"enabled": "yes"}}, "reviews.skip.enabled"),
        ({"skip": ["on"]}, "reviews.skip must be a mapping"),
    ],
)
def test_skip_config_rejects_bad_values(raw, message):
    with pytest.raises(ConfigError) as excinfo:
        _build_reviews(raw)
    assert message in str(excinfo.value)
