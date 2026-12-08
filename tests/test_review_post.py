from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from gh_kanban_sync import cli, context as context_module, render_review, review_post
from gh_kanban_sync.state import State
from tests.fakes import (
    FakeAuth,
    FakeTransport,
    RecorderRunner,
    StatefulKanbanRunner,
    json_response,
)
from tests.test_prs import make_ctx

REVIEW_URL = "https://github.com/example-org/sur9e/pull/44#pullrequestreview-987"
HEAD = "abc123def4567890abc123def4567890abc12345"
HEAD_A = "1" * 40
HEAD_B = "2" * 40


def _report(verdict="Ship", **overrides):
    report = {
        "repo": "sur9e",
        "number": 44,
        "head_sha": HEAD,
        "verdict": verdict,
        "summary": "Looks good.",
    }
    report.update(overrides)
    return report


def _report_file(tmp_path, report=None):
    path = tmp_path / "review.json"
    path.write_text(
        json.dumps(_report() if report is None else report),
        encoding="utf-8",
    )
    return path


def _review_show(*, title="Review sur9e#44", body="", card_id="t_review"):
    return (
        0,
        json.dumps(
            {
                "task": {"id": card_id, "title": title, "body": body},
                "parents": [],
            }
        ),
        "",
    )


def _runner_with_review_card(*, title="Review sur9e#44", body=""):
    runner = RecorderRunner()
    runner.responses["show"] = _review_show(title=title, body=body)
    return runner


def _body_file(tmp_path, text="Looks good.\n"):
    path = tmp_path / "report.md"
    path.write_text(text, encoding="utf-8")
    return path


# -- 14 -------------------------------------------------------------------
@pytest.mark.parametrize("event", ["APPROVE", "REQUEST_CHANGES"])
def test_non_comment_events_are_rejected_before_any_work(
    tmp_path, config_path, event, capsys
):
    report = _report_file(tmp_path)
    state_dir = tmp_path / "state"

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
            "post-review",
            "sur9e",
            "44",
            "--report-file",
            str(report),
            "--event",
            event,
        ]
    )

    assert rc == 2
    assert not (state_dir / "dry-run.jsonl").exists()
    assert not (state_dir / "state.db").exists()
    assert "only COMMENT reviews are allowed" in capsys.readouterr().err


# -- 15 -------------------------------------------------------------------
def test_happy_path_posts_comment_review(tmp_path, shipped_config):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    runner = _runner_with_review_card()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    report = _report()

    result = review_post.post_review(
        ctx, "sur9e", 44, report, card="t_review"
    )

    assert transport.call_count == 2
    assert transport.requests[0].method == "GET"
    request = transport.requests[1]
    assert request.method == "POST"
    assert request.url.endswith("/repos/example-org/sur9e/pulls/44/reviews")
    assert request.headers["Authorization"] == "Bearer tok-1"
    assert request.headers["Content-Type"] == "application/json"
    payload = json.loads(request.body.decode("utf-8"))
    assert payload == {
        "event": "COMMENT",
        "body": render_review.render_body(report),
        "commit_id": HEAD,
    }
    assert result == {
        "posted": True,
        "dry_run": False,
        "repo": "example-org/sur9e",
        "number": 44,
        "verdict": "Ship",
        "review_id": 987,
        "url": REVIEW_URL,
    }


def test_post_review_function_refuses_non_comment_events(tmp_path, shipped_config):
    # Belt and braces: the CLI rejects it, and so must any in-process caller
    # (the engine itself is the only other caller).
    transport = FakeTransport([json_response(200, {"id": 1})])
    ctx = make_ctx(
        tmp_path, shipped_config, RecorderRunner(), transport=transport
    )
    report = _report()

    for event in ("APPROVE", "REQUEST_CHANGES", "approve"):
        with pytest.raises(ValueError):
            review_post.post_review(
                ctx, "sur9e", 44, report, event=event
            )
    assert transport.call_count == 0
    assert not (ctx.config.state_dir / "dry-run.jsonl").exists()


# -- 16 -------------------------------------------------------------------
def test_invalid_verdict_lists_the_four_options(
    tmp_path, config_path, capsys
):
    report = _report_file(tmp_path, _report(verdict="APPROVE"))

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "post-review",
            "sur9e",
            "44",
            "--report-file",
            str(report),
        ]
    )

    assert rc == 2
    err = capsys.readouterr().err
    for verdict in review_post.VERDICTS:
        assert verdict in err


# -- 17 -------------------------------------------------------------------
def test_inline_comments_are_forwarded(tmp_path, shipped_config):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 988, "html_url": REVIEW_URL}),
        ]
    )
    runner = _runner_with_review_card()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    report = _report(
        "Ship with nits",
        findings=[
            {
                "severity": "Minor",
                "category": "maintainability",
                "effort": "quick win",
                "path": "gh_kanban_sync/prs.py",
                "line": 12,
                "title": "Tidy this",
                "detail": "Nit.",
            },
            {
                "severity": "Trivial",
                "category": "tests",
                "effort": "low value",
                "path": "a.py",
                "line": 3,
                "side": "LEFT",
                "title": "Another",
                "detail": "Left.",
            },
        ],
    )

    review_post.post_review(
        ctx, "sur9e", 44, report, card="t_review"
    )

    review_request = next(
        request for request in transport.requests if request.method == "POST"
    )
    payload = json.loads(review_request.body.decode("utf-8"))
    assert payload["comments"] == [
        {
            "path": "gh_kanban_sync/prs.py",
            "line": 12,
            "side": "RIGHT",
            "body": (
                "_📐 Maintainability_ | _🟡 Minor_ | _⚡ Quick win_\n\n"
                "**Tidy this.**\n\nNit."
            ),
        },
        {
            "path": "a.py",
            "line": 3,
            "side": "LEFT",
            "body": (
                "_🧪 Tests_ | _🔵 Trivial_ | _💤 Low value_\n\n"
                "**Another.**\n\nLeft."
            ),
        },
    ]


@pytest.mark.parametrize(
    "items",
    [
        [{"path": "a.py", "body": "missing line"}],
        [{"path": "a.py", "line": "3", "body": "string line"}],
        [{"path": "a.py", "line": 3, "body": "x", "nonsense": 1}],
        [{"line": 3, "body": "missing path"}],
        [{"path": "a.py", "line": 3, "body": "x", "side": "UP"}],
        {"not": "a list"},
    ],
)
def test_bad_inline_comments_are_rejected(items):
    with pytest.raises(ValueError):
        review_post.normalize_inline(items)


@pytest.mark.parametrize(
    "flag, value",
    [
        ("--body-file", "report.md"),
        ("--verdict", "Ship"),
        ("--inline-json", "inline.json"),
    ],
)
def test_legacy_cli_flags_are_rejected(tmp_path, config_path, capsys, flag, value):
    report = _report_file(tmp_path)
    args = [
        "--config",
        str(config_path),
        "post-review",
        "sur9e",
        "44",
        "--report-file",
        str(report),
    ]
    if flag == "--body-file":
        args += [flag, str(_body_file(tmp_path))]
    else:
        args += [flag, value]

    rc = cli.main(args)

    assert rc == 2
    assert capsys.readouterr().err.strip() == (
        "gh-sync: %s is no longer accepted: write a structured report and "
        "pass --report-file" % flag
    )


def test_report_repo_or_number_mismatch_exits_two(
    tmp_path, config_path, capsys
):
    report = _report_file(
        tmp_path, _report(repo="example-org/other", number=45)
    )

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "post-review",
            "sur9e",
            "44",
            "--report-file",
            str(report),
        ]
    )

    assert rc == 2
    err = capsys.readouterr().err
    assert "example-org/other" in err
    assert "sur9e" in err


# -- 18 -------------------------------------------------------------------
def test_dry_run_makes_no_http_request_and_records_write(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    runner = _runner_with_review_card()
    ctx = make_ctx(
        tmp_path, shipped_config, runner, transport=transport, dry_run=True
    )

    result = review_post.post_review(
        ctx, "sur9e", 44, _report(), card="t_review"
    )

    assert transport.call_count == 0
    assert result["posted"] is False
    assert result["dry_run"] is True

    path = ctx.config.state_dir / "dry-run.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["op"] for row in records] == ["github.write"]
    assert records[0]["repo"] == "sur9e"
    assert records[0]["payload"]["method"] == "POST"


# -- 19 -------------------------------------------------------------------
def test_source_card_gets_verdict_comment_after_post(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 989, "html_url": REVIEW_URL}),
        ]
    )
    runner = RecorderRunner()
    runner.responses["boards"] = (0, json.dumps([{"slug": "sur9e"}]), "")
    runner.responses["show"] = (
        0,
        json.dumps(
            {
                "task": {
                    "id": "t_3d755bf6",
                    "title": "Review sur9e#44",
                },
                "parents": [],
            }
        ),
        "",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    review_post.post_review(
        ctx, "sur9e", 44, _report(), card="t_review"
    )
    ref = review_post.comment_verdict_on_source(
        ctx,
        "sur9e",
        44,
        "Ship",
        pr={
            "body": "Implements t_3d755bf6",
            "head": {"ref": "feat/sync"},
            "html_url": REVIEW_URL,
        },
    )

    assert ref == "t_3d755bf6"
    comment = next(
        call["argv"] for call in runner.calls if call["command"] == "comment"
    )
    assert comment == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "comment",
        "t_3d755bf6",
        comment[6],
    ]
    assert "🤖 Review verdict for sur9e#44: **Ship**" in comment[6]
    assert REVIEW_URL in comment[6]


def test_card_comment_failure_does_not_change_rc(
    tmp_path, shipped_config, config_path, monkeypatch
):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 990, "html_url": REVIEW_URL}),
            json_response(200, {"body": "Implements t_3d755bf6"}),
        ]
    )
    runner = RecorderRunner()
    runner.responses["boards"] = (0, json.dumps([{"slug": "sur9e"}]), "")
    runner.responses["show"] = (
        0,
        json.dumps(
            {
                "task": {
                    "id": "t_3d755bf6",
                    "title": "Review sur9e#44",
                },
                "parents": [],
            }
        ),
        "",
    )
    runner.responses["comment"] = (1, "", "card is gone")
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)

    report = _report_file(tmp_path)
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

    assert rc == 0
    assert any(call["command"] == "comment" for call in runner.calls)


# -- 20 -------------------------------------------------------------------
def _seed_check_run(ctx, *, sha, check_id=555, completed=False):
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": check_id,
                "sha": sha,
                "round_no": 1,
                "card_id": "t_c0de0001",
                "completed": completed,
            },
            sort_keys=True,
        ),
    )


def test_post_review_cancels_when_head_moved(tmp_path, shipped_config):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())
    ctx.state.meta_set("pr_round_sha:sur9e!44", HEAD_A)
    _seed_check_run(ctx, sha=HEAD_A)
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD_B}}),
            json_response(200, {"id": 555}),
        ]
    )
    ctx.gh.transport = transport

    result = review_post.post_review(
        ctx, "sur9e", 44, _report(head_sha=HEAD_A, round=1)
    )

    assert result["posted"] is False
    assert result["cancelled"] is True
    assert result["expected_sha"] == HEAD_A
    assert result["head_sha"] == HEAD_B
    assert result["number"] == 44
    assert result["verdict"] == "Ship"
    assert not any(
        request.method == "POST" and request.url.endswith("/reviews")
        for request in transport.requests
    )
    patch = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/check-runs/" in request.url
    ]
    assert len(patch) == 1
    assert patch[0].url.endswith("/check-runs/555")
    body = json.loads(patch[0].body.decode("utf-8"))
    assert body["conclusion"] == "cancelled"
    assert body["output"]["title"] == "Review cancelled"
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


def test_post_review_posts_when_head_matches(tmp_path, shipped_config):
    ctx = make_ctx(
        tmp_path, shipped_config, _runner_with_review_card()
    )
    ctx.state.meta_set("pr_round_sha:sur9e!44", HEAD_A)
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD_A}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx.gh.transport = transport

    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        _report(head_sha=HEAD_A),
        card="t_review",
    )

    assert result["posted"] is True
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") == HEAD_A
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
    ]
    assert transport.requests[1].url.endswith(
        "/repos/example-org/sur9e/pulls/44/reviews"
    )
    payload = json.loads(
        transport.requests[1].body.decode("utf-8")
    )
    assert payload["commit_id"] == HEAD_A


def test_a_stale_round_report_is_refused_before_any_write(
    tmp_path, shipped_config
):
    head = HEAD
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_0abc1234",
        status="running",
        assignee="reviewer",
        title="Review sur9e#44",
    )
    transport = FakeTransport([])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": head,
                "round_no": 2,
                "card_id": "t_0abc1234",
                "completed": False,
            },
            sort_keys=True,
        ),
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(round=1), card="t_0abc1234"
        )

    assert "round" in str(excinfo.value)
    assert transport.call_count == 0
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_post_review_head_read_failure_refuses_before_any_write(
    tmp_path, shipped_config, caplog
):
    ctx = make_ctx(tmp_path, shipped_config, _runner_with_review_card())
    ctx.state.meta_set("pr_round_sha:sur9e!44", HEAD_A)

    def fail_head(method, url, headers=None, body=None):
        raise RuntimeError("github is down")

    transport = FakeTransport([fail_head])
    ctx.gh.transport = transport
    caplog.set_level(logging.WARNING)

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(head_sha=HEAD_A),
            card="t_review",
        )

    assert "head" in str(excinfo.value)
    assert any(
        getattr(record, "event", None) == "review_post.head_read_failed"
        for record in caplog.records
    )
    assert transport.call_count == 1
    assert transport.requests[0].method == "GET"
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    assert ctx.state.get_entity("sur9e", "pr", 44) is None


@pytest.mark.parametrize(
    "live_head",
    ["", "abc123def456", "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"],
    ids=["empty", "short", "non-hex"],
)
def test_post_review_refuses_an_unverifiable_live_head(
    tmp_path, shipped_config, live_head
):
    ctx = make_ctx(tmp_path, shipped_config, _runner_with_review_card())
    ctx.state.meta_set("pr_round_sha:sur9e!44", HEAD_A)
    transport = FakeTransport(
        [json_response(200, {"head": {"sha": live_head}})]
    )
    ctx.gh.transport = transport

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(head_sha=HEAD_A), card="t_review"
        )

    assert "head" in str(excinfo.value)
    assert transport.call_count == 1
    assert transport.requests[0].method == "GET"
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


# -- the CLI must not default a missing round to 1 -------------------------
def _cli_args(config_path, report_file, **overrides):
    values = {
        "config": str(config_path),
        "state_dir": None,
        "dry_run": None,
        "json": False,
        "repo": "sur9e",
        "number": 44,
        "report_file": str(report_file),
        "body_file": None,
        "verdict": None,
        "inline_json": None,
        "event": "COMMENT",
        "source_card": None,
        "card": "t_0abc1234",
        "allow_pending_security": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _record_ctx(tmp_path, shipped_config, *, round_no=1, sha=HEAD):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_0abc1234",
        status="running",
        assignee="reviewer",
        title="Review sur9e#44",
    )
    transport = FakeTransport([])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": sha,
                "round_no": round_no,
                "card_id": "t_0abc1234",
                "completed": False,
            },
            sort_keys=True,
        ),
    )
    ctx.state.meta_set("pr_round_sha:sur9e!44", sha)
    return ctx, transport


def test_cli_refuses_a_report_without_a_round(
    tmp_path, shipped_config, config_path, monkeypatch
):
    ctx, transport = _record_ctx(tmp_path, shipped_config)
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    monkeypatch.setattr(ctx, "close", lambda: None)
    monkeypatch.setattr(
        review_post, "comment_verdict_on_source", lambda *a, **k: None
    )
    report = _report_file(tmp_path, _report(head_sha=HEAD))

    rc = review_post.run(_cli_args(config_path, report))

    assert rc == 4
    assert transport.call_count == 0
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_cli_posts_a_report_with_the_matching_round(
    tmp_path, shipped_config, config_path, monkeypatch
):
    ctx, transport = _record_ctx(tmp_path, shipped_config)
    transport.responses = [
        json_response(200, {"head": {"sha": HEAD}}),
        json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        json_response(200, {"id": 4242}),
    ]
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    monkeypatch.setattr(ctx, "close", lambda: None)
    monkeypatch.setattr(
        review_post, "comment_verdict_on_source", lambda *a, **k: None
    )
    report = _report_file(tmp_path, _report(head_sha=HEAD, round=1))

    rc = review_post.run(_cli_args(config_path, report))

    assert rc == 0
    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/pulls/44/reviews")
    ]
    assert len(posts) == 1
    assert json.loads(posts[0].body.decode("utf-8"))["commit_id"] == HEAD


@pytest.mark.parametrize(
    "round_no", ["banana", [1], {"round": 1}], ids=["string", "list", "object"]
)
def test_cli_refuses_a_wrong_type_round_record_without_writing(
    tmp_path, shipped_config, config_path, monkeypatch, round_no
):
    ctx, transport = _record_ctx(tmp_path, shipped_config, round_no=round_no)
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    monkeypatch.setattr(ctx, "close", lambda: None)
    report = _report_file(tmp_path, _report(head_sha=HEAD, round=1))

    rc = review_post.run(_cli_args(config_path, report))

    assert rc == 4
    assert transport.call_count == 0
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


# -- a record with no canonical card needs an exact PR identity ------------
def test_a_record_without_a_card_id_refuses_an_unbound_card(
    tmp_path, shipped_config
):
    runner = _runner_with_review_card(title="Clean up the docs")
    transport = FakeTransport([])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": HEAD,
                "round_no": 1,
                "card_id": None,
                "completed": False,
            },
            sort_keys=True,
        ),
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx,
            "sur9e",
            44,
            _report(round=1, head_sha=HEAD),
            card="t_review",
        )

    assert "sur9e#44" in str(excinfo.value)
    assert transport.call_count == 0


def test_a_record_without_a_card_id_accepts_a_card_that_names_the_pr(
    tmp_path, shipped_config
):
    runner = _runner_with_review_card(title="Review sur9e#44")
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": HEAD,
                "round_no": 1,
                "card_id": None,
                "completed": False,
            },
            sort_keys=True,
        ),
    )

    result = review_post.post_review(
        ctx, "sur9e", 44, _report(round=1, head_sha=HEAD), card="t_review"
    )

    assert result["posted"] is True
    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/pulls/44/reviews")
    ]
    assert len(posts) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Review other-org/sur9e#44",
        "Review xorg/sur9e#44",
        "Review xexample-org/sur9e#44",
        "Review sur9e#445",
        "Review sur9e#44abc",
    ],
    ids=[
        "other-org",
        "prefixed-org",
        "prefixed-full",
        "partial-number",
        "partial-token",
    ],
)
def test_a_cross_org_or_partial_reference_does_not_bind(
    tmp_path, shipped_config, text
):
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        _runner_with_review_card(title=text),
        transport=FakeTransport([]),
    )

    with pytest.raises(review_post.SecurityReviewUnverified) as excinfo:
        review_post.post_review(
            ctx, "sur9e", 44, _report(round=1, head_sha=HEAD), card="t_review"
        )

    assert "does not name" in str(excinfo.value)
    assert ctx.gh.transport.call_count == 0


@pytest.mark.parametrize(
    "text",
    [
        "Review sur9e#44",
        "Implements example-org/sur9e#44",
        "Refs (sur9e#44).",
    ],
    ids=["short", "full", "punctuated-short"],
)
def test_an_exact_pr_reference_binds(tmp_path, shipped_config, text):
    transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD}}),
            json_response(200, {"id": 987, "html_url": REVIEW_URL}),
        ]
    )
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        _runner_with_review_card(title=text),
        transport=transport,
    )

    result = review_post.post_review(
        ctx, "sur9e", 44, _report(round=1, head_sha=HEAD), card="t_review"
    )

    assert result["posted"] is True


def test_cli_cancellation_prints_and_skips_source_comment(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())
    ctx.state.meta_set("pr_round_sha:sur9e!44", HEAD_A)
    _seed_check_run(ctx, sha=HEAD_A)
    ctx.gh.transport = FakeTransport(
        [
            json_response(200, {"head": {"sha": HEAD_B}}),
            json_response(200, {"id": 555}),
        ]
    )
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    commented = []
    monkeypatch.setattr(
        review_post,
        "comment_verdict_on_source",
        lambda *args, **kwargs: commented.append(True),
    )
    report = _report_file(
        tmp_path,
        _report(head_sha=HEAD_A, round=1),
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
    )

    rc = review_post.run(args)

    assert rc == 0
    out = capsys.readouterr().out
    assert (
        "gh-sync: review cancelled — PR head moved 111111111111 -> "
        "222222222222; nothing posted" in out
    )
    assert commented == []


def test_verdict_normalisation_is_case_insensitive():
    assert review_post.normalize_verdict("ship with nits") == "Ship with nits"
    assert review_post.normalize_verdict("  BLOCKED ") == "Blocked"
    with pytest.raises(ValueError):
        review_post.normalize_verdict("lgtm")


def test_load_report_accepts_yaml_and_rejects_non_mapping(tmp_path):
    yaml_path = tmp_path / "review.yaml"
    yaml_path.write_text(
        "verdict: Ship\nsummary: Fine.\n", encoding="utf-8"
    )
    assert review_post._load_report(yaml_path)["verdict"] == "Ship"

    list_path = tmp_path / "list.json"
    list_path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(render_review.ReviewReportError):
        review_post._load_report(list_path)


def test_missing_github_client_raises_review_post_error(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)
    ctx.gh = None

    with pytest.raises(review_post.ReviewPostError):
        review_post.post_review(ctx, "sur9e", 44, _report())


# -- source-card lookup on the shared kanban root (real subprocess) --------
STUB_HERMES = '''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["STUB_HERMES_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": args, "env": dict(os.environ)},
                            sort_keys=True) + "\\n")

mode = os.environ.get("STUB_HERMES_MODE", "ok")
home = os.environ.get("HERMES_HOME", "")
expected = os.environ.get("STUB_HERMES_EXPECTED_HOME")

if args[:3] == ["kanban", "boards", "list"]:
    print(json.dumps([{"slug": "sur9e"}]))
    sys.exit(0)

card = ""
for verb in ("show", "comment"):
    if verb in args:
        card = args[args.index(verb) + 1]

if expected and home != expected:
    sys.stderr.write("no such task %s\\n" % card)
    sys.exit(1)

if mode == "missing" and "show" in args:
    sys.stderr.write("no such task %s\\n" % card)
    sys.exit(1)

if "show" in args:
    print(json.dumps({"task": {"id": card}, "parents": []}))
    sys.exit(0)

sys.exit(0)
'''


def _install_stub_hermes(tmp_path, monkeypatch, *, mode="ok", expected_home=None):
    import os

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
    monkeypatch.setenv("STUB_HERMES_MODE", mode)
    if expected_home is not None:
        monkeypatch.setenv("STUB_HERMES_EXPECTED_HOME", str(expected_home))
    return log


def _shared_review_config(tmp_path, shared):
    path = tmp_path / "shared-config.yaml"
    path.write_text(
        "org: example-org\ndry_run: false\n"
        "kanban:\n  shared_home: %s\n" % shared,
        encoding="utf-8",
    )
    return path


def _review_run_args(config, state_dir, report_file, **overrides):
    values = {
        "config": str(config),
        "state_dir": str(state_dir),
        "dry_run": None,
        "json": False,
        "repo": "sur9e",
        "number": 44,
        "report_file": str(report_file),
        "body_file": None,
        "verdict": None,
        "inline_json": None,
        "event": "COMMENT",
        "source_card": None,
        "allow_missing_source_card": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _stub_post_review(monkeypatch):
    def fake_post_review(
        ctx, repo, number, report, *, event="COMMENT", **kwargs
    ):
        return {
            "posted": True,
            "dry_run": False,
            "repo": "example-org/sur9e",
            "number": number,
            "verdict": report["verdict"],
            "review_id": 1,
            "url": REVIEW_URL,
        }

    monkeypatch.setattr(review_post, "post_review", fake_post_review)


def _jsonl(path):
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _profile_and_shared(tmp_path, monkeypatch, *, mode, expect_shared=True):
    main = tmp_path / "main"
    profile = main / "profiles" / "reviewer"
    profile.mkdir(parents=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "kanban.db").write_text("", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    log = _install_stub_hermes(
        tmp_path,
        monkeypatch,
        mode=mode,
        expected_home=shared if expect_shared else None,
    )
    return profile, shared, log


def test_source_card_lookup_and_comment_use_the_shared_root(
    tmp_path, monkeypatch, capsys
):
    profile, shared, log = _profile_and_shared(
        tmp_path, monkeypatch, mode="ok"
    )
    config = _shared_review_config(tmp_path, shared)
    _stub_post_review(monkeypatch)
    state_dir = tmp_path / "state"
    report = _report_file(tmp_path)

    rc = review_post.run(
        _review_run_args(
            config,
            state_dir,
            report,
            source_card="t_3d755bf6",
        )
    )

    assert rc == 0
    calls = _jsonl(log)
    comments = [call for call in calls if "comment" in call["argv"]]
    assert len(comments) == 1
    argv = comments[0]["argv"]
    assert argv[:6] == [
        "kanban",
        "--board",
        "sur9e",
        "comment",
        "t_3d755bf6",
        argv[5],
    ]
    assert "Review verdict for sur9e#44" in argv[5]
    assert comments[0]["env"]["HERMES_HOME"] == str(shared)
    assert comments[0]["env"]["HERMES_KANBAN_HOME"] == str(shared)
    for call in calls:
        assert str(profile) not in json.dumps(call["env"])
    missing = [
        event
        for event in _jsonl(state_dir / "sync.log")
        if event.get("event") == "prs.source_card_missing"
    ]
    assert missing == []


def test_missing_source_card_warns_once_and_exits_three(
    tmp_path, monkeypatch, capsys
):
    _profile, shared, log = _profile_and_shared(
        tmp_path, monkeypatch, mode="missing"
    )
    config = _shared_review_config(tmp_path, shared)
    _stub_post_review(monkeypatch)
    report = _report_file(tmp_path)

    first_state = tmp_path / "state-first"
    rc = review_post.run(
        _review_run_args(
            config,
            first_state,
            report,
            source_card="t_3d755bf6",
        )
    )

    assert rc == 3
    assert "Traceback" not in capsys.readouterr().err
    events = [
        event
        for event in _jsonl(first_state / "sync.log")
        if event.get("event") == "prs.source_card_missing"
    ]
    assert len(events) == 1
    event = events[0]
    assert event["level"] == "WARNING"
    assert event["repo"] == "sur9e"
    assert event["number"] == 44
    assert event["card_id"] == "t_3d755bf6"
    assert event["kanban_home"] == str(shared)
    for needle in ("sur9e", "44", "t_3d755bf6", str(shared)):
        assert needle in event["msg"]
    assert not [call for call in _jsonl(log) if "comment" in call["argv"]]

    second_state = tmp_path / "state-allowed"
    rc = review_post.run(
        _review_run_args(
            config,
            second_state,
            report,
            source_card="t_3d755bf6",
            allow_missing_source_card=True,
        )
    )

    assert rc == 0
    events = [
        event
        for event in _jsonl(second_state / "sync.log")
        if event.get("event") == "prs.source_card_missing"
    ]
    assert len(events) == 1
    assert events[0]["card_id"] == "t_3d755bf6"


# -- shared state dir: a worker profile must conclude the root check ------
class _CliAppAuth(FakeAuth):
    def __init__(self, app_id, private_key_path, transport, api_url=None):
        super().__init__(installation_id=42)


def test_cli_post_review_uses_the_root_state_under_a_worker_profile(
    tmp_path, monkeypatch, make_hermes_home
):
    head = "a" * 40
    REVIEW = "https://github.com/example-org/sur9e/pull/44#pullrequestreview-987"
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("GH_SYNC_INSTALLATION_ID", "42")
    _install_stub_hermes(tmp_path, monkeypatch)

    root = tmp_path / "gh-kanban-sync"
    root.mkdir(parents=True)
    (root / "config.yaml").write_text(
        "org: example-org\n"
        "dry_run: false\n"
        "github:\n"
        "  app_id: 7\n"
        "  private_key_path: %s\n"
        "reviews:\n"
        "  standby_comment: true\n" % (tmp_path / "unused.pem"),
        encoding="utf-8",
    )

    store = State(root / "state.db")
    store.migrate()
    store.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": head,
                "round_no": 3,
                "card_id": "t_c0de0001",
                "completed": False,
            },
            sort_keys=True,
        ),
    )
    store.meta_set("pr_round_sha:sur9e!44", head)
    store.close()

    def respond(method, url, headers=None, body=None):
        clean = url.split("?", 1)[0]
        if method == "GET" and clean.endswith("/pulls/44"):
            return json_response(
                200,
                {
                    "number": 44,
                    "body": "",
                    "state": "open",
                    "draft": False,
                    "merged": False,
                    "html_url": "https://github.com/example-org/sur9e/pull/44",
                    "head": {"sha": head, "ref": "feat/sync"},
                },
            )
        if method == "GET" and clean.endswith("/pulls/44/reviews"):
            return json_response(200, [])
        if method == "GET" and clean.endswith("/issues/44/comments"):
            return json_response(200, [])
        if method == "POST" and clean.endswith("/pulls/44/reviews"):
            return json_response(200, {"id": 987, "html_url": REVIEW})
        if method == "PATCH" and "/check-runs/4242" in clean:
            return json_response(200, {"id": 4242})
        if method == "POST" and clean.endswith("/issues/44/comments"):
            return json_response(201, {"id": 321, "html_url": REVIEW})
        return json_response(200, {})

    transport = FakeTransport([respond] * 100)
    monkeypatch.setattr(context_module, "AppAuth", _CliAppAuth)
    real_build = context_module.build_context

    def build_with_transport(config):
        return real_build(config, transport=transport)

    monkeypatch.setattr(review_post, "build_context", build_with_transport)

    report = _report_file(tmp_path, _report(head_sha=head, round=3))
    monkeypatch.chdir(tmp_path)
    rc = cli.main(
        ["post-review", "sur9e", "44", "--report-file", str(report)]
    )

    assert rc == 0
    assert not (profile / "gh-kanban-sync" / "state.db").exists()
    patches = [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/check-runs/4242" in request.url
    ]
    assert len(patches) == 1
    assert json.loads(patches[0].body.decode("utf-8"))["conclusion"] == "success"

    comments = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/issues/44/comments")
    ]
    assert len(comments) == 1
    text = json.loads(comments[0].body.decode("utf-8"))["body"]
    assert "head %s" % head[:7] in text
    assert "head ?" not in text
