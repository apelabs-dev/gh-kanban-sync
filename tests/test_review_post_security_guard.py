"""``post-review`` waits for a parallel security card (one verdict per round).

The reviewer files a ``security`` diff-review card next to its own review card
and links it as a parent. Until that parent is done the round has no verdict,
so a post now would be superseded by a second one later (two contradicting
reviews on one head, and a ``Hermes review`` check frozen on the first). The
guard refuses the early post; the only override states its reason, which is
rendered into the review's Review info.

The same module covers the other half: a second post on one head is a
superseding verdict, so it re-concludes the already completed
``Hermes review`` run with the new title/conclusion instead of leaving the
first one as the last word.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from gh_kanban_sync import (
    checkruns,
    cli,
    context as context_module,
    review_post,
)
from gh_kanban_sync.state import State
from tests.fakes import FakeTransport, RecorderRunner, StatefulKanbanRunner, json_response
from tests.test_prs import make_ctx
from tests.test_review_post import (
    REVIEW_URL,
    _CliAppAuth,
    _report,
    _report_file,
)

HEAD = "abc123def4567890abc123def4567890abc12345"
SHA_A = "a1" * 20
SHA_B = "b2" * 20
REVIEW_CARD = "t_1e2f3a4b"
SECURITY_CARD = "t_5c6d7e8f"


@pytest.fixture(autouse=True)
def _no_inherited_task(monkeypatch):
    """A worker's own ``HERMES_KANBAN_TASK`` must not leak into these tests."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)


def _guarded_ctx(
    tmp_path,
    shipped_config,
    *,
    security_status,
    transport=None,
    dry_run=False,
    show_responses=None,
):
    runner = StatefulKanbanRunner(show_responses=show_responses)
    runner.seed(
        REVIEW_CARD,
        status="running",
        assignee="reviewer",
        title="Review sur9e#44",
        parents=(SECURITY_CARD,),
    )
    runner.seed(
        SECURITY_CARD,
        status=security_status,
        assignee="security",
        title="Security diff review",
    )
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=transport,
        dry_run=dry_run,
    )
    return ctx, runner


def _shows(runner):
    return [
        argv[argv.index("show") + 1]
        for argv in runner.argvs
        if "show" in argv
    ]


# -- the guard -------------------------------------------------------------
def test_post_review_refuses_while_a_security_parent_is_open(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("HERMES_KANBAN_TASK", REVIEW_CARD)
    transport = FakeTransport([])
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="running", transport=transport
    )

    with pytest.raises(review_post.SecurityReviewPending) as excinfo:
        review_post.post_review(ctx, "sur9e", 44, _report())

    message = str(excinfo.value)
    assert SECURITY_CARD in message
    assert REVIEW_CARD in message
    assert "running" in message
    assert "wait-security" in message
    assert "kanban_block" not in message
    assert "--allow-pending-security" in message
    # Nothing reached GitHub and no check-run record was written.
    assert transport.call_count == 0
    assert ctx.state.meta_get("check_run:sur9e#44") is None
    # The guard resolved the card from the environment and read its parents.
    assert _shows(runner) == [REVIEW_CARD, SECURITY_CARD]


def test_post_review_posts_when_the_security_parent_is_done(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("HERMES_KANBAN_TASK", REVIEW_CARD)
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="done", transport=transport
    )

    result = review_post.post_review(ctx, "sur9e", 44, _report())

    assert result["posted"] is True
    assert result["review_id"] == 987
    assert transport.call_count == 2
    # The done parent was still inspected: the guard never guesses.
    assert _shows(runner) == [REVIEW_CARD, SECURITY_CARD]


def test_the_card_may_be_named_explicitly_instead_of_via_the_environment(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="blocked", transport=transport
    )

    with pytest.raises(review_post.SecurityReviewPending):
        review_post.post_review(ctx, "sur9e", 44, _report(), card=REVIEW_CARD)

    assert transport.call_count == 0
    assert _shows(runner) == [REVIEW_CARD, SECURITY_CARD]


def test_the_override_posts_and_prints_its_reason_into_the_review_info(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("HERMES_KANBAN_TASK", REVIEW_CARD)
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx, _runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="running", transport=transport
    )
    reason = "hotfix must merge before the security read finishes"

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(),
        allow_pending_security=reason,
    )

    assert result["posted"] is True
    body = json.loads(transport.requests[1].body.decode("utf-8"))["body"]
    assert reason in body
    assert SECURITY_CARD in body
    assert "Review info" in body


def _seed_round_record(
    ctx, *, card_id=REVIEW_CARD, round_no=1, check_id=4242, sha=HEAD, repo=None
):
    record = {
        "check_id": check_id,
        "sha": sha,
        "round_no": round_no,
        "card_id": card_id,
        "completed": False,
    }
    if repo is not None:
        record["repo"] = repo
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(record, sort_keys=True),
    )


def _round_ctx(
    tmp_path,
    shipped_config,
    *,
    round_no=2,
    sha=SHA_B,
    head_sha=None,
    check_id=4242,
    parents=(),
    security_status="done",
    review_title="Review sur9e#44",
    security_assignee="security",
    security_title="Security diff review",
):
    runner = StatefulKanbanRunner()
    runner.seed(
        REVIEW_CARD,
        status="running",
        assignee="reviewer",
        title=review_title,
        parents=tuple(parents),
    )
    for parent in parents:
        runner.seed(
            parent,
            status=security_status,
            assignee=security_assignee,
            title=security_title,
        )
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": head_sha or sha}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
            json_response(200, {"id": check_id}),
        ]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_round_record(
        ctx, round_no=round_no, check_id=check_id, sha=sha
    )
    return ctx, runner, transport


def _writes(transport):
    return [
        request
        for request in transport.requests
        if request.method in ("POST", "PATCH")
    ]


def _check_run_state(ctx):
    return dict(ctx.state.meta_items("check_run:"))


def _assert_refused_without_writes(ctx, transport, before):
    assert transport.call_count == 0
    assert _check_run_state(ctx) == before
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


# -- the report is bound to the dispatched head and round ------------------
def test_a_report_for_a_different_head_is_refused_before_any_write(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_A),
            card=REVIEW_CARD,
        )

    message = str(excinfo.value)
    assert "report head %s" % SHA_A[:12] in message
    assert "dispatched head %s" % SHA_B[:12] in message
    assert _writes(transport) == []
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_a_report_for_the_dispatched_head_posts_and_concludes_once(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B, check_id=4242
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=2, head_sha=SHA_B),
        card=REVIEW_CARD,
    )

    assert result["posted"] is True
    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/pulls/44/reviews")
    ]
    patches = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/check-runs/" in request.url
    ]
    assert len(posts) == 1
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/4242")
    body = json.loads(patches[0].body.decode("utf-8"))
    assert body["conclusion"] == "success"
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") == SHA_B
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is True
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == SHA_B


def test_a_report_without_a_head_sha_is_refused(tmp_path, shipped_config):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    report = _report(round=2)
    report.pop("head_sha")

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, report, card=REVIEW_CARD
        )

    assert "head_sha" in str(excinfo.value)
    assert _writes(transport) == []


def test_a_report_head_that_is_a_prefix_of_the_dispatched_sha_posts(
    tmp_path, shipped_config
):
    long_sha = SHA_B + "c" * (40 - len(SHA_B))
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=long_sha
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=2, head_sha=long_sha[:12].upper()),
        card=REVIEW_CARD,
    )

    assert result["posted"] is True
    assert len(
        [
            request
            for request in transport.requests
            if request.method == "PATCH" and "/check-runs/" in request.url
        ]
    ) == 1


def test_conflicting_ledger_and_record_shas_are_unverified(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    ctx.state.meta_set("pr_round_sha:sur9e!44", SHA_A)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_A),
            card=REVIEW_CARD,
        )

    message = str(excinfo.value)
    assert "ledger names head %s" % SHA_A[:12] in message
    assert "record names head %s" % SHA_B[:12] in message
    assert _writes(transport) == []


def test_a_stale_round_report_is_refused_before_any_write(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=1, head_sha=SHA_A),
            card=REVIEW_CARD,
        )

    assert "round" in str(excinfo.value)
    assert _writes(transport) == []
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_a_report_without_a_round_is_refused_when_the_round_is_recorded(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    report = _report(head_sha=SHA_B)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, report, card=REVIEW_CARD
        )

    assert "round" in str(excinfo.value)
    assert _writes(transport) == []


# -- malformed vs absent round records; the card must name the PR ----------
def _unrecorded_ctx(
    tmp_path,
    shipped_config,
    *,
    title="Review sur9e#44",
    body="",
    record=None,
):
    runner = StatefulKanbanRunner()
    runner.seed(
        REVIEW_CARD,
        status="running",
        assignee="reviewer",
        title=title,
        body=body,
    )
    runner.seed(
        "t_unrelated",
        status="done",
        assignee="reviewer",
        title="Clean up the docs",
    )
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    if record is not None:
        ctx.state.meta_set("check_run:sur9e#44", record)
    return ctx, runner, transport


def test_a_malformed_round_record_refuses_an_unrelated_card(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _unrecorded_ctx(
        tmp_path, shipped_config, record="{not json"
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            card="t_unrelated",
        )

    assert "record" in str(excinfo.value)
    assert transport.call_count == 0


def test_a_malformed_round_record_refuses_even_the_canonical_card(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _unrecorded_ctx(
        tmp_path, shipped_config, record="{not json"
    )

    with pytest.raises(review_post.SecurityReviewUnverified):
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            card=REVIEW_CARD,
        )

    assert transport.call_count == 0


def test_a_state_read_error_on_the_round_record_is_unverified(
    tmp_path, shipped_config, monkeypatch
):
    ctx, _runner, transport = _unrecorded_ctx(tmp_path, shipped_config)

    def boom(key, default=None):
        raise RuntimeError("state is unavailable")

    monkeypatch.setattr(ctx.state, "meta_get", boom)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            card=REVIEW_CARD,
        )

    assert "record" in str(excinfo.value)
    assert transport.call_count == 0


def test_an_absent_record_refuses_a_card_that_does_not_name_the_pr(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _unrecorded_ctx(
        tmp_path,
        shipped_config,
        title="Clean up the docs",
        body="No PR reference here.",
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            card=REVIEW_CARD,
        )

    message = str(excinfo.value)
    assert "sur9e#44" in message
    assert transport.call_count == 0


@pytest.mark.parametrize(
    "field, text",
    [
        ("title", "Review sur9e#44"),
        ("body", "Implements example-org/sur9e#44"),
    ],
    ids=["title", "body"],
)
def test_an_absent_record_accepts_a_card_that_names_the_pr(
    tmp_path, shipped_config, field, text
):
    values = {"title": "", "body": ""}
    values[field] = text
    ctx, _runner, transport = _unrecorded_ctx(
        tmp_path, shipped_config, **values
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=2, head_sha=HEAD),
        card=REVIEW_CARD,
    )

    assert result["posted"] is True
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
    ]
    assert not any(
        request.method == "PATCH" for request in transport.requests
    )


# -- a security parent is more than its mutable assignee -------------------
def test_a_reassigned_running_security_parent_still_blocks_the_post(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        parents=(SECURITY_CARD,),
        security_status="running",
        security_assignee="coder",
        security_title="Security diff review of sur9e#44",
    )

    with pytest.raises(review_post.SecurityReviewPending) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    message = str(excinfo.value)
    assert SECURITY_CARD in message
    assert "running" in message
    assert _writes(transport) == []


def test_p5_a_reassigned_security_parent_with_a_blank_title_is_unverified(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        parents=(SECURITY_CARD,),
        security_status="running",
        security_assignee="coder",
        security_title="",
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    message = str(excinfo.value)
    assert SECURITY_CARD in message
    assert "no title" in message
    assert _writes(transport) == []
    assert transport.call_count == 0


def test_a_security_assignee_parent_without_a_title_is_unverified(
    tmp_path, shipped_config
):
    ctx, runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        parents=(SECURITY_CARD,),
        security_status="running",
    )
    runner.tasks[SECURITY_CARD].pop("title")

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    assert "title" in str(excinfo.value)
    assert _writes(transport) == []


def test_a_parent_missing_title_and_assignee_is_unverified(
    tmp_path, shipped_config
):
    ctx, runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        parents=(SECURITY_CARD,),
        security_status="running",
    )
    runner.tasks[SECURITY_CARD].pop("title")
    runner.tasks[SECURITY_CARD].pop("assignee")

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    assert "assignee" in str(excinfo.value) or "title" in str(excinfo.value)
    assert _writes(transport) == []


def test_a_non_security_parent_is_skipped_and_the_post_proceeds(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        parents=(SECURITY_CARD,),
        security_status="running",
        security_assignee="coder",
        security_title="Docs follow-up",
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=2, head_sha=SHA_B),
        card=REVIEW_CARD,
    )

    assert result["posted"] is True
    assert len(
        [
            request
            for request in transport.requests
            if request.method == "PATCH" and "/check-runs/" in request.url
        ]
    ) == 1


# -- fail closed: unknown Kanban state is never clearance ------------------
def test_an_unresolved_review_card_is_unverified(tmp_path, shipped_config):
    transport = FakeTransport([])
    ctx, _runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="running", transport=transport
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(ctx, "sur9e", 44, _report())

    message = str(excinfo.value)
    assert "review card" in message
    assert "--allow-pending-security" in message
    _assert_refused_without_writes(ctx, transport, before)


def test_a_card_conflicting_with_the_recorded_round_card_is_unverified(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx, _runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="done", transport=transport
    )
    _seed_round_record(ctx, card_id="t_9f8e7d6c")
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(), card=REVIEW_CARD
        )

    message = str(excinfo.value)
    assert REVIEW_CARD in message
    assert "t_9f8e7d6c" in message
    _assert_refused_without_writes(ctx, transport, before)


def test_a_missing_review_card_is_unverified(tmp_path, shipped_config):
    transport = FakeTransport([])
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="done", transport=transport
    )
    runner.tasks.pop(REVIEW_CARD)
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(), card=REVIEW_CARD
        )

    message = str(excinfo.value)
    assert REVIEW_CARD in message
    assert "could not be read" in message
    _assert_refused_without_writes(ctx, transport, before)


@pytest.mark.parametrize(
    "payload",
    [
        {"parents": []},
        {"task": {"id": REVIEW_CARD, "status": "running"}},
    ],
    ids=["no-task", "no-parents-list"],
)
def test_a_malformed_review_card_is_unverified(
    tmp_path, shipped_config, payload
):
    transport = FakeTransport([])
    ctx, _runner = _guarded_ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        transport=transport,
        show_responses={REVIEW_CARD: (0, json.dumps(payload), "")},
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(), card=REVIEW_CARD
        )

    assert REVIEW_CARD in str(excinfo.value)
    _assert_refused_without_writes(ctx, transport, before)


def test_a_failed_parent_read_is_unverified(tmp_path, shipped_config):
    transport = FakeTransport([])
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="running", transport=transport
    )
    runner.fail_once(
        lambda command, argv, _runner: command == "show"
        and argv[argv.index("show") + 1] == SECURITY_CARD
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(), card=REVIEW_CARD
        )

    message = str(excinfo.value)
    assert SECURITY_CARD in message
    assert "could not be read" in message
    _assert_refused_without_writes(ctx, transport, before)


def test_a_blocked_security_parent_names_the_override_not_another_wait(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx, _runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="blocked", transport=transport
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewPending) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(), card=REVIEW_CARD
        )

    message = str(excinfo.value)
    assert SECURITY_CARD in message
    assert "blocked" in message
    assert "will not finish" in message
    assert "stop waiting" in message
    assert "--allow-pending-security" in message
    assert "wait-security" not in message
    assert "kanban_block" not in message
    _assert_refused_without_writes(ctx, transport, before)


def test_an_archived_security_parent_releases_the_guard_with_a_note(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx, _runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="archived", transport=transport
    )

    result = review_post.post_review(
        ctx, "sur9e", 44, _report(), card=REVIEW_CARD
    )

    assert result["posted"] is True
    body = json.loads(transport.requests[1].body.decode("utf-8"))["body"]
    assert SECURITY_CARD in body
    assert "archived" in body
    assert "still open" not in body
    assert "completed" not in body


def test_the_override_posts_an_unverified_state_and_says_why(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx, runner = _guarded_ctx(
        tmp_path, shipped_config, security_status="done", transport=transport
    )
    _seed_round_record(ctx)
    runner.show_responses[REVIEW_CARD] = (
        1,
        "",
        "the board read failed",
    )
    reason = "board read failed; posting with the audit trail"

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=1),
        card=REVIEW_CARD,
        allow_pending_security=reason,
    )

    assert result["posted"] is True
    body = json.loads(transport.requests[1].body.decode("utf-8"))["body"]
    assert reason in body
    assert "could not be verified" in body
    assert "review card" in body


def test_the_override_cannot_swallow_a_conflicting_card_identity(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    _seed_round_record(ctx, card_id="t_9f8e7d6c", round_no=2, sha=SHA_B)
    before = _check_run_state(ctx)

    with pytest.raises(review_post.ReviewIdentityRefused) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
            allow_pending_security="must post now",
        )

    message = str(excinfo.value)
    assert "conflicting review cards" in message
    assert "not overridable by --allow-pending-security" in message
    _assert_refused_without_writes(ctx, transport, before)
    assert ctx.state.get_entity("sur9e", "pr", 44) is None


def test_the_override_cannot_swallow_an_unbound_explicit_card(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        review_title="Clean up the docs",
        parents=(),
    )
    _seed_round_record(ctx, card_id=None, round_no=2, sha=SHA_B)
    before = _check_run_state(ctx)

    with pytest.raises(review_post.ReviewIdentityRefused) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
            allow_pending_security="must post now",
        )

    assert "sur9e#44" in str(excinfo.value)
    assert "not overridable by --allow-pending-security" in str(excinfo.value)
    _assert_refused_without_writes(ctx, transport, before)


def test_the_override_cannot_swallow_an_unresolved_card(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _unrecorded_ctx(tmp_path, shipped_config)
    before = _check_run_state(ctx)

    with pytest.raises(review_post.ReviewIdentityRefused) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            allow_pending_security="must post now",
        )

    message = str(excinfo.value)
    assert "review card is unresolved" in message
    assert "not overridable by --allow-pending-security" in message
    _assert_refused_without_writes(ctx, transport, before)


def test_a_wrong_owner_record_refuses_the_post_in_both_directions(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    _seed_round_record(
        ctx,
        card_id=REVIEW_CARD,
        round_no=2,
        sha=SHA_B,
        repo="example-org/sur9e",
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "other-org/sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=None,
        )

    assert "record" in str(excinfo.value)
    _assert_refused_without_writes(ctx, transport, before)

    result = review_post.post_review(
        ctx,
        "example-org/sur9e",
        44,
        _report(round=2, head_sha=SHA_B),
        card=None,
    )

    assert result["posted"] is True


# -- the security override never skips the round/head binding --------------
def test_the_override_cannot_skip_the_round_binding(
    tmp_path, shipped_config
):
    ctx, runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B
    )
    runner.show_responses[REVIEW_CARD] = (
        1,
        "",
        "the board read failed",
    )
    before = _check_run_state(ctx)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=1, head_sha=SHA_B),
            card=REVIEW_CARD,
            allow_pending_security="the board read failed",
        )

    assert "round" in str(excinfo.value)
    _assert_refused_without_writes(ctx, transport, before)
    assert ctx.state.get_entity("sur9e", "pr", 44) is None


def test_the_override_cannot_override_a_malformed_record(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _unrecorded_ctx(
        tmp_path, shipped_config, record="{not json"
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=HEAD),
            card=REVIEW_CARD,
            allow_pending_security="the board read failed",
        )

    assert "record" in str(excinfo.value)
    assert transport.call_count == 0


def test_a_bound_report_still_posts_with_the_override(
    tmp_path, shipped_config
):
    ctx, runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B, check_id=4242
    )
    runner.show_responses[REVIEW_CARD] = (
        1,
        "",
        "the board read failed",
    )
    reason = "board read failed; posting with the audit trail"

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=2, head_sha=SHA_B),
        card=REVIEW_CARD,
        allow_pending_security=reason,
    )

    assert result["posted"] is True
    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/pulls/44/reviews")
    ]
    patches = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/check-runs/" in request.url
    ]
    assert len(posts) == 1
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/4242")
    body = json.loads(posts[0].body.decode("utf-8"))
    assert reason in body["body"]
    assert body["commit_id"] == SHA_B


def test_a_non_string_live_head_sha_is_refused_before_any_write(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path,
        shipped_config,
        round_no=2,
        sha=SHA_B,
        head_sha=int("1" * 40),
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    assert "head" in str(excinfo.value)
    assert _writes(transport) == []


def test_a_short_live_head_sha_is_still_refused_before_any_write(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=2, sha=SHA_B, head_sha="abc123"
    )

    with pytest.raises(review_post.SecurityReviewUnverified):
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=2, head_sha=SHA_B),
            card=REVIEW_CARD,
        )

    assert _writes(transport) == []


def test_a_round_four_verdict_does_not_touch_round_fives_standby(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _round_ctx(
        tmp_path, shipped_config, round_no=4, sha=SHA_B
    )
    ctx.config = replace(
        ctx.config,
        reviews=replace(ctx.config.reviews, standby_comment=True),
    )
    transport.responses.extend(
        [
            json_response(200, []),
            json_response(200, {"id": 900, "body": "edited"}),
        ]
    )
    ctx.state.meta_set("pr_round:sur9e!44", 5)
    ctx.state.meta_set(
        "standby_comment:sur9e#44",
        json.dumps(
            {
                "comment_id": 900,
                "url": "https://github.com/example-org/sur9e/pull/44"
                "#issuecomment-900",
                "round": 5,
                "sha": SHA_B,
                "text": "🤖 Hermes review · round 5 · head %s — queued"
                % SHA_B[:7],
                "started_at": "2026-11-06T21:00:00Z",
                "updated_at": "2026-11-06T21:00:00Z",
            },
            sort_keys=True,
        ),
    )

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(round=4, head_sha=SHA_B),
        card=REVIEW_CARD,
    )

    assert result["posted"] is True
    assert not [
        request
        for request in transport.requests
        if "/issues/comments" in request.url
    ]
    assert len(
        [
            request
            for request in transport.requests
            if request.method == "PATCH" and "/check-runs/" in request.url
        ]
    ) == 1


# -- a superseding post re-concludes the check -----------------------------
def test_a_superseding_post_reconcludes_the_completed_check(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(201, {"id": 4242}),
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
            json_response(200, {"id": 4242}),
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 988, "html_url": REVIEW_URL}),
            json_response(200, {"id": 4242}),
        ]
    )
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner(), transport=transport)
    checkruns.start(ctx, "sur9e", 44, HEAD, 1, card_id=REVIEW_CARD)

    first = review_post.post_review(
        ctx, "sur9e", 44, _report("Changes needed", round=1)
    )
    second = review_post.post_review(
        ctx, "sur9e", 44, _report("Ship", round=1)
    )

    assert first["verdict"] == "Changes needed"
    assert second["verdict"] == "Ship"
    assert second["review_id"] == 988
    patches = [request for request in transport.requests if request.method == "PATCH"]
    assert [request.url.rsplit("/", 1)[-1] for request in patches] == [
        "4242",
        "4242",
    ]
    final = json.loads(patches[-1].body.decode("utf-8"))
    assert final["status"] == "completed"
    assert final["conclusion"] == "success"
    assert final["output"]["title"] == "Finished · ship"
    assert REVIEW_CARD in final["output"]["summary"]


def test_a_first_conclusion_still_never_republishes_without_a_superseding_post(
    tmp_path, shipped_config
):
    # The plain (non-superseding) path keeps its single-owner rule.
    transport = FakeTransport(
        [
            json_response(201, {"id": 4242}),
            json_response(200, {"id": 4242}),
        ]
    )
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner(), transport=transport)
    checkruns.start(ctx, "sur9e", 44, HEAD, 1, card_id=REVIEW_CARD)

    assert checkruns.conclude_verdict(ctx, "sur9e", 44, "Ship") == 4242
    assert checkruns.conclude_verdict(ctx, "sur9e", 44, "Blocked") is None
    assert transport.call_count == 2


# -- CLI wiring ------------------------------------------------------------
STUB_HERMES = '''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["STUB_HERMES_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": args, "env": dict(os.environ)},
                            sort_keys=True) + "\\n")

WORLD = {
    "t_1e2f3a4b": {
        "task": {"id": "t_1e2f3a4b", "status": "running",
                 "assignee": "reviewer", "title": "Review sur9e#44"},
        "parents": ["t_5c6d7e8f"],
    },
    "t_5c6d7e8f": {
        "task": {"id": "t_5c6d7e8f", "status": "running",
                 "assignee": "security", "title": "Security review of PR #44"},
    },
}

if args[:3] == ["kanban", "boards", "list"]:
    print(json.dumps([{"slug": "sur9e"}]))
    sys.exit(0)

card = ""
if "show" in args:
    card = args[args.index("show") + 1]

if "show" in args:
    print(json.dumps(WORLD.get(card, {"task": {"id": card}})))
    sys.exit(0)

sys.exit(0)
'''


def _install_stub(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "hermes"
    stub.write_text(STUB_HERMES, encoding="utf-8")
    stub.chmod(0o755)
    log = tmp_path / "hermes-calls.jsonl"
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    monkeypatch.setenv("STUB_HERMES_LOG", str(log))
    return log


def _cli_setup(tmp_path, monkeypatch, make_hermes_home):
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("GH_SYNC_INSTALLATION_ID", "42")
    monkeypatch.setenv("HERMES_KANBAN_TASK", REVIEW_CARD)
    _install_stub(tmp_path, monkeypatch)

    root = tmp_path / "gh-kanban-sync"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text(
        "org: example-org\n"
        "dry_run: false\n"
        "github:\n"
        "  app_id: 7\n"
        "  private_key_path: %s\n" % (tmp_path / "unused.pem"),
        encoding="utf-8",
    )
    transport = FakeTransport([])
    real_build = context_module.build_context

    def build_with_transport(config):
        return real_build(config, transport=transport)

    monkeypatch.setattr(context_module, "AppAuth", _CliAppAuth)
    monkeypatch.setattr(review_post, "build_context", build_with_transport)
    return transport, root


def test_cli_refusal_exits_four_without_touching_github(
    tmp_path, monkeypatch, make_hermes_home, capsys
):
    transport, root = _cli_setup(tmp_path, monkeypatch, make_hermes_home)
    report = _report_file(tmp_path)

    rc = cli.main(["post-review", "sur9e", "44", "--report-file", str(report)])

    assert rc == 4
    err = capsys.readouterr().err
    assert SECURITY_CARD in err
    assert "--allow-pending-security" in err
    assert transport.call_count == 0
    store = State(root / "state.db")
    try:
        assert store.meta_get("check_run:sur9e#44") is None
        assert store.meta_get("pr_verdict_sha:sur9e!44") is None
    finally:
        store.close()


def test_cli_override_posts_the_review(
    tmp_path, monkeypatch, make_hermes_home, capsys
):
    transport, _root = _cli_setup(tmp_path, monkeypatch, make_hermes_home)
    transport.responses.extend(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    report = _report_file(tmp_path)

    rc = cli.main(
        [
            "post-review",
            "sur9e",
            "44",
            "--report-file",
            str(report),
            "--allow-pending-security",
            "release window closes in an hour",
        ]
    )

    assert rc == 0
    posted = transport.requests[1]
    body = json.loads(posted.body.decode("utf-8"))["body"]
    assert "release window closes in an hour" in body


def test_cli_rejects_an_override_without_a_reason(
    tmp_path, monkeypatch, make_hermes_home, capsys
):
    transport, _root = _cli_setup(tmp_path, monkeypatch, make_hermes_home)
    report = _report_file(tmp_path)

    rc = cli.main(
        [
            "post-review",
            "sur9e",
            "44",
            "--report-file",
            str(report),
            "--allow-pending-security",
            "  ",
        ]
    )

    assert rc == 2
    assert "reason" in capsys.readouterr().err
    assert transport.call_count == 0


def test_post_review_help_names_the_non_overridable_identity_cases(capsys):
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["post-review", "--help"])
    assert excinfo.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--allow-pending-security" in help_text
    assert "unresolved card" in help_text
    assert "conflicting" in help_text
    assert "does not name the PR" in help_text
