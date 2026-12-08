from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gh_kanban_sync import (
    commands,
    issues,
    notify,
    plugins,
    prs,
    reconcile,
    review_post,
    router,
)
from gh_kanban_sync.config import PrsConfig
from gh_kanban_sync.context import Context
from gh_kanban_sync.gh import GitHub
from gh_kanban_sync.kanban import KanbanAdapter
from gh_kanban_sync.state import State
from gh_kanban_sync.transport import TransportError
from tests.fakes import (
    FakeAuth,
    FakeTransport,
    RecorderRunner,
    StatefulKanbanRunner,
    json_response,
    load_fixture,
)


@pytest.fixture(autouse=True)
def _hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))


def _default_github_response(method, url, headers=None, body=None):
    if method in ("POST", "PATCH") and "check-runs" in url:
        return json_response(201, {"id": 424242})
    raise AssertionError("unexpected GitHub request %s %s" % (method, url))


def make_ctx(
    tmp_path,
    config,
    runner,
    *,
    transport=None,
    dry_run=False,
    guides=True,
    notify_fn=None,
):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    store = State(state_dir / "state.db")
    store.migrate()

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    adapter = KanbanAdapter(
        home,
        runner=runner,
        dry_run=dry_run,
        state_dir=state_dir,
        tmp_dir=state_dir / "tmp",
    )

    cfg = replace(
        config,
        dry_run=dry_run,
        state_dir_override=str(state_dir),
        github=replace(config.github, app_id=1),
    )
    gh = GitHub(
        cfg,
        FakeAuth(),
        transport=transport
        or FakeTransport([_default_github_response] * 50),
        installation_id=42,
    )
    ctx = Context(
        config=cfg,
        state=store,
        kanban=adapter,
        notify_fn=notify_fn or (lambda *a, **k: None),
        gh=gh,
        dry_run=dry_run,
        logger=logging.getLogger("tests.prs"),
    )
    gh.bind_context(ctx)

    if guides:
        guide = home / "kanban" / "review-guides" / "sur9e.md"
        guide.parent.mkdir(parents=True, exist_ok=True)
        guide.write_text("GUIDE-SENTINEL\n", encoding="utf-8")
    return ctx


def pr_event(
    action="opened",
    *,
    number=44,
    repo="example-org/sur9e",
    login="octocat",
    draft=False,
    merged=False,
    state="open",
    title="Add sync engine",
    body="Does things",
    head_ref="feat/sync",
    head_sha="abc123def456",
    base_sha="def456abc123",
    updated_at="2026-11-03T11:00:00Z",
    labels=None,
):
    return {
        "action": action,
        "number": number,
        "pull_request": {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "draft": draft,
            "merged": merged,
            "labels": labels,
            "updated_at": updated_at,
            "user": {"login": login, "type": "User"},
            "head": {"sha": head_sha, "ref": head_ref},
            "base": {"sha": base_sha, "ref": "main"},
        },
        "repository": {
            "name": repo.split("/")[-1],
            "full_name": repo,
        },
    }


def _commands(runner):
    return [call["command"] for call in runner.calls]


def _argvs(runner, command):
    return [call["argv"] for call in runner.calls if call["command"] == command]


def _first_argvs(runner, command):
    return next(call["argv"] for call in runner.calls if call["command"] == command)


def _dry_records(ctx):
    path = ctx.config.state_dir / "dry-run.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def github_responder(box):
    """One callable answering every GET the PR code makes.

    ``box`` is mutable so a test can flip draft/merged/state between sweeps.
    """
    def respond(method, url, headers=None, body=None):
        if "/pulls/" in url:
            data = dict(
                pr_event(head_sha=box.get("head_sha") or "abc123def456")[
                    "pull_request"
                ]
            )
            for key in ("draft", "merged", "state", "state_reason"):
                if key in box:
                    data[key] = box[key]
            return json_response(200, data)
        if method in ("POST", "PATCH") and "check-runs" in url:
            return json_response(201, {"id": 9001})
        if "check-runs" in url:
            return json_response(200, {"check_runs": []})
        if url.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    return respond


def github_transport(box, size=60):
    return FakeTransport([github_responder(box)] * size)


def failing_transport(size=10):
    def fail(method, url, headers=None, body=None):
        raise RuntimeError("github is down")

    return FakeTransport([fail] * size)


def close_transport(*, check_runs=None, prs=None, size=100):
    """A GitHub responder for the close path: listing, PATCH, PR reads."""
    runs_by_sha = dict(check_runs or {})
    pr_payloads = dict(prs or {})

    def respond(method, url, headers=None, body=None):
        if method == "GET" and "/commits/" in url and "/check-runs" in url:
            sha = url.split("/commits/", 1)[1].split("/", 1)[0]
            return json_response(200, {"check_runs": runs_by_sha.get(sha, [])})
        if method == "PATCH" and "/check-runs/" in url:
            check_id = url.rsplit("/", 1)[-1].split("?", 1)[0]
            return json_response(200, {"id": int(check_id)})
        if method == "POST" and "/check-runs" in url:
            return json_response(201, {"id": 9001})
        if "/pulls/" in url:
            number = int(url.split("/pulls/", 1)[1].split("?", 1)[0])
            payload = pr_payloads.get(number)
            if payload is None:
                payload = pr_event(number=number)["pull_request"]
            if isinstance(payload, Exception):
                raise payload
            return json_response(200, payload)
        if "/pulls?" in url or url.endswith("/pulls"):
            return json_response(200, list(pr_payloads.get("list") or []))
        if url.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    return FakeTransport([respond] * size)


def _check_run_posts(transport):
    return [
        request
        for request in transport.requests
        if request.method == "POST" and request.url.endswith("/check-runs")
    ]


def _check_run_patches(transport):
    return [
        request
        for request in transport.requests
        if request.method == "PATCH" and "/check-runs/" in request.url
    ]


def _seed_dispatched(
    ctx, sha, *, round_no=1, verdict_sha=None, check_id=4242
):
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=sha,
        last_reviewed_sha=sha,
        status="review_requested",
    )
    ctx.state.meta_set("pr_round:sur9e!44", round_no)
    ctx.state.meta_set("pr_round_sha:sur9e!44", sha)
    if verdict_sha is not None:
        ctx.state.meta_set("pr_verdict_sha:sur9e!44", verdict_sha)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": check_id,
                "sha": sha,
                "round_no": round_no,
                "card_id": "t_created",
                "completed": False,
            },
            sort_keys=True,
        ),
    )


# -- 1 --------------------------------------------------------------------
def test_draft_opened_is_skipped_without_side_effects(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, pr_event("opened", draft=True))

    assert runner.calls == []
    assert _dry_records(ctx) == []


# -- 2 --------------------------------------------------------------------
def test_ready_for_review_creates_one_review_card(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, pr_event("opened", draft=True))

    prs.handle_pull_request(
        ctx,
        pr_event(
            "ready_for_review",
            draft=True,
            title="Add sync engine",
            body="Implements t_3d755bf6",
        ),
    )

    assert _commands(runner).count("create") == 1
    argv = _first_argvs(runner, "create")
    assert "--assignee" in argv and argv[argv.index("--assignee") + 1] == "reviewer"
    assert "--triage" not in argv
    assert argv[argv.index("--idempotency-key") + 1] == "gh:sur9e!44"

    body = runner.calls[0]["body"]
    assert "https://github.com/example-org/sur9e/pull/44" in body
    assert "Add sync engine" in body
    assert "@octocat (User)" in body
    assert "main @ def456abc123" in body
    assert "abc123def456" in body
    assert "GUIDE-SENTINEL" in body
    for verdict in prs.VERDICTS:
        assert verdict in body
    assert "git fetch origin pull/44/head" in body
    assert "git worktree add --detach ~/projects/ghks-review-sur9e-44 FETCH_HEAD" in body
    assert "git worktree remove --force ~/projects/ghks-review-sur9e-44" in body


# -- 3 --------------------------------------------------------------------
def test_bot_authors_are_skipped(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    for login in ("coderabbitai[bot]", "dependabot[bot]", "someone-else[bot]"):
        with pytest.raises(router.SkipEvent):
            prs.handle_pull_request(
                ctx, pr_event("opened", login=login)
            )
    assert runner.calls == []


# -- 3b -------------------------------------------------------------------
def test_release_pr_from_user_is_skipped_without_side_effects(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx,
            pr_event(
                "opened",
                number=127,
                login="octocat",
                title="chore(main): release 0.5.1",
                head_ref="release-please--branches--main--components--sur9e",
            ),
        )

    assert _commands(runner) == []
    assert ctx.state.get_entity("sur9e", "pr", 127) is None


def test_release_pr_title_fallback_applies_to_ordinary_branch(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx,
            pr_event(
                "opened",
                number=128,
                login="octocat",
                title="chore: release 1.2.3",
                head_ref="feat/ordinary-branch",
            ),
        )

    assert _commands(runner) == []
    assert ctx.state.get_entity("sur9e", "pr", 128) is None


def test_release_title_without_version_is_not_skipped(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(
        ctx,
        pr_event(
            "opened",
            number=129,
            login="octocat",
            title="chore: release notes typo",
            head_ref="docs/release-notes-typo",
        ),
    )

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #129 — chore: release notes typo"
    entity = ctx.state.get_entity("sur9e", "pr", 129)
    assert entity.card_id == "t_created"


def test_release_title_with_version_on_ordinary_branch_is_skipped(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx,
            pr_event(
                "opened",
                number=128,
                login="octocat",
                title="chore: release v1.2.3",
                head_ref="chore/release",
            ),
        )

    assert _commands(runner) == []
    assert ctx.state.get_entity("sur9e", "pr", 128) is None


# -- 4 --------------------------------------------------------------------
def test_unmapped_repo_is_skipped(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx, pr_event("opened", repo="example-org/nope")
        )
    assert runner.calls == []


# -- 5 --------------------------------------------------------------------
def test_missing_guide_falls_back_to_generic_review(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner, guides=False)

    prs.handle_pull_request(ctx, pr_event("opened"))

    body = runner.calls[0]["body"]
    assert "no guide yet — generic review" in body


# -- 6 --------------------------------------------------------------------
def test_debounce_collapses_push_burst_to_one_review(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha333333333"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))

    for index, sha in enumerate(
        ["sha111111111", "sha222222222", "sha333333333"], start=1
    ):
        clock[0] = start + timedelta(minutes=5 * index)
        prs.handle_pull_request(
            ctx, pr_event("synchronize", head_sha=sha, updated_at=prs.iso(clock[0]))
        )

    assert _commands(runner).count("create") == 1

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at == prs.iso(start + timedelta(minutes=25))

    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )

    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=25, seconds=1)
    )
    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("reopen-review") == 1

    again = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=25, seconds=2)
    )
    assert again == []
    assert _commands(runner).count("create") == 1


# -- 7 --------------------------------------------------------------------
def test_rereview_in_review_status_reopens_same_card(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha999999999"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )

    clock[0] = start + timedelta(minutes=5)
    new_sha = "sha999999999"
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha=new_sha)
    )
    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=16)
    )

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("reopen-review") == 1

    edit = _first_argvs(runner, "edit")
    assert "t_created" in edit
    assert new_sha in " ".join(edit)

    reopen = _first_argvs(runner, "reopen-review")
    assert reopen == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reopen-review",
        "t_created",
    ]
    assert _first_argvs(runner, "assign") == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "assign",
        "t_created",
        "reviewer",
    ]


# -- 8 --------------------------------------------------------------------
def test_rereview_after_done_keeps_same_card_and_never_mints_a_new_one(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref")
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha999999999"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    clock[0] = start + timedelta(minutes=5)
    new_sha = "sha999999999"
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=new_sha))
    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))

    assert [row["action"] for row in results] == ["reopened"]

    reopen = _first_argvs(runner, "reopen")
    assert reopen[:7] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reopen",
        "t_created",
        "--reason",
    ]
    reason = reopen[reopen.index("--reason") + 1]
    assert "sur9e" in reason
    assert "#44" in reason
    assert new_sha[:12] in reason
    assert "\n" not in reason

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    for argv in creates:
        assert argv[argv.index("--idempotency-key") + 1] == "gh:sur9e!44"
    for argv in runner.argvs:
        assert "--parent" not in argv

    assert _commands(runner).count("edit") == 1
    assert _first_argvs(runner, "assign") == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "assign",
        "t_created",
        "reviewer",
    ]

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.status == "review_requested"
    assert entity.review_due_at is None
    assert entity.last_reviewed_sha == new_sha


def test_rereview_after_done_without_reopen_capability_comments_and_parks(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "none")
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha999999999"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    clock[0] = start + timedelta(minutes=5)
    new_sha = "sha999999999"
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=new_sha))
    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))

    assert [row["action"] for row in results] == ["unsupported_reopen"]
    assert _argvs(runner, "reopen") == []
    assert _commands(runner).count("create") == 1
    for command in ("edit", "assign", "complete", "archive", "unblock"):
        assert _commands(runner).count(command) == 0

    comments = _argvs(runner, "comment")
    assert len(comments) == 1
    assert "t_created" in comments[0]
    assert new_sha[:12] in comments[0][-1]
    assert "operator" in comments[0][-1]

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.status == "re_review_needs_operator"
    assert entity.review_due_at is None


def test_rereview_after_done_dry_run_records_reopen(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen")
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": "done"}}),
                "",
            )
        }
    )
    transport = github_transport({"head_sha": "sha999999999"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport, dry_run=True)

    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha999999999",
        last_reviewed_sha="sha000000000",
        status="debouncing",
        review_due_at="2000-01-01T00:00:00Z",
    )

    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["reopened"]
    ops = [row["op"] for row in _dry_records(ctx)]
    assert "kanban.reopen" in ops
    assert not any("reopen" in argv for argv in runner.argvs)


def test_closed_unmerged_then_reopened_keeps_same_card(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "archived"}}),
        "",
    )
    prs.handle_pull_request(ctx, pr_event("reopened"))

    assert _commands(runner).count("create") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.status == "re_review_needs_operator"
    assert entity.review_due_at is None

    comments = _argvs(runner, "comment")
    assert "PR #44 closed without merge" in comments[0][-1]
    assert len(comments) == 2
    assert comments[1][comments[1].index("--board") + 1] == "sur9e"
    assert comments[1][5] == "t_created"
    assert "operator must reopen" in comments[1][-1]


# -- 9 --------------------------------------------------------------------
def test_closed_merged_completes_card(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    prs.handle_pull_request(ctx, pr_event("closed", merged=True, state="closed"))

    complete = _first_argvs(runner, "complete")
    assert complete[:6] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "complete",
        "t_created",
    ]
    assert complete[complete.index("--summary") + 1] == (
        "PR #44 merged (abc123def456)"
    )
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    assert entity.review_due_at is None


def test_closed_unmerged_comments_then_archives(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )

    commands = _commands(runner)
    assert commands.index("comment") < commands.index("archive")
    comment = _first_argvs(runner, "comment")
    body = comment[6]
    assert "PR #44 closed without merge — closing review card." in body
    assert "Closed by @octocat" in body
    # one statement of the reason, not the old duplicated pair of lines
    assert body.count("closed without merge") == 1
    assert _first_argvs(runner, "archive") == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "archive",
        "t_created",
    ]
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"


def test_closed_merged_with_already_done_card_does_not_error(
    tmp_path, shipped_config
):
    # The reviewer normally finishes before the merge; `hermes kanban complete`
    # exits 1 on a terminal task, so the merged path must skip it.
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    prs.handle_pull_request(ctx, pr_event("closed", merged=True, state="closed"))

    assert _commands(runner).count("complete") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    assert entity.review_due_at is None


# -- A12: a closed PR always closes its card and its check -----------------
def test_closed_with_live_worker_force_completes_and_never_raises(
    tmp_path, shipped_config
):
    card_state = {"status": "running"}

    def show(argv, env):
        return (
            0,
            json.dumps({"task": {"id": "t_created", "status": card_state["status"]}}),
            "",
        )

    def complete(argv, env):
        if "--force" in argv:
            card_state["status"] = "done"
            return (0, "", "")
        return (
            1,
            "",
            "cannot complete t_created: a live worker is running it. "
            "Wait for the worker, `hermes kanban reclaim t_created` to release "
            "it, or re-run with --force to close its run and complete anyway.",
        )

    def archive(argv, env):
        card_state["status"] = "archived"
        return (0, "", "")

    runner = RecorderRunner(
        {"show": show, "complete": complete, "archive": archive}
    )
    transport = close_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    prs.handle_pull_request(ctx, pr_event("opened"))
    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    patch_body = json.loads(patches[0].body.decode("utf-8"))
    assert patch_body["status"] == "completed"
    assert patch_body["conclusion"] == "cancelled"

    completes = _argvs(runner, "complete")
    assert len(completes) == 1
    assert "--force" in completes[0]
    assert card_state["status"] == "archived"
    assert _commands(runner)[-1] == "archive"

    comments = _argvs(runner, "comment")
    assert comments
    assert "PR #44 closed without merge — closing review card" in comments[0][6]
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"
    assert entity.review_due_at is None


def test_closed_without_entity_row_adopts_the_review_card(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "list": (
                0,
                json.dumps(
                    [
                        {
                            "id": "t_adopted",
                            "title": "Review PR #44 — Add sync engine",
                            "body": "https://github.com/example-org/sur9e/pull/44",
                            "status": "ready",
                        }
                    ]
                ),
                "",
            )
        }
    )
    transport = close_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    assert ctx.state.get_entity("sur9e", "pr", 44) is None

    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_adopted"
    assert entity.board == "sur9e"
    assert entity.status == "closed"

    warnings = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert "sur9e" in warnings[0].getMessage()
    assert "44" in warnings[0].getMessage()
    assert getattr(warnings[0], "event", "") == "prs.closed_adopted_card"

    comments = _argvs(runner, "comment")
    assert comments
    assert "PR #44 closed without merge — closing review card" in comments[0][6]
    assert _first_argvs(runner, "archive")[5:] == ["t_adopted"]

    posts = _check_run_posts(transport)
    assert len(posts) == 1
    post_body = json.loads(posts[0].body.decode("utf-8"))
    assert post_body["status"] == "completed"
    assert post_body["conclusion"] == "cancelled"


def test_closed_pr_patches_a_check_that_is_still_in_progress(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = close_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 111,
                "sha": "abc123def456",
                "round_no": 1,
                "card_id": "t_created",
                "completed": False,
            },
            sort_keys=True,
        ),
    )

    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/111")
    patch_body = json.loads(patches[0].body.decode("utf-8"))
    assert patch_body["status"] == "completed"
    assert patch_body["conclusion"] == "cancelled"
    assert _first_argvs(runner, "archive")[5:] == ["t_created"]


def test_merged_pr_concludes_the_check_neutral_and_completes_once(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = close_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    prs.handle_pull_request(ctx, pr_event("opened"))
    prs.handle_pull_request(ctx, pr_event("closed", merged=True, state="closed"))

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    patch_body = json.loads(patches[0].body.decode("utf-8"))
    assert patch_body["status"] == "completed"
    assert patch_body["conclusion"] == "neutral"
    assert patch_body["output"]["title"] == "Review not run — PR merged"

    completes = _argvs(runner, "complete")
    assert len(completes) == 1
    assert "--force" in completes[0]
    assert completes[0][completes[0].index("--summary") + 1] == (
        "PR #44 merged (abc123def456)"
    )
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    assert entity.review_due_at is None


def test_closed_without_any_card_still_concludes_and_upserts(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner({"list": (0, "[]", "")})
    transport = close_transport()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    prs.handle_pull_request(
        ctx, pr_event("closed", merged=False, state="closed")
    )

    assert _commands(runner).count("comment") == 0
    assert _check_run_posts(transport)
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity is not None
    assert entity.status == "closed"
    assert entity.review_due_at is None
    warnings = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "prs.closed_without_card"
    ]
    assert len(warnings) == 1
    assert "sur9e" in warnings[0].getMessage()
    assert "44" in warnings[0].getMessage()


def test_due_review_defers_when_the_card_cannot_be_read(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    clock[0] = start + timedelta(minutes=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )

    runner.responses["show"] = (1, "", "cannot open board")

    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))
    assert [row["action"] for row in results] == ["deferred"]
    # No second card and the timer stays armed for the next reconcile.
    assert _commands(runner).count("create") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at == prs.iso(start + timedelta(minutes=26))
    assert entity.last_reviewed_sha is None
    assert entity.last_head_sha == "sha111111111"


# -- 10 -------------------------------------------------------------------
def test_reopened_reopens_same_card(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )
    prs.handle_pull_request(ctx, pr_event("reopened"))

    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("reopen-review") == 1
    assert "t_created" in _first_argvs(runner, "edit")


def test_reopened_without_entity_creates_card(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("reopened"))

    assert _commands(runner).count("create") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"


# -- 11 -------------------------------------------------------------------
def test_source_card_found_on_another_board_is_linked(
    tmp_path, shipped_config
):
    from gh_kanban_sync.config import RepoConfig

    cfg = replace(
        shipped_config, repos={"sur9e": RepoConfig(board="default")}
    )
    runner = RecorderRunner()
    runner.responses["boards"] = (
        0,
        json.dumps([{"slug": "default"}, {"slug": "sur9e"}]),
        "",
    )

    def show_response(argv, env):
        board = argv[argv.index("--board") + 1]
        if board == "default":
            return (0, json.dumps({"task": {"id": "t_89ee8c41"}}), "")
        return (1, "", "not on this board")

    runner.responses["show"] = show_response
    ctx = make_ctx(tmp_path, cfg, runner)

    prs.handle_pull_request(
        ctx,
        pr_event("opened", head_ref="feat/t_89ee8c41-thing"),
    )

    link = _first_argvs(runner, "link")
    assert link == [
        "hermes",
        "kanban",
        "--board",
        "default",
        "link",
        "t_89ee8c41",
        "t_created",
    ]
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_89ee8c41"


def test_no_source_ref_skips_board_lookup(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened", body="nothing here"))

    assert "boards" not in _commands(runner)


# -- 12 -------------------------------------------------------------------
def test_dry_run_creates_no_card_but_records_action(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner, dry_run=True)

    prs.handle_pull_request(
        ctx, pr_event("ready_for_review", draft=True)
    )

    assert runner.calls == []
    records = _dry_records(ctx)
    creates = [row for row in records if row["op"] == "kanban.create"]
    assert len(creates) == 1
    assert creates[0]["repo"] == "sur9e"
    assert creates[0]["payload"]["repo"] == "sur9e"

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id is None
    assert entity.last_reviewed_sha is None
    assert (
        ctx.state.meta_get("pr_round_sha:sur9e!44") == "abc123def456"
    )


# -- 13 -------------------------------------------------------------------
def test_first_synchronize_waits_for_debounce(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )

    assert _commands(runner).count("create") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id is None
    assert entity.review_due_at == prs.iso(start + timedelta(minutes=10))

    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=10, seconds=1)
    )
    assert [row["action"] for row in results] == ["created"]
    assert _commands(runner).count("create") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.last_head_sha == "sha111111111"

    again = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=10, seconds=2)
    )
    assert again == []
    assert _commands(runner).count("create") == 1


# -- CI summary -----------------------------------------------------------
def test_ci_summary_combines_check_runs_and_status(tmp_path, shipped_config):
    transport = FakeTransport(
        [
            json_response(200, load_fixture("check_runs.json")),
            json_response(200, load_fixture("commit_status.json")),
        ]
    )
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    text = prs.ci_summary(ctx, "example-org/sur9e", "abc123def456")

    assert text == "state: success · 4 check(s): 3 success, 1 skipped, 0 failing"


# -- round 2: workspace, repo identity, cross-board, sweeps, revalidation --
def test_brief_uses_configured_checkout_and_detached_review_workspace(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))

    create = _first_argvs(runner, "create")
    checkout = str(Path("~/projects/sur9e").expanduser())
    assert create[create.index("--workspace") + 1] == "dir:" + checkout
    body = runner.calls[0]["body"]
    assert ("cd " + checkout) in body
    assert "git fetch origin pull/44/head" in body
    assert (
        "git worktree add --detach ~/projects/ghks-review-sur9e-44 FETCH_HEAD"
        in body
    )
    assert (
        "git worktree remove --force ~/projects/ghks-review-sur9e-44" in body
    )
    assert "only the worktree you created; never touch other worktrees" in body
    assert "no local checkout configured" not in body


def test_brief_without_checkout_has_no_workspace_flag(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(
        ctx, pr_event("opened", repo="example-org/sur9e-landing")
    )

    create = _first_argvs(runner, "create")
    assert "--workspace" not in create
    body = runner.calls[0]["body"]
    assert (
        "no local checkout configured for sur9e-landing -> review the GitHub "
        "diff through the API and say so" in body
    )
    assert "\ncd " not in body


def test_foreign_org_same_repo_name_is_skipped(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))
    before = ctx.state.get_entity("sur9e", "pr", 44)
    calls_before = len(runner.calls)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx, pr_event("opened", repo="other-org/sur9e", number=45)
        )

    assert len(runner.calls) == calls_before
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == before.card_id == "t_created"
    assert entity.status == before.status


def test_cross_board_source_card_link_is_reported_unsupported(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    runner.responses["boards"] = (
        0,
        json.dumps([{"slug": "default"}, {"slug": "sur9e"}]),
        "",
    )

    def show_response(argv, env):
        board = argv[argv.index("--board") + 1]
        if board == "default":
            return (0, json.dumps({"task": {"id": "t_deadbeef"}}), "")
        return (1, "", "not on this board")

    runner.responses["show"] = show_response
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _commands(runner).count("link") == 0
    comments = _argvs(runner, "comment")
    assert len(comments) == 1
    assert comments[0][comments[0].index("--board") + 1] == "default"
    assert comments[0][5] == "t_deadbeef"

    stored = json.loads(
        ctx.state.meta_get("pr_source_link_unsupported:sur9e!44")
    )
    assert stored["linked"] is False
    assert stored["source_card"] == "t_deadbeef"
    assert stored["source_board"] == "default"
    assert stored["review_board"] == "sur9e"

    assert result["linked"] is False
    assert result["reason"] == "cross_board_link_unsupported"
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_deadbeef"


def test_cross_board_link_ref_is_used_when_available(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "link-ref")
    runner = RecorderRunner()
    runner.responses["boards"] = (
        0,
        json.dumps([{"slug": "default"}, {"slug": "sur9e"}]),
        "",
    )

    def show_response(argv, env):
        board = argv[argv.index("--board") + 1]
        if board == "default":
            return (0, json.dumps({"task": {"id": "t_deadbeef"}}), "")
        return (1, "", "not on this board")

    runner.responses["show"] = show_response
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    link_ref = _first_argvs(runner, "link-ref")
    assert link_ref == [
        "hermes",
        "kanban",
        "--board",
        "default",
        "link-ref",
        "t_deadbeef",
        "sur9e:t_created",
        "--note",
        "gh-sync review card for sur9e#44",
    ]

    comments = _argvs(runner, "comment")
    assert len(comments) == 1
    text = comments[0][-1]
    assert "t_deadbeef" in text
    assert "t_created" in text
    assert "sur9e" in text
    assert "44" in text

    stored = json.loads(ctx.state.meta_get("pr_source_link:sur9e!44"))
    assert stored["linked"] is True
    assert stored["mode"] == "link_ref"
    assert stored["source_card"] == "t_deadbeef"
    assert stored["source_board"] == "default"
    assert stored["review_board"] == "sur9e"

    assert result["linked"] is True
    assert result["reason"] == "cross_board_ref_linked"
    assert ctx.state.meta_get("pr_source_link_unsupported:sur9e!44") is None
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_deadbeef"


def test_cross_board_link_ref_failure_keeps_the_unsupported_fallback(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "link-ref")
    runner = RecorderRunner()
    runner.responses["boards"] = (
        0,
        json.dumps([{"slug": "default"}, {"slug": "sur9e"}]),
        "",
    )

    def show_response(argv, env):
        board = argv[argv.index("--board") + 1]
        if board == "default":
            return (0, json.dumps({"task": {"id": "t_deadbeef"}}), "")
        return (1, "", "not on this board")

    runner.responses["show"] = show_response
    runner.responses["link-ref"] = (1, "", "no such task")
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _commands(runner).count("comment") == 1
    assert ctx.state.meta_get("pr_source_link:sur9e!44") is None
    stored = json.loads(
        ctx.state.meta_get("pr_source_link_unsupported:sur9e!44")
    )
    assert stored["linked"] is False
    assert stored["source_card"] == "t_deadbeef"
    assert result["linked"] is False
    assert result["reason"] == "cross_board_link_unsupported"
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_deadbeef"


def test_cross_board_link_ref_duplicate_is_treated_as_linked(
    tmp_path, shipped_config, monkeypatch
):
    """H3 rejects a duplicate ref with rc 2; that is already the end state."""
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "link-ref")
    runner = RecorderRunner()
    runner.responses["boards"] = (
        0,
        json.dumps([{"slug": "default"}, {"slug": "sur9e"}]),
        "",
    )

    def show_response(argv, env):
        board = argv[argv.index("--board") + 1]
        if board == "default":
            return (0, json.dumps({"task": {"id": "t_deadbeef"}}), "")
        return (1, "", "not on this board")

    runner.responses["show"] = show_response
    runner.responses["link-ref"] = (
        2,
        "",
        "t_deadbeef already references sur9e:t_created",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _first_argvs(runner, "link-ref") == [
        "hermes",
        "kanban",
        "--board",
        "default",
        "link-ref",
        "t_deadbeef",
        "sur9e:t_created",
        "--note",
        "gh-sync review card for sur9e#44",
    ]

    stored = json.loads(ctx.state.meta_get("pr_source_link:sur9e!44"))
    assert stored["linked"] is True
    assert stored["mode"] == "link_ref"
    assert stored["source_card"] == "t_deadbeef"
    assert result["linked"] is True
    assert result["reason"] == "cross_board_ref_linked"
    assert ctx.state.meta_get("pr_source_link_unsupported:sur9e!44") is None
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_deadbeef"


@pytest.mark.parametrize("status", ["triage", "todo", "blocked", "scheduled"])
def test_same_board_parked_source_card_does_not_gate_the_review(
    tmp_path, shipped_config, status
):
    """A source card that is not running can never finish on its own, so a hard
    parent link would leave the review card in todo forever (PR #36 on
    hermes-finance sat 2.5 h). Name it on the source card, do not link it."""
    runner = RecorderRunner()
    runner.responses["boards"] = (0, json.dumps([{"slug": "sur9e"}]), "")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_deadbeef", "status": status}}),
        "",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _commands(runner).count("link") == 0
    assert _commands(runner).count("comment") == 1
    assert result["linked"] is False
    assert result["reason"] == "source_not_running"
    assert ctx.state.meta_get("pr_source_card:sur9e!44") == "t_deadbeef"


@pytest.mark.parametrize("status", ["ready", "running", "review", "done"])
def test_same_board_live_source_card_is_still_linked(
    tmp_path, shipped_config, status
):
    runner = RecorderRunner()
    runner.responses["boards"] = (0, json.dumps([{"slug": "sur9e"}]), "")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_deadbeef", "status": status}}),
        "",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _commands(runner).count("link") == 1
    assert result["linked"] is True


def test_same_board_source_card_is_linked(tmp_path, shipped_config):
    runner = RecorderRunner()
    runner.responses["boards"] = (0, json.dumps([{"slug": "sur9e"}]), "")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_deadbeef"}}),
        "",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)

    result = prs.link_review_to_source(
        ctx, "sur9e", "t_created", "sur9e", "t_deadbeef", number=44
    )

    assert _commands(runner).count("link") == 1
    assert _commands(runner).count("comment") == 0
    assert result["linked"] is True
    assert result["reason"] == "linked"


def test_due_reviews_swept_by_any_event(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha999999999"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )

    def seed_due():
        ctx.state.upsert_entity(
            "sur9e",
            "pr",
            44,
            card_id="t_created",
            board="sur9e",
            last_head_sha="sha999999999",
            last_reviewed_sha="sha000000000",
            status="debouncing",
            review_due_at=prs.iso(start - timedelta(minutes=1)),
        )

    def sur9e_edits():
        return [
            call
            for call in runner.calls
            if call["command"] == "edit" and "sur9e" in call["argv"]
        ]

    prs.register_handlers()
    seed_due()
    router.handle_event(
        ctx,
        "pull_request",
        pr_event(
            "opened",
            repo="example-org/hermes-finance",
            number=7,
            title="Finance PR",
            body="no source ref",
        ),
        "sweep-pr",
    )
    assert len(sur9e_edits()) == 1

    # The pull_request tail cleared the timer: the next event is a no-op.
    router.handle_event(ctx, "check_run", {"action": "completed"}, "sweep-cr-1")
    assert len(sur9e_edits()) == 1

    seed_due()
    router.handle_event(ctx, "check_run", {"action": "completed"}, "sweep-cr-2")
    assert len(sur9e_edits()) == 2
    router.handle_event(ctx, "check_run", {"action": "completed"}, "sweep-cr-3")
    assert len(sur9e_edits()) == 2


def test_due_review_rechecks_draft_and_closed_pr(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    box = {
        "head_sha": "sha111111111",
        "draft": False,
        "merged": False,
        "state": "open",
    }
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    clock[0] = start + timedelta(minutes=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )

    # Draft: never reopen, just clear the timer.
    box["draft"] = True
    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))
    assert [row["action"] for row in results] == ["skipped_draft"]
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.status == "draft_pending"

    # Merged: complete the open card, never edit/reopen it.
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        last_head_sha="sha222222222",
        last_reviewed_sha="sha000000000",
        status="debouncing",
        review_due_at=prs.iso(start + timedelta(minutes=20)),
    )
    box.update(
        head_sha="sha222222222", draft=False, merged=True, state="closed"
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )
    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=21))
    assert [row["action"] for row in results] == ["merged"]
    assert _commands(runner).count("complete") == 1
    assert _commands(runner).count("edit") == 0
    assert _commands(runner).count("reopen-review") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    assert entity.review_due_at is None


def test_due_review_archives_closed_unmerged_pr(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    box = {"head_sha": "sha111111111", "merged": False, "state": "closed"}
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    clock[0] = start + timedelta(minutes=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )

    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))
    assert [row["action"] for row in results] == ["closed"]
    assert _commands(runner).count("comment") == 1
    assert _commands(runner).count("archive") == 1
    assert _commands(runner).count("edit") == 0
    assert _commands(runner).count("reopen-review") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"
    assert entity.review_due_at is None


def test_due_review_defers_on_pr_read_error(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=failing_transport(),
    )

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    clock[0] = start + timedelta(minutes=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )

    results = prs.process_due_reviews(ctx, now=start + timedelta(minutes=16))
    assert [row["action"] for row in results] == ["deferred"]
    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("edit") == 0
    assert _commands(runner).count("reopen-review") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at == prs.iso(start + timedelta(minutes=26))


def _seed_due_terminal(tmp_path, shipped_config, runner, *, closed_pr, card_id="t_created"):
    box = dict(closed_pr)
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=github_transport(box),
    )
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id=card_id,
        board="sur9e",
        last_head_sha=box["head_sha"],
        last_reviewed_sha="sha000000000",
        status="debouncing",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )
    return ctx, start


def test_due_review_already_archived_card_is_a_noop(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": "archived"}}),
                "",
            )
        }
    )
    ctx, start = _seed_due_terminal(
        tmp_path,
        shipped_config,
        runner,
        closed_pr={"head_sha": "sha111111111", "merged": False, "state": "closed"},
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["closed"]
    assert _commands(runner).count("comment") == 0
    assert _commands(runner).count("complete") == 0
    assert _commands(runner).count("archive") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"
    assert entity.review_due_at is None
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize("card_status", ["archived", "done"])
def test_due_review_merged_terminal_card_is_a_noop(
    tmp_path, shipped_config, card_status
):
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": card_status}}),
                "",
            )
        }
    )
    transport = github_transport(
        {"head_sha": "sha111111111", "merged": True, "state": "closed"}
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha000000000",
        status="debouncing",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["merged"]
    assert _commands(runner).count("complete") == 0
    assert _commands(runner).count("reclaim") == 0
    assert _commands(runner).count("archive") == 0
    # The shared close path still concludes the check for the terminal card.
    assert len(_check_run_posts(transport)) == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    assert entity.review_due_at is None


def test_due_review_archive_refusal_still_records_the_row(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": "review"}}),
                "",
            ),
            "archive": (1, "", "cannot archive t_created"),
        }
    )
    ctx, start = _seed_due_terminal(
        tmp_path,
        shipped_config,
        runner,
        closed_pr={"head_sha": "sha111111111", "merged": False, "state": "closed"},
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["closed"]
    assert _commands(runner).count("archive") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"
    assert entity.review_due_at is None
    refused = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "prs.close_card_already_terminal"
    ]
    assert len(refused) == 1
    message = refused[0].getMessage()
    assert "t_created" in message
    assert "sur9e" in message
    assert "44" in message


def test_due_review_complete_refusal_does_not_run_the_fallback_chain(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)

    def complete(argv, env):
        return (1, "", "cannot complete t_created: already terminal")

    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": "review"}}),
                "",
            ),
            "complete": complete,
        }
    )
    ctx, start = _seed_due_terminal(
        tmp_path,
        shipped_config,
        runner,
        closed_pr={"head_sha": "sha111111111", "merged": True, "state": "closed"},
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["merged"]
    completes = _argvs(runner, "complete")
    assert len(completes) == 1
    assert "--force" in completes[0]
    assert _commands(runner).count("reclaim") == 0
    assert _commands(runner).count("archive") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "merged"
    refused = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "prs.close_card_already_terminal"
    ]
    assert len(refused) == 1


def test_one_failing_due_row_does_not_stop_the_next(
    tmp_path, shipped_config, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_created", "status": "running"}}),
                "",
            )
        }
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    for repo, number, card_id in (
        ("sur9e", 44, "t_first"),
        ("hermes-finance", 7, "t_second"),
    ):
        ctx.state.upsert_entity(
            repo,
            "pr",
            number,
            card_id=card_id,
            board=repo,
            status="debouncing",
            review_due_at=prs.iso(start - timedelta(minutes=1)),
        )

    original = prs._sweep_one
    seen = []

    def flaky(ctx_, entity, board, now):
        seen.append((entity.repo, entity.number))
        if (entity.repo, entity.number) == ("sur9e", 44):
            raise RuntimeError("boom row")
        return original(ctx_, entity, board, now)

    monkeypatch.setattr(prs, "_sweep_one", flaky)

    results = prs.process_due_reviews(ctx, now=start)

    assert set(seen) == {("sur9e", 44), ("hermes-finance", 7)}
    errors = [row for row in results if row["action"] == "error"]
    assert len(errors) == 1
    assert errors[0]["repo"] == "sur9e"
    assert errors[0]["number"] == 44
    assert "RuntimeError: boom row" == errors[0]["error"]
    assert [row for row in results if row["action"] != "error"]
    failed = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "prs.sweep_row_failed"
    ]
    assert len(failed) == 1


def test_due_sweep_replay_of_the_20261106_live_state_converges_in_one_pass(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps({"task": {"id": "t_stale", "status": "archived"}}),
                "",
            )
        }
    )
    ctx, start = _seed_due_terminal(
        tmp_path,
        shipped_config,
        runner,
        closed_pr={"head_sha": "sha111111111", "merged": False, "state": "closed"},
        card_id="t_stale",
    )
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        review_due_at=prs.iso(start - timedelta(hours=2)),
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["closed"]
    assert _commands(runner).count("comment") == 0
    assert _commands(runner).count("complete") == 0
    assert _commands(runner).count("archive") == 0
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "closed"
    assert entity.review_due_at is None
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    assert prs.process_due_reviews(ctx, now=start + timedelta(minutes=1)) == []


# -- repush: re-trigger, coalesce, supersede ------------------------------
def _window(ctx, now):
    return now + timedelta(seconds=ctx.config.reviews.coalesce_seconds + 1)


def test_push_before_start_reviews_the_second_sha_once(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    box = {"head_sha": "sha111111111"}
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    assert _commands(runner).count("create") == 1
    posts_after_open = len(_check_run_posts(transport))

    clock[0] = start + timedelta(seconds=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )
    assert prs.process_due_reviews(ctx, now=clock[0]) == []
    assert _commands(runner).count("edit") == 0

    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    results = prs.process_due_reviews(ctx, now=_window(ctx, clock[0]))

    assert [row["action"] for row in results] == ["reopened"]
    assert "noop" not in [row["action"] for row in results]
    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("assign") == 1
    assert len(_check_run_posts(transport)) == posts_after_open + 1

    edit_text = " ".join(_first_argvs(runner, "edit"))
    assert "sha111111111" in edit_text
    assert "Round 1" in edit_text
    assert "Round 2" not in edit_text

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha111111111"


def test_push_while_running_supersedes_then_kills_once(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner()
    box = {"head_sha": "sha222222222"}
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(ctx, "sha111111111")
    posts_after_open = len(_check_run_posts(transport))

    reads = {"n": 0}

    def show_response(argv, env):
        reads["n"] += 1
        status = "running" if reads["n"] <= 2 else "ready"
        return (
            0,
            json.dumps({"task": {"id": "t_created", "status": status}}),
            "",
        )

    runner.responses["show"] = show_response

    clock[0] = start + timedelta(seconds=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha222222222")
    )

    assert _commands(runner).count("reclaim") == 0
    assert _check_run_patches(transport) == []
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "superseded"
    marker = json.loads(ctx.state.meta_get("pr_superseded:sur9e!44"))
    assert marker["sha"] == "sha222222222"
    assert marker["round"] == 1
    assert marker["round_sha"] == "sha111111111"

    results = prs.process_due_reviews(ctx, now=_window(ctx, clock[0]))
    assert [row["action"] for row in results] == ["reopened"]

    assert _commands(runner).count("reclaim") == 1
    reclaim = _first_argvs(runner, "reclaim")
    assert reclaim[:6] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reclaim",
        "t_created",
    ]
    assert "--reason" in reclaim

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/4242")
    body = json.loads(patches[0].body.decode("utf-8"))
    assert body["conclusion"] == "cancelled"
    assert body["output"]["title"] == "Review cancelled"

    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("assign") == 1
    assert _commands(runner).count("create") == 1
    assert len(_check_run_posts(transport)) == posts_after_open + 1
    create = _argvs(runner, "create")[0]
    assert create[create.index("--idempotency-key") + 1] == "gh:sur9e!44"

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha222222222"
    assert ctx.state.meta_get("pr_superseded:sur9e!44") in (None, "")


def test_burst_of_pushes_is_one_round_one_card_one_check_start(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner()
    box = {"head_sha": "sha000000000"}
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha000000000"))
    _seed_dispatched(ctx, "sha000000000")
    posts_after_open = len(_check_run_posts(transport))

    reads = {"n": 0}

    def show_response(argv, env):
        reads["n"] += 1
        status = "running" if reads["n"] <= 6 else "ready"
        return (
            0,
            json.dumps({"task": {"id": "t_created", "status": status}}),
            "",
        )

    runner.responses["show"] = show_response

    shas = ["sha111111111", "sha222222222", "sha333333333", "sha444444444",
            "sha555555555"]
    for index, sha in enumerate(shas, start=1):
        clock[0] = start + timedelta(seconds=5 * index)
        box["head_sha"] = sha
        prs.handle_pull_request(
            ctx, pr_event("synchronize", head_sha=sha)
        )
        assert prs.process_due_reviews(ctx, now=clock[0]) == []

    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("reclaim") == 0
    # Every push shows its queued check at once; each one is concluded when the
    # next push supersedes it, so only the newest stays queued.
    assert len(_check_run_posts(transport)) == posts_after_open + len(shas)
    assert len(_check_run_patches(transport)) == len(shas) - 1

    results = prs.process_due_reviews(ctx, now=_window(ctx, clock[0]))
    assert len(results) == 1

    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("reclaim") <= 1
    # The round fire adopts the newest push-time check: no extra POST.
    assert len(_check_run_posts(transport)) == posts_after_open + len(shas)
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha555555555"


def test_push_after_done_reopens_round_2(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner()
    box = {"head_sha": "sha222222222"}
    transport = github_transport(box)
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(
        ctx, "sha111111111", round_no=1, verdict_sha="sha111111111"
    )
    posts_after_open = len(_check_run_posts(transport))
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    clock[0] = start + timedelta(seconds=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha222222222")
    )
    results = prs.process_due_reviews(ctx, now=_window(ctx, clock[0]))

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("reopen") == 1
    assert _commands(runner).count("create") == 1
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("assign") == 1
    assert len(_check_run_posts(transport)) == posts_after_open + 1

    edit = _first_argvs(runner, "edit")
    assert "t_created" in edit
    title = edit[edit.index("--title") + 1]
    assert "(round 2)" in title
    body = edit[edit.index("--body") + 1]
    assert "Round 2" in body
    assert (
        "previous reviewed sha sha111111111 -> this head sha222222222"
        in body
    )

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.last_reviewed_sha == "sha222222222"
    assert ctx.state.meta_get("pr_round:sur9e!44") == "2"
    assert (
        ctx.state.meta_get("pr_round_sha:sur9e!44") == "sha222222222"
    )


def test_running_round_for_the_same_sha_is_never_killed(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(prs, "utcnow", lambda: start)

    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha111111111",
        status="debouncing",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", "sha111111111")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "running"}}),
        "",
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["running_current"]
    assert _commands(runner).count("reclaim") == 0
    assert _check_run_posts(transport) == []
    assert _check_run_patches(transport) == []
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.last_reviewed_sha == "sha111111111"


def test_supersede_without_reclaim_capability_notes_and_defers(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "none")
    notes = []
    runner = RecorderRunner()
    box = {"head_sha": "sha222222222"}
    transport = github_transport(box)
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=transport,
        notify_fn=lambda ctx, kind, text, **kw: notes.append((kind, text)),
    )

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(ctx, "sha111111111")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "running"}}),
        "",
    )

    clock[0] = start + timedelta(seconds=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha222222222")
    )
    results = prs.process_due_reviews(ctx, now=_window(ctx, clock[0]))

    assert [row["action"] for row in results] == ["supersede_unsupported"]
    assert _argvs(runner, "reclaim") == []
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.status == "supersede_unsupported"
    assert entity.review_due_at is not None
    assert len(notes) == 1
    assert "reclaim" in notes[0][1]
    assert len(_check_run_patches(transport)) == 1


def test_same_sha_repush_is_a_noop(tmp_path, shipped_config, monkeypatch):
    """A push carrying the sha already dispatched buys no second round."""
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(ctx, "sha111111111")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    edits_before = _commands(runner).count("edit")
    posts_before = len(_check_run_posts(transport))

    clock[0] = start + timedelta(seconds=5)
    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha111111111")
    )
    clock[0] = start + timedelta(hours=1)
    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["noop"]
    assert _commands(runner).count("edit") == edits_before
    assert _commands(runner).count("assign") == 0
    assert len(_check_run_posts(transport)) == posts_before
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.last_reviewed_sha == "sha111111111"


def test_pre_a3_done_card_without_verdict_ledger_reopens_round_2(
    tmp_path, shipped_config, monkeypatch
):
    """Upgrade path: a live card from before A3 must not restart at round 1."""
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    # Pre-A3 row: last_reviewed_sha set, no pr_verdict_sha meta at all.
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha111111111",
        status="review_requested",
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha222222222")
    )
    clock[0] = start + timedelta(hours=1)
    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("create") == 0
    assert _commands(runner).count("reopen") == 1
    edit = " ".join(_first_argvs(runner, "edit"))
    assert "Round 2" in edit
    assert "sha222222222" in edit


def test_creation_leaves_last_reviewed_sha_none(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="abc123def456"))

    assert _commands(runner).count("create") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha is None
    assert entity.last_head_sha == "abc123def456"
    assert (
        ctx.state.meta_get("pr_round_sha:sur9e!44") == "abc123def456"
    )


# -- reconcile backfill ---------------------------------------------------
def pr_item(
    number=44,
    *,
    login="octocat",
    draft=False,
    title="Add sync engine",
    head_ref="feat/sync",
    head_sha="abc123def456",
    updated_at="2026-11-03T11:00:00Z",
):
    item = dict(
        pr_event(
            "opened",
            number=number,
            login=login,
            draft=draft,
            title=title,
            head_ref=head_ref,
            head_sha=head_sha,
            updated_at=updated_at,
        )["pull_request"]
    )
    item["number"] = number
    return item


def pulls_transport(pulls, *, size=60):
    def respond(method, url, headers=None, body=None):
        if "/pulls?" in url or url.endswith("/pulls"):
            return json_response(200, pulls)
        if "/pulls/" in url:
            return json_response(200, pr_event()["pull_request"])
        if method in ("POST", "PATCH") and "check-runs" in url:
            return json_response(201, {"id": 9002})
        if "check-runs" in url:
            return json_response(200, {"check_runs": []})
        if url.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    return FakeTransport([respond] * size)


def test_backfill_creates_card_for_open_human_pr(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #44 — Add sync engine"
    body = runner.calls[0]["body"]
    assert "# Review PR #44 — Add sync engine" in body
    assert "https://github.com/example-org/sur9e/pull/44" in body
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.last_head_sha == "abc123def456"


def test_reconcile_prs_backfills_open_prs(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
    )

    prs.reconcile_prs(ctx, "example-org/sur9e")

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #44 — Add sync engine"
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"


def test_reconcile_prs_archives_closed_review_cards(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner(
        {
            "list": (
                0,
                json.dumps(
                    [
                        {
                            "id": "t_closed",
                            "title": "Review PR #45 — Gone",
                            "body": "https://github.com/example-org/sur9e/pull/45",
                            "status": "ready",
                        },
                        {
                            "id": "t_open",
                            "title": "Review PR #44 — Alive",
                            "body": "https://github.com/example-org/sur9e/pull/44",
                            "status": "ready",
                        },
                    ]
                ),
                "",
            )
        }
    )
    transport = close_transport(
        prs={
            "list": [pr_item(44)],
            45: pr_event(
                number=45, merged=False, state="closed"
            )["pull_request"],
        }
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_open",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )

    prs.reconcile_prs(ctx, "example-org/sur9e")

    archives = _argvs(runner, "archive")
    assert [argv[5] for argv in archives] == ["t_closed"]
    completes = _argvs(runner, "complete")
    assert [argv[5] for argv in completes] == ["t_closed"]
    comments = _argvs(runner, "comment")
    assert len(comments) == 1
    assert comments[0][5] == "t_closed"
    assert "PR #45 closed without merge — closing review card" in comments[0][6]
    assert "t_open" not in [argv[5] for argv in archives]

    summary = [
        record
        for record in caplog.records
        if getattr(record, "event", "") == "reconcile.prs_closed_sweep"
    ]
    assert len(summary) == 1
    entity = ctx.state.get_entity("sur9e", "pr", 45)
    assert entity.status == "closed"


def test_reconcile_prs_read_failure_archives_nothing(tmp_path, shipped_config):
    runner = RecorderRunner(
        {
            "list": (
                0,
                json.dumps(
                    [
                        {
                            "id": "t_closed",
                            "title": "Review PR #45 — Gone",
                            "body": "https://github.com/example-org/sur9e/pull/45",
                            "status": "ready",
                        }
                    ]
                ),
                "",
            )
        }
    )
    transport = close_transport(
        prs={
            "list": [pr_item(44)],
            45: TransportError("github is down"),
        }
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_open",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )

    prs.reconcile_prs(ctx, "example-org/sur9e")

    assert _commands(runner).count("archive") == 0
    assert _commands(runner).count("complete") == 0
    assert _commands(runner).count("comment") == 0
    assert ctx.state.get_entity("sur9e", "pr", 45) is None


def _closed_pr_payload(number, *, merged=False):
    return pr_event(number=number, merged=merged, state="closed")[
        "pull_request"
    ]


def test_closed_pr_sweep_is_idempotent_across_passes(tmp_path, shipped_config):
    runner = StatefulKanbanRunner()
    for number in (45, 46):
        runner.seed(
            "t_pr_%s" % number,
            status="ready",
            title="Review PR #%s — Gone" % number,
            body="https://github.com/example-org/sur9e/pull/%s" % number,
        )
    transport = close_transport(
        prs={
            "list": [],
            45: _closed_pr_payload(45),
            46: _closed_pr_payload(46),
        }
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    for number in (45, 46):
        ctx.state.upsert_entity(
            "sur9e",
            "pr",
            number,
            card_id="t_pr_%s" % number,
            board="sur9e",
            last_head_sha="abc123def456",
            status="review_requested",
        )
    try:
        first = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        second = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert first["candidates"] == 2
    assert first["closed"] == 2
    assert second["candidates"] == 0
    assert second["closed"] == 0
    assert runner.tasks["t_pr_45"]["status"] == "archived"
    assert runner.tasks["t_pr_46"]["status"] == "archived"


def test_closed_pr_sweep_skips_already_terminal_entities(
    tmp_path, shipped_config
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_pr_47",
        status="archived",
        title="Review PR #47 — Gone",
        body="https://github.com/example-org/sur9e/pull/47",
    )
    transport = FakeTransport([])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        47,
        card_id="t_pr_47",
        board="sur9e",
        last_head_sha="abc123def456",
        status="merged",
    )
    try:
        summary = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert summary["candidates"] == 0
    assert summary["closed"] == 0
    assert transport.requests == []


def test_closed_pr_sweep_never_selects_an_open_pr(tmp_path, shipped_config):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_pr_44",
        status="ready",
        title="Review PR #44 — Alive",
        body="https://github.com/example-org/sur9e/pull/44",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_pr_44",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )
    try:
        summary = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[{"number": 44}]
        )
    finally:
        ctx.close()

    assert summary["candidates"] == 0
    assert summary["closed"] == 0
    assert [name for name in _commands(runner) if name != "list"] == []


@pytest.mark.parametrize("entity_status", ["merged", None])
def test_closed_pr_sweep_still_closes_an_active_card_once(
    tmp_path, shipped_config, entity_status
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_pr_48",
        status="ready",
        title="Review PR #48 — Gone",
        body="https://github.com/example-org/sur9e/pull/48",
    )
    transport = close_transport(
        prs={"list": [], 48: _closed_pr_payload(48)}
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    if entity_status is not None:
        ctx.state.upsert_entity(
            "sur9e",
            "pr",
            48,
            card_id="t_pr_48",
            board="sur9e",
            last_head_sha="abc123def456",
            status=entity_status,
        )
    try:
        first = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        assert runner.tasks["t_pr_48"]["status"] == "archived"
        second = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert first["candidates"] == 1
    assert first["closed"] == 1
    assert second["candidates"] == 0
    assert second["closed"] == 0


def test_closed_pr_sweep_retries_a_failed_card_close(tmp_path, shipped_config):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_pr_49",
        status="ready",
        title="Review PR #49 — Gone",
        body="https://github.com/example-org/sur9e/pull/49",
    )
    transport = close_transport(
        prs={"list": [], 49: _closed_pr_payload(49)}
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        49,
        card_id="t_pr_49",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )

    runner.fail_once(lambda command, argv, runner: command == "complete")
    runner.fail_once(lambda command, argv, runner: command == "complete")
    runner.fail_once(lambda command, argv, runner: command == "reclaim")
    runner.fail_once(lambda command, argv, runner: command == "archive")
    runner.fail_once(lambda command, argv, runner: command == "archive")

    try:
        first = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        assert first["candidates"] == 1
        assert first["closed"] == 0
        assert first["skipped"] == 1
        assert runner.tasks["t_pr_49"]["status"] not in ("done", "archived")
        entity = ctx.state.get_entity("sur9e", "pr", 49)
        assert entity.status == "review_requested"
        assert entity.review_due_at is None

        second = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        assert second["candidates"] == 1
        assert second["closed"] == 1
        assert runner.tasks["t_pr_49"]["status"] == "archived"
        assert ctx.state.get_entity("sur9e", "pr", 49).status == "closed"

        third = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert third["candidates"] == 0
    assert third["closed"] == 0


def test_closed_pr_sweep_disposes_a_vanished_review_card(
    tmp_path, shipped_config
):
    runner = StatefulKanbanRunner()
    # The real CLI wording (hermes_cli/kanban.py:505), not the fake's fallback.
    runner.show_responses["t_gone"] = (1, "", "no such task: t_gone")
    transport = close_transport(
        prs={"list": [], 49: _closed_pr_payload(49)}
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        49,
        card_id="t_gone",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )

    runner.fail_once(lambda command, argv, runner: command == "reclaim")
    runner.fail_once(lambda command, argv, runner: command == "archive")
    runner.fail_once(lambda command, argv, runner: command == "archive")

    try:
        first = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        entity = ctx.state.get_entity("sur9e", "pr", 49)
        assert first["candidates"] == 1
        assert first["closed"] == 1
        assert first["skipped"] == 0
        assert first["errors"] == 0
        assert entity.status == "closed"
        assert entity.review_due_at is None

        second = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert second["candidates"] == 0
    assert second["closed"] == 0
    for command in ("complete", "reclaim", "archive"):
        assert all(
            "t_gone" not in argv for argv in _argvs(runner, command)
        )


BOARD_GONE = (
    "kanban: board 'sur9e' does not exist. "
    "Create it with `hermes kanban boards create sur9e`."
)


def _removed_board_runner(argv, env, timeout=None):
    return subprocess.CompletedProcess(argv, 1, "", BOARD_GONE)


def test_closed_pr_sweep_disposes_a_removed_board(tmp_path, shipped_config):
    runner = _removed_board_runner
    transport = close_transport(
        prs={"list": [], 49: _closed_pr_payload(49)}
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        49,
        card_id="t_gone",
        board="sur9e",
        last_head_sha="abc123def456",
        status="review_requested",
    )

    try:
        first = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
        entity = ctx.state.get_entity("sur9e", "pr", 49)
        assert first["candidates"] == 1
        assert first["closed"] == 1
        assert first["skipped"] == 0
        assert first["errors"] == 0
        assert entity.status == "closed"
        assert entity.review_due_at is None

        second = prs.archive_closed_review_cards(
            ctx, "example-org/sur9e", items=[]
        )
    finally:
        ctx.close()

    assert second["candidates"] == 0
    assert second["closed"] == 0


def test_backfill_skips_bot_authors(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44, login="dependabot[bot]")]),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert _argvs(runner, "create") == []
    assert ctx.state.get_entity("sur9e", "pr", 44) is None


def test_backfill_skips_release_prs(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport(
            [
                pr_item(
                    127,
                    login="octocat",
                    title="chore(main): release 0.5.1",
                    head_ref=(
                        "release-please--branches--main--components--sur9e"
                    ),
                )
            ]
        ),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert _argvs(runner, "create") == []
    assert ctx.state.get_entity("sur9e", "pr", 127) is None


def test_backfill_creates_card_for_release_title_without_version(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport(
            [
                pr_item(
                    129,
                    login="octocat",
                    title="chore: release notes typo",
                    head_ref="docs/release-notes-typo",
                )
            ]
        ),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #129 — chore: release notes typo"
    entity = ctx.state.get_entity("sur9e", "pr", 129)
    assert entity.card_id == "t_created"


def test_backfill_skips_versioned_release_title_on_ordinary_branch(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport(
            [
                pr_item(
                    128,
                    login="octocat",
                    title="chore: release v1.2.3",
                    head_ref="chore/release",
                )
            ]
        ),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert _argvs(runner, "create") == []
    assert ctx.state.get_entity("sur9e", "pr", 128) is None


def test_normal_pr_from_same_author_still_gets_one_card(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(
        ctx,
        pr_event(
            "opened",
            number=128,
            login="octocat",
            title="Add thing",
            head_ref="feat/thing",
        ),
    )

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #128 — Add thing"
    entity = ctx.state.get_entity("sur9e", "pr", 128)
    assert entity.card_id == "t_created"


def test_release_pr_is_re_enabled_by_empty_prefix_lists(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    config = replace(
        shipped_config,
        prs=PrsConfig(skip_head_prefixes=(), skip_title_prefixes=()),
    )
    ctx = make_ctx(tmp_path, config, runner)

    prs.handle_pull_request(
        ctx,
        pr_event(
            "opened",
            number=127,
            login="octocat",
            title="chore(main): release 0.5.1",
            head_ref="release-please--branches--main--components--sur9e",
        ),
    )

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    title = creates[0][creates[0].index("create") + 1]
    assert title == "Review PR #127 — chore(main): release 0.5.1"
    entity = ctx.state.get_entity("sur9e", "pr", 127)
    assert entity.card_id == "t_created"


def test_backfill_skips_draft_prs(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44, draft=True)]),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert _argvs(runner, "create") == []
    assert ctx.state.get_entity("sur9e", "pr", 44) is None


def test_backfill_leaves_existing_card_untouched(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
    )
    calls = []
    real_ensure = prs._ensure_card

    def spy(*args, **kwargs):
        calls.append(args[1:3])
        return real_ensure(*args, **kwargs)

    monkeypatch.setattr(prs, "_ensure_card", spy)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        last_head_sha="oldsha",
        last_reviewed_sha="oldsha",
        last_updated_at="2026-11-01T00:00:00Z",
        status="review_requested",
    )
    ctx.state.set_card("sur9e", "pr", 44, "t_existing", "sur9e")
    before = ctx.state.get_entity("sur9e", "pr", 44)

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert calls == []
    assert _argvs(runner, "create") == []
    assert ctx.state.get_entity("sur9e", "pr", 44) == before


def test_backfill_leaves_debouncing_entity_untouched(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
    )
    due = "2026-11-03T11:10:00Z"
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        last_head_sha="pending123",
        last_updated_at="2026-11-03T11:00:00Z",
        status="debouncing",
        review_due_at=due,
    )
    before = ctx.state.get_entity("sur9e", "pr", 44)

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert _argvs(runner, "create") == []
    after = ctx.state.get_entity("sur9e", "pr", 44)
    assert after == before
    assert after.card_id is None
    assert after.status == "debouncing"
    assert after.review_due_at == due


def test_backfill_is_idempotent(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")
    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert len(_argvs(runner, "create")) == 1


def test_backfill_dry_run_records_create_without_subprocess(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=pulls_transport([pr_item(44)]),
        dry_run=True,
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")

    assert runner.calls == []
    records = _dry_records(ctx)
    creates = [row for row in records if row["op"] == "kanban.create"]
    assert len(creates) == 1
    assert creates[0]["repo"] == "sur9e"
    assert creates[0]["payload"]["repo"] == "sur9e"
    assert creates[0]["payload"]["title"] == "Review PR #44 — Add sync engine"


def test_backfill_one_repo_failure_does_not_stop_another(
    tmp_path, shipped_config
):
    def respond(method, url, headers=None, body=None):
        if "/sur9e/pulls?" in url:
            raise RuntimeError("github is down")
        if "/hermes-finance/pulls?" in url:
            return json_response(200, [pr_item(7, title="Finance sync")])
        if method in ("POST", "PATCH") and "check-runs" in url:
            return json_response(201, {"id": 9003})
        if "check-runs" in url:
            return json_response(200, {"check_runs": []})
        if url.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        runner,
        transport=FakeTransport([respond] * 60),
    )

    prs.backfill_open_prs(ctx, "example-org/sur9e")
    prs.backfill_open_prs(ctx, "example-org/hermes-finance")

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    assert creates[0][creates[0].index("create") + 1] == (
        "Review PR #7 — Finance sync"
    )
    assert ctx.state.get_entity("sur9e", "pr", 44) is None
    assert ctx.state.get_entity("hermes-finance", "pr", 7).card_id == "t_created"


# -- feature shim ---------------------------------------------------------
def test_feature_shim_registers_handler_and_reconciler():
    # plugins.load_all() caching is tracked as t_e4929271.
    plugins._LOADED = None
    try:
        plugins.load_all()
        assert prs.handle_pull_request in router.registered().get(
            "pull_request", []
        )
        assert prs.handle_check_run in router.registered().get(
            "check_run", []
        )
        assert prs.process_due_reviews in router.registered_tails()
        assert prs.reconcile_prs in reconcile.registered_reconcilers().get(
            "pr", []
        )
    finally:
        plugins._LOADED = None


# -- A5: pause, resume and the force marker -------------------------------
def _command_event(body, *, number=44):
    return {
        "action": "created",
        "issue": {
            "number": number,
            "pull_request": {
                "url": "https://api.github.com/repos/example-org/sur9e/pulls/%s"
                % number
            },
        },
        "comment": {
            "id": 555,
            "body": body,
            "user": {"login": "octocat", "type": "User"},
            "author_association": "MEMBER",
        },
        "repository": {"name": "sur9e", "full_name": "example-org/sur9e"},
    }


def test_paused_synchronize_publishes_only_the_paused_check(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    prs.set_paused(ctx, "sur9e", 44, head_sha="sha111111111")

    prs.handle_pull_request(
        ctx, pr_event("synchronize", head_sha="sha222222222")
    )

    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.status == "paused"
    assert entity.last_head_sha == "sha222222222"
    assert _commands(runner) == []

    posts = _check_run_posts(transport)
    assert len(posts) == 1
    body = json.loads(posts[0].body.decode("utf-8"))
    assert body["head_sha"] == "sha222222222"
    assert body["status"] == "completed"
    assert body["conclusion"] == "neutral"
    assert body["output"]["title"] == "Review paused"
    assert posts[0].url.endswith("/repos/example-org/sur9e/check-runs")


def test_resume_command_dispatches_once_and_clears_the_pause(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha111111111",
        status="paused",
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    prs.set_paused(ctx, "sur9e", 44, head_sha="sha111111111")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    prs.register_handlers()
    commands.register_handlers()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        _command_event("@hermes-review resume"),
        "d-resume",
    )

    assert outcome.status == "handled"
    assert prs.paused(ctx, "sur9e", 44) is False
    assert len(_check_run_posts(transport)) == 1
    assert _commands(runner).count("edit") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha222222222"
    assert entity.review_due_at is None


def test_review_command_while_paused_dispatches_and_keeps_the_pause(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha111111111",
        status="paused",
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    prs.set_paused(ctx, "sur9e", 44, head_sha="sha111111111")
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    prs.register_handlers()
    commands.register_handlers()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        _command_event("@hermes-review review"),
        "d-review-paused",
    )

    assert outcome.status == "handled"
    assert prs.paused(ctx, "sur9e", 44) is True
    assert len(_check_run_posts(transport)) == 1
    assert _commands(runner).count("edit") == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha222222222"


def test_force_marker_is_consumed_and_a_second_sweep_is_a_noop(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)

    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(prs, "utcnow", lambda: start)

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(
        ctx, "sha111111111", round_no=1, verdict_sha="sha111111111"
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    posts_before = len(_check_run_posts(transport))

    prs.arm_round_now(
        ctx, "sur9e", 44, mode="full", head_sha="sha111111111"
    )
    assert ctx.state.meta_get("pr_force:sur9e!44") is not None

    first = prs.process_due_reviews(ctx)
    assert [row["action"] for row in first] == ["reopened"]
    assert ctx.state.meta_get("pr_force:sur9e!44") in (None, "")
    assert len(_check_run_posts(transport)) == posts_before + 1

    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        review_due_at=prs.iso(start + timedelta(minutes=5)),
    )
    second = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=6)
    )
    assert [row["action"] for row in second] == ["noop"]
    assert len(_check_run_posts(transport)) == posts_before + 1


def test_full_force_does_not_advance_an_open_card_round(
    tmp_path, shipped_config, monkeypatch
):
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    monkeypatch.setattr(
        prs,
        "utcnow",
        lambda: datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc),
    )

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(
        ctx, "sha111111111", round_no=1, verdict_sha="sha111111111"
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )

    prs.arm_round_now(
        ctx, "sur9e", 44, mode="full", head_sha="sha111111111"
    )
    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["reopened"]
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"
    body = _first_argvs(runner, "edit")[
        _first_argvs(runner, "edit").index("--body") + 1
    ]
    assert "Round 1" in body
    assert "Round 2" not in body


def test_full_force_advances_a_done_card_round(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen")
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    monkeypatch.setattr(
        prs,
        "utcnow",
        lambda: datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc),
    )

    prs.handle_pull_request(ctx, pr_event("opened", head_sha="sha111111111"))
    _seed_dispatched(
        ctx, "sha111111111", round_no=1, verdict_sha="sha111111111"
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "done"}}),
        "",
    )

    prs.arm_round_now(
        ctx, "sur9e", 44, mode="full", head_sha="sha111111111"
    )
    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("reopen") == 1
    assert ctx.state.meta_get("pr_round:sur9e!44") == "2"
    edit = _first_argvs(runner, "edit")
    assert "(round 2)" in edit[edit.index("--title") + 1]


def test_pause_row_suppresses_a_timer_even_when_the_status_is_not_paused(
    tmp_path, shipped_config
):
    """The pause meta row is authoritative, not the display mirror.

    A row whose `status` was overwritten (a forced round that dispatched after
    the pause) still must not run an automatic round from an armed timer.
    """
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha222222222",
        last_reviewed_sha="sha111111111",
        status="review_requested",
    )
    prs.set_paused(ctx, "sur9e", 44, head_sha="sha111111111")
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        status="review_requested",
        review_due_at="2026-11-03T10:59:00Z",
    )
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )

    results = prs.process_due_reviews(ctx)

    assert [row["action"] for row in results] == ["paused"]
    assert _check_run_posts(transport) == []
    assert _commands(runner) == []
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.status == "paused"


# -- ping-review CLI ------------------------------------------------------
def _ping_args(**overrides):
    values = {
        "repo": "sur9e",
        "number": 44,
        "verdict": "Changes needed",
        "one_line": "no review was performed",
        "title": None,
        "url": None,
        "card": None,
        "config": None,
        "state_dir": None,
        "dry_run": False,
        "json": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_build_brief_tells_the_worker_to_use_ping_review(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(ctx, pr_event("opened"))

    body = runner.calls[0]["body"]
    assert "ping-review" in body
    assert "--verdict" in body
    assert "--one-line" in body
    assert "[#dev]" not in body
    assert "review #" not in body
    assert "<verdict> — <one-line>" not in body
    assert "## Report (structured — the renderer rejects prose)" in body
    assert "--report-file" in body
    assert ".dispatch/<repo>-<number>-review.json" in body
    assert '"findings"' in body
    assert "exits 3" in body
    assert "kanban root" in body
    assert "channel_directory.json" in body


def test_build_brief_names_the_source_card_when_the_pr_has_one(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, shipped_config, runner)

    prs.handle_pull_request(
        ctx,
        pr_event(
            "opened",
            body="Implements t_3d755bf6",
            head_ref="feat/sync",
        ),
    )

    body = runner.calls[0]["body"]
    assert "--source-card t_3d755bf6" in body
    assert "the verdict comment lands on that source card" in body
    assert "exits 3" in body
    assert "kanban root" in body
    assert "channel_directory.json" in body


def test_build_brief_open_pr_renders_labels_section_matching_the_triager(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(
        issues,
        "label_helper_interpreter",
        lambda configured=None: "/opt/ghks/helper-python",
    )
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    body = prs.build_brief(ctx, "sur9e", 44, pr_event()["pull_request"])

    assert "## Labels" in body
    expected_prefix = issues.label_helper_command(
        ctx.config.label_helper_python
    )
    assert "/opt/ghks/helper-python" in expected_prefix
    config_path = str(
        Path(ctx.config.source_path).expanduser().resolve()
    )
    assert "%s --config %s label sur9e 44" % (
        expected_prefix,
        config_path,
    ) in body

    triage_body = issues.triager_brief(
        "sur9e",
        "sur9e",
        44,
        "t_card",
        {"title": "x", "html_url": "https://github.com/example-org/sur9e/issues/44"},
        None,
        config_path=config_path,
        areas=ctx.config.areas_for("sur9e"),
        label_python=ctx.config.label_helper_python,
    )
    triage_helper_line = next(
        line for line in triage_body.splitlines() if "label sur9e 44" in line
    )
    triage_prefix = triage_helper_line.strip().split(" label ")[0]
    assert triage_prefix == "%s --config %s" % (expected_prefix, config_path)
    assert triage_prefix + " label sur9e 44" in body

    for name in (
        "type:bug",
        "type:feature",
        "type:question",
        "type:task",
        "priority:p0",
        "priority:p1",
        "priority:p2",
        "priority:p3",
    ):
        assert name in body
    assert "none configured for this repo" in body
    assert "exactly one type: label" in body
    assert "exactly one priority: label" in body
    assert "0-2 area:" in body
    assert "Labels are additive" in body
    assert "remove, rename or edit" in body
    assert "status:*" in body
    assert (
        "If the helper refuses a label, quote its stdout line verbatim in "
        "the report; do not diagnose the interpreter or the toolchain."
    ) in body
    assert "built from the helper's stdout lines" in body
    assert "copy the helper's own JSON fields" not in body
    assert '"refused": ["<refused line verbatim>"]' in body


def test_build_brief_labels_section_lists_configured_areas(
    tmp_path, shipped_config
):
    repos = dict(shipped_config.repos)
    repos["sur9e"] = replace(repos["sur9e"], areas=("sync", "ui"))
    config = replace(shipped_config, repos=repos)
    ctx = make_ctx(tmp_path, config, RecorderRunner())

    body = prs.build_brief(ctx, "sur9e", 44, pr_event()["pull_request"])

    assert "area: allowed values for this repo: sync, ui" in body
    assert "none configured for this repo" not in body


def test_build_brief_grades_severity_by_real_impact(tmp_path, shipped_config):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    body = prs.build_brief(ctx, "sur9e", 44, pr_event()["pull_request"])

    section = body.split("## Severity — grade by real impact\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    assert "required checks and rulesets" in section
    assert "it is Minor at most" in section
    assert "worst case: …; contained by: …" in section
    # The section sits between the depth rules and the verdict list.
    assert body.index("## Depth") < body.index("## Severity")
    assert body.index("## Severity") < body.index("## Verdict (pick one)")


@pytest.mark.parametrize(
    "event_kwargs, state",
    [
        ({"merged": True, "state": "closed"}, "merged"),
        ({"state": "closed"}, "closed"),
    ],
)
def test_build_brief_merged_or_closed_pr_says_not_to_label(
    tmp_path, shipped_config, event_kwargs, state
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    body = prs.build_brief(
        ctx, "sur9e", 44, pr_event(**event_kwargs)["pull_request"]
    )

    assert "## Labels" in body
    assert "Do not apply any label" in body
    assert "this PR is %s" % state in body
    assert "label sur9e 44" not in body


def test_build_brief_draft_pr_still_renders_the_labels_step(
    tmp_path, shipped_config
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    body = prs.build_brief(
        ctx, "sur9e", 44, pr_event(draft=True)["pull_request"]
    )

    assert "## Labels" in body
    assert "Do not apply any label" not in body
    assert "label sur9e 44" in body


def test_build_brief_describes_the_labels_object_from_helper_text_lines(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(
        issues,
        "label_helper_interpreter",
        lambda configured=None: "/opt/ghks/helper-python",
    )
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    body = prs.build_brief(ctx, "sur9e", 44, pr_event()["pull_request"])

    assert "built from the helper's stdout lines" in body
    assert "helper prints text lines, not JSON" in body
    assert '"applied": [<names on the applied line>]' in body
    assert "`sur9e#44: applied <names>` line" in body
    assert "`created <name>` lines" in body
    assert '"<refused line verbatim>"' in body
    assert "`refused …` stdout lines, verbatim" in body
    assert "copy the helper's own JSON fields" not in body

    config_path = str(
        Path(ctx.config.source_path).expanduser().resolve()
    )
    expected_prefix = issues.label_helper_command(
        ctx.config.label_helper_python
    )
    helper_line = next(
        line for line in body.splitlines() if "label sur9e 44" in line
    )
    assert "--json" not in helper_line
    assert helper_line.strip() == (
        "%s --config %s label sur9e 44 <label> [<label> ...]"
        % (expected_prefix, config_path)
    )

    triage_body = issues.triager_brief(
        "sur9e",
        "sur9e",
        44,
        "t_card",
        {
            "title": "x",
            "html_url": "https://github.com/example-org/sur9e/issues/44",
        },
        None,
        config_path=config_path,
        areas=ctx.config.areas_for("sur9e"),
        label_python=ctx.config.label_helper_python,
    )
    triage_helper_line = next(
        line for line in triage_body.splitlines() if "label sur9e 44" in line
    )
    triage_prefix = triage_helper_line.strip().split(" label ")[0]
    assert triage_prefix == "%s --config %s" % (expected_prefix, config_path)
    assert triage_prefix + " label sur9e 44" in body


def test_build_brief_labels_section_lists_current_pr_labels(
    tmp_path, shipped_config
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    pr = pr_event()["pull_request"]
    pr["labels"] = [
        {"name": "priority:p2", "color": "ededed"},
        "type:feature",
    ]
    body = prs.build_brief(ctx, "sur9e", 44, pr)

    assert body.count("Current PR labels:") == 1
    assert "Current PR labels: priority:p2, type:feature" in body
    assert (
        "Read the PR's current labels first (they are listed in this brief / "
        "via the PR API). If it already has a `type:` or `priority:` label, "
        "keep it and do not add a second one."
    ) in body

    without_key = pr_event()["pull_request"]
    without_key.pop("labels", None)
    body = prs.build_brief(ctx, "sur9e", 44, without_key)
    assert "Current PR labels: unknown — read them via the PR API" in body

    empty = pr_event(labels=[])["pull_request"]
    body = prs.build_brief(ctx, "sur9e", 44, empty)
    assert "Current PR labels: none" in body


def test_build_brief_missing_labels_key_differs_from_present_empty(
    tmp_path, shipped_config
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    missing = pr_event()["pull_request"]
    missing.pop("labels", None)
    body = prs.build_brief(ctx, "sur9e", 44, missing)
    assert "Current PR labels: unknown — read them via the PR API" in body
    assert "Current PR labels: none" not in body

    empty_payload = prs.build_brief(ctx, "sur9e", 44, {})
    assert (
        "Current PR labels: unknown — read them via the PR API"
        in empty_payload
    )

    present_empty = prs.build_brief(
        ctx, "sur9e", 44, pr_event(labels=[])["pull_request"]
    )
    assert "Current PR labels: none" in present_empty
    assert "Current PR labels: unknown" not in present_empty

    nonempty = prs.build_brief(
        ctx,
        "sur9e",
        44,
        pr_event(labels=[{"name": "type:bug"}])["pull_request"],
    )
    assert "Current PR labels: type:bug" in nonempty


def test_build_brief_closed_draft_skips_the_labels_step(
    tmp_path, shipped_config
):
    ctx = make_ctx(tmp_path, shipped_config, RecorderRunner())

    closed_draft = pr_event(draft=True, state="closed")["pull_request"]
    body = prs.build_brief(ctx, "sur9e", 44, closed_draft)

    assert "- State: closed · Round 1" in body
    assert "Do not apply any label" in body
    assert "this PR is closed" in body
    assert "label sur9e 44" not in body
    assert "Current PR labels:" not in body

    cases = [
        (pr_event()["pull_request"], "- State: open · Round 1", True),
        (
            pr_event(draft=True)["pull_request"],
            "- State: draft · Round 1",
            True,
        ),
        (
            pr_event(merged=True, state="closed")["pull_request"],
            "- State: merged · Round 1",
            False,
        ),
    ]
    for pr, state_line, labels_step in cases:
        rendered = prs.build_brief(ctx, "sur9e", 44, pr)
        assert state_line in rendered
        if labels_step:
            assert "Do not apply any label" not in rendered
            assert "label sur9e 44" in rendered
        else:
            assert "Do not apply any label" in rendered
            assert "this PR is merged" in rendered
            assert "label sur9e 44" not in rendered


def test_ping_review_resolves_from_gh_and_delivers_direct(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    calls = []

    def notify_fn(ctx, kind, text, *, direct=False, repo=None):
        calls.append(
            {"kind": kind, "text": text, "direct": direct, "repo": repo}
        )
        return text

    transport = FakeTransport(
        [
            json_response(
                200,
                {
                    "title": "Add sync engine",
                    "html_url": "https://github.com/example-org/sur9e/pull/44",
                },
            )
        ]
    )
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        RecorderRunner(),
        transport=transport,
        notify_fn=notify_fn,
    )
    ctx.state.set_card("sur9e", "pr", 44, "t_card_44", "sur9e")
    monkeypatch.setattr(prs, "build_context", lambda config: ctx)

    rc = prs.run_ping_review(_ping_args(config=str(config_path)))

    expected = (
        "**example-org/sur9e#44** · Add sync engine\n"
        "⚠️ **Changes needed** — no review was performed\n"
        "- review: <https://github.com/example-org/sur9e/pull/44>\n"
        "- card: t_card_44"
    )
    assert rc == 0
    assert calls == [
        {
            "kind": "dev",
            "text": expected,
            "direct": True,
            "repo": "sur9e",
        }
    ]
    assert capsys.readouterr().out.strip() == expected


def test_ping_review_explicit_card_wins(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    calls = []

    def notify_fn(ctx, kind, text, *, direct=False, repo=None):
        calls.append(text)
        return text

    ctx = make_ctx(
        tmp_path,
        shipped_config,
        RecorderRunner(),
        notify_fn=notify_fn,
    )
    monkeypatch.setattr(prs, "build_context", lambda config: ctx)

    rc = prs.run_ping_review(
        _ping_args(
            config=str(config_path),
            title="Add sync engine",
            url="https://github.com/example-org/sur9e/pull/44",
            card="t_explicit",
        )
    )

    assert rc == 0
    assert "- card: t_explicit" in calls[0]


def test_ping_review_requires_flags_without_a_github_client(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx = make_ctx(
        tmp_path, shipped_config, RecorderRunner(), notify_fn=lambda *a, **k: None
    )
    ctx.gh = None
    monkeypatch.setattr(prs, "build_context", lambda config: ctx)

    rc = prs.run_ping_review(_ping_args(config=str(config_path)))

    assert rc == 2
    assert "--title and --url are required" in capsys.readouterr().err


def test_ping_review_dry_run_records_instead_of_sending(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx = make_ctx(
        tmp_path,
        shipped_config,
        RecorderRunner(),
        dry_run=True,
        notify_fn=notify.notify,
    )
    monkeypatch.setattr(prs, "build_context", lambda config: ctx)

    rc = prs.run_ping_review(
        _ping_args(
            config=str(config_path),
            title="Add sync engine",
            url="https://github.com/example-org/sur9e/pull/44",
            dry_run=True,
            json=True,
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["delivered"] is False
    assert payload["target"] == "#dev"
    assert payload["text"].startswith(
        "**example-org/sur9e#44** · Add sync engine"
    )

    records = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[-1]["op"] == "discord.send"
    assert records[-1]["payload"]["target"] == "discord:#dev"
    assert records[-1]["payload"]["text"] == payload["text"]


# -- reconcile catch-up: finish a check from the review already posted -----
def _seed_pending_check(
    ctx, sha, *, repo="sur9e", number=44, check_id=4242, round_no=3
):
    ctx.state.meta_set(
        "check_run:%s#%s" % (repo, number),
        json.dumps(
            {
                "check_id": check_id,
                "sha": sha,
                "round_no": round_no,
                "card_id": "t_created",
                "completed": False,
            },
            sort_keys=True,
        ),
    )
    ctx.state.meta_set("pr_round:%s!%s" % (repo, number), round_no)
    ctx.state.meta_set("pr_round_sha:%s!%s" % (repo, number), sha)


def _posted_review(
    *, sha, verdict="Ship", review_id=1001, login="hermes[bot]", body=None
):
    if body is None:
        body = "### 🤖 Hermes review — %s\n\nLooks good." % verdict
    return {
        "id": review_id,
        "commit_id": sha,
        "body": body,
        "user": {"login": login},
        "html_url": (
            "https://github.com/example-org/sur9e/pull/44"
            "#pullrequestreview-%s" % review_id
        ),
    }


def catch_up_transport(reviews, *, size=100, app_slug="hermes", app_response=None,
                       head_sha=None):
    payload = pr_event(number=44)["pull_request"]
    if head_sha:
        payload = dict(payload)
        payload["head"] = dict(payload["head"])
        payload["head"]["sha"] = head_sha

    def respond(method, url, headers=None, body=None):
        clean = url.split("?", 1)[0]
        if method == "GET" and clean.endswith("/app"):
            if app_response is not None:
                return app_response
            if app_slug is None:
                return json_response(200, {"message": "not an app"})
            return json_response(200, {"slug": app_slug})
        if method == "GET" and clean.endswith("/pulls/44/reviews"):
            return json_response(200, reviews)
        if method == "GET" and clean.endswith("/pulls/44"):
            return json_response(200, payload)
        if method == "PATCH" and "/check-runs/" in clean:
            check_id = clean.rsplit("/", 1)[-1]
            return json_response(200, {"id": int(check_id)})
        if method == "POST" and "/check-runs" in clean:
            return json_response(201, {"id": 9001})
        if method == "GET" and clean.endswith("/issues/44/comments"):
            return json_response(200, [])
        if method == "POST" and clean.endswith("/issues/44/comments"):
            return json_response(
                201,
                {
                    "id": 321,
                    "html_url": "https://github.com/example-org/sur9e/pull/44"
                    "#issuecomment-321",
                },
            )
        if clean.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})
        return json_response(200, {})

    return FakeTransport([respond] * size)


def _issue_comments(transport):
    return [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?", 1)[0].endswith("/issues/44/comments")
    ]


def test_reconcile_catch_up_concludes_the_pending_check_once(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=3)]
    )
    config = replace(
        shipped_config,
        reviews=replace(shipped_config.reviews, standby_comment=True),
    )
    ctx = make_ctx(tmp_path, config, runner, transport=transport)
    _seed_pending_check(ctx, head)

    caught = prs._catch_up_checks(ctx, "example-org/sur9e")

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/4242")
    assert json.loads(patches[0].body.decode("utf-8"))["conclusion"] == "success"

    comments = _issue_comments(transport)
    assert len(comments) == 1
    text = json.loads(comments[0].body.decode("utf-8"))["body"]
    assert "head %s" % head[:7] in text
    assert "review" in text.lower()

    assert [row["verdict"] for row in caught] == ["Ship"]
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is True

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert len(_check_run_patches(transport)) == 1
    assert len(_issue_comments(transport)) == 1


def test_reconcile_catch_up_ignores_a_review_on_an_older_sha(
    tmp_path, shipped_config
):
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_posted_review(sha="sha000000000", review_id=1002)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_pending_check(ctx, "sha111111111")

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []


def test_reconcile_catch_up_ignores_a_review_without_the_marker(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_posted_review(sha=head, body="LGTM from a human")]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_pending_check(ctx, head)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []


@pytest.mark.parametrize(
    "login,patched", [("octocat", False), ("Hermes[Bot]", True)]
)
def test_reconcile_catch_up_honours_the_configured_bot_login(
    tmp_path, shipped_config, login, patched
):
    head = "sha111111111"
    config = replace(
        shipped_config,
        github=replace(shipped_config.github, bot_login="hermes[bot]"),
    )
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=3, login=login)]
    )
    ctx = make_ctx(tmp_path, config, runner, transport=transport)
    _seed_pending_check(ctx, head)

    prs._catch_up_checks(ctx, "example-org/sur9e")

    assert len(_check_run_patches(transport)) == (1 if patched else 0)


def test_reconcile_catch_up_ignores_a_human_review_when_the_app_resolves(
    tmp_path, shipped_config
):
    """An unset ``bot_login`` must never mean "any author with a marker"."""
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_posted_review(sha=head, login="some-human")],
        app_slug="hermes-app",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_pending_check(ctx, head)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []

    assert ctx.gh.bot_login() == "hermes-app[bot]"
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []


@pytest.mark.parametrize(
    "app_response",
    [
        json_response(500, {"message": "boom"}),
        json_response(200, {"message": "not an app"}),
    ],
    ids=["http-500", "no-slug"],
)
def test_reconcile_catch_up_skips_when_the_bot_identity_is_unknown(
    tmp_path, shipped_config, app_response
):
    """An unknown identity must never close a required check."""
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_posted_review(sha=head, login="some-human")],
        app_response=app_response,
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.gh.sleep = lambda _delay: None
    _seed_pending_check(ctx, head)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []

    assert ctx.gh.bot_login() is None
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_reconcile_catch_up_concludes_from_the_resolved_app_login(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=3, login="hermes-app[bot]")],
        app_slug="hermes-app",
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_pending_check(ctx, head)

    prs._catch_up_checks(ctx, "example-org/sur9e")

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    body = json.loads(patches[0].body.decode("utf-8"))
    assert body["conclusion"] == "success"


def test_reconcile_catch_up_skips_a_card_whose_run_is_still_live(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)
    head = "sha111111111"
    runner = RecorderRunner(
        {
            "show": (
                0,
                json.dumps(
                    {
                        "task": {"id": "t_created", "status": "running"},
                        "runs": [{"status": "running"}],
                    }
                ),
                "",
            )
        }
    )
    transport = catch_up_transport([_posted_review(sha=head)])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )
    _seed_pending_check(ctx, head)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []


def _round_review(
    *, sha, round_no, verdict="Ship", review_id=1001, login="hermes[bot]"
):
    body = (
        "### 🤖 Hermes review — %s\n"
        "`example-org/sur9e#44` · head `%s` · round %s · "
        "CI n/a · 0 fixes, 0 nits\n\nLooks good."
        % (verdict, str(sha)[:7], round_no)
    )
    return _posted_review(
        sha=sha,
        verdict=verdict,
        review_id=review_id,
        body=body,
        login=login,
    )


@pytest.mark.parametrize("status", ["todo", "blocked", "ready", "triage"])
def test_reconcile_catch_up_skips_a_parked_or_pending_reviewer(
    tmp_path, shipped_config, status
):
    """The reviewer has not posted yet: an earlier same-head review is stale."""
    head = "sha111111111"
    runner = StatefulKanbanRunner()
    runner.seed("t_created", status=status, assignee="reviewer")
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=1)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )
    _seed_pending_check(ctx, head, round_no=2)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_reconcile_catch_up_ignores_a_review_from_another_round(
    tmp_path, shipped_config
):
    """A body that names round 1 must never conclude the pending round 2."""
    head = "sha111111111"
    runner = RecorderRunner()
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=1)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    _seed_pending_check(ctx, head, round_no=2)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_reconcile_catch_up_ignores_a_review_body_without_a_round(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = StatefulKanbanRunner()
    runner.seed("t_created", status="done", assignee="reviewer")
    body = "### 🤖 Hermes review — Ship\n\nLooks good."
    transport = catch_up_transport(
        [_posted_review(sha=head, body=body)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )
    _seed_pending_check(ctx, head, round_no=3, check_id=4242)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_reconcile_catch_up_ignores_a_record_without_a_round(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = StatefulKanbanRunner()
    runner.seed("t_created", status="done", assignee="reviewer")
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=3)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 4242,
                "sha": head,
                "card_id": "t_created",
                "completed": False,
            },
            sort_keys=True,
        ),
    )
    ctx.state.meta_set("pr_round:sur9e!44", 3)
    ctx.state.meta_set("pr_round_sha:sur9e!44", head)

    assert prs._catch_up_checks(ctx, "example-org/sur9e") == []
    assert _check_run_patches(transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


def test_reconcile_catch_up_concludes_from_a_review_of_the_same_round(
    tmp_path, shipped_config
):
    head = "sha111111111"
    runner = StatefulKanbanRunner()
    runner.seed("t_created", status="done", assignee="reviewer")
    transport = catch_up_transport(
        [_round_review(sha=head, round_no=2)]
    )
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=head,
        status="review_requested",
    )
    _seed_pending_check(ctx, head, round_no=2, check_id=4242)

    caught = prs._catch_up_checks(ctx, "example-org/sur9e")

    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/4242")
    assert [row["verdict"] for row in caught] == ["Ship"]
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is True


def test_reconcile_catch_up_read_failure_never_raises(tmp_path, shipped_config):
    runner = RecorderRunner()
    ctx = make_ctx(
        tmp_path, shipped_config, runner, transport=failing_transport()
    )
    _seed_pending_check(ctx, "sha111111111")

    result = prs.reconcile_prs(ctx, "example-org/sur9e")

    assert isinstance(result, dict)
    assert _check_run_patches(ctx.gh.transport) == []
    record = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert record["completed"] is False


# -- due-review sweep: a live worker's card is never reassigned -----------
def _seed_due_new_head(
    ctx, *, old_sha="sha000000000", new_sha="sha111111111"
):
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha=new_sha,
        last_reviewed_sha=old_sha,
        status="debouncing",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", old_sha)
    return start


def test_due_sweep_supersedes_a_claimed_round_on_an_older_sha(
    tmp_path, shipped_config, monkeypatch
):
    """A claimed card reads ``running``; an older round is still superseded."""
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = _seed_due_new_head(ctx)
    _seed_pending_check(ctx, "sha000000000", round_no=1)
    reads = {"n": 0}

    def show_response(argv, env):
        reads["n"] += 1
        status = "running" if reads["n"] == 1 else "ready"
        return (
            0,
            json.dumps(
                {
                    "task": {"id": "t_created", "status": status},
                    "runs": (
                        [{"status": "running"}]
                        if status == "running"
                        else []
                    ),
                }
            ),
            "",
        )

    runner.responses["show"] = show_response

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("reclaim") == 1
    assert _commands(runner).count("edit") == 1
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    cancelled = _check_run_patches(transport)
    assert len(cancelled) == 1
    assert cancelled[0].url.endswith("/check-runs/4242")
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha111111111"
    assert entity.review_due_at is None

    # The replaced round is gone (ready/review, no runs): no second dispatch.
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )
    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=1)
    )

    assert results == []
    assert _commands(runner).count("reclaim") == 1
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1


def test_due_sweep_defers_while_the_card_reports_a_running_run(
    tmp_path, shipped_config, caplog
):
    """A ``status: review`` card whose run row is still live is in flight.

    This is the real transient hand-off: the worker moved the card to review
    before its run closed. ``_card_state`` must trust the run row even though
    the task's own status is not ``running``, so the sweep writes nothing and
    the armed timer dispatches the new head only once the run is gone.
    """
    caplog.set_level(logging.DEBUG)
    runner = RecorderRunner()
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = _seed_due_new_head(ctx)
    runner.responses["show"] = (
        0,
        json.dumps(
            {
                "task": {"id": "t_created", "status": "review"},
                "runs": [{"status": "running"}],
            }
        ),
        "",
    )
    ctx.state.meta_set(
        "pr_force:sur9e!44",
        json.dumps({"mode": "review", "sha": "sha111111111", "at": "x"}),
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["in_flight"]
    assert _commands(runner).count("edit") == 0
    assert _argvs(runner, "assign") == []
    assert _argvs(runner, "reclaim") == []
    assert _check_run_posts(transport) == []
    assert _check_run_patches(transport) == []
    assert ctx.state.meta_get("pr_force:sur9e!44") is not None
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"
    assert ctx.state.meta_get("pr_round_sha:sur9e!44") == "sha000000000"
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha000000000"
    assert entity.review_due_at == prs.iso(start - timedelta(minutes=1))
    assert [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "prs.card_in_flight"
    ]

    # The run finishes; the next tick reviews the new head exactly once.
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "review"}}),
        "",
    )
    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=1)
    )

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("reclaim") == 0
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    assert _check_run_patches(transport) == []
    assert ctx.state.meta_get("pr_force:sur9e!44") in (None, "")
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha111111111"
    assert entity.review_due_at is None


@pytest.mark.parametrize(
    ("card_status", "trigger"),
    [
        ("review", "reopen-review"),
        ("todo", "promote"),
        ("blocked", "unblock"),
        ("scheduled", "unblock"),
    ],
)
def test_failed_dispatch_trigger_rolls_back_and_updates_standby(
    tmp_path, shipped_config, card_status, trigger
):
    runner = StatefulKanbanRunner()
    runner.seed("t_created", status=card_status, assignee="reviewer")
    runner.fail_once(
        lambda command, argv, runner: command == trigger,
        stderr="dispatch trigger failed",
    )
    config = replace(
        shipped_config,
        reviews=replace(shipped_config.reviews, standby_comment=True),
    )
    transport = catch_up_transport([], head_sha="sha111111111")
    ctx = make_ctx(tmp_path, config, runner, transport=transport)
    start = _seed_due_new_head(ctx)
    before = ctx.state.get_entity("sur9e", "pr", 44)

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["error"]
    assert "dispatch trigger failed" in results[0]["error"]
    assert len(_argvs(runner, trigger)) == 1
    assert runner.tasks["t_created"]["status"] == card_status
    assert len(_check_run_posts(transport)) == 1
    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/9001")
    cancelled = json.loads(patches[0].body.decode("utf-8"))
    assert cancelled["status"] == "completed"
    assert cancelled["conclusion"] == "cancelled"
    check = json.loads(ctx.state.meta_get("check_run:sur9e#44"))
    assert check["sha"] == "sha111111111"
    assert check["round_no"] == (2 if card_status == "review" else 1)
    assert check["completed"] is True
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"
    assert ctx.state.meta_get("pr_round_sha:sur9e!44") == "sha000000000"
    after = ctx.state.get_entity("sur9e", "pr", 44)
    assert after.last_head_sha == before.last_head_sha
    assert after.last_reviewed_sha == before.last_reviewed_sha
    assert after.status == before.status
    assert after.review_due_at == before.review_due_at
    assert after.review_due_at == prs.iso(start - timedelta(minutes=1))

    comments = _issue_comments(transport)
    assert len(comments) == 1
    assert "queued" in json.loads(comments[0].body.decode("utf-8"))["body"]
    updates = [
        request
        for request in transport.requests
        if request.method == "PATCH"
        and request.url.endswith("/issues/comments/321")
    ]
    assert len(updates) == 1
    current_body = json.loads(updates[0].body.decode("utf-8"))["body"]
    assert "queued" not in current_body
    assert "failed" in current_body
    assert "could not be made dispatchable" in current_body
    assert "head sha1111" in current_body
    standby = json.loads(ctx.state.meta_get("standby_comment:sur9e#44"))
    assert standby["text"] == current_body


def test_due_sweep_turns_a_claimed_assign_into_an_in_flight_outcome(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG)

    class ClaimAfterStatusRunner(StatefulKanbanRunner):
        reads = 0

        def __call__(self, argv, env, timeout=None):
            result = super().__call__(argv, env, timeout=timeout)
            if self._command(argv) == "show":
                self.reads += 1
                if self.reads == 2:
                    # Return the ready snapshot, then let the dispatcher claim
                    # before the sweep can assign or edit the card.
                    assert self.claim("t_created") is True
            return result

    runner = ClaimAfterStatusRunner()
    runner.seed(
        "t_created",
        status="ready",
        assignee="reviewer",
        title="OLD TITLE",
        body="OLD BRIEF for sha000000000",
    )
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = _seed_due_new_head(ctx)
    ctx.state.meta_set(
        "pr_force:sur9e!44",
        json.dumps({"mode": "review", "sha": "sha111111111", "at": "x"}),
    )

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["in_flight"]
    assert _commands(runner).count("edit") == 0
    assert _commands(runner) == ["show", "show", "assign"]
    task = runner.tasks["t_created"]
    assert task["status"] == "running"
    assert task["claimed"] is True
    assert task["title"] == "OLD TITLE"
    assert task["body"] == task["claimed_body"] == "OLD BRIEF for sha000000000"
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"
    assert ctx.state.meta_get("pr_round_sha:sur9e!44") == "sha000000000"
    assert _check_run_posts(transport) == []
    assert _check_run_patches(transport) == []
    assert _issue_comments(transport) == []
    assert [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "prs.sweep_row_failed"
    ] == []
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha000000000"
    assert entity.status == "debouncing"
    assert entity.review_due_at == prs.iso(start - timedelta(minutes=1))
    assert ctx.state.meta_get("pr_force:sur9e!44") is not None

    # Once the card is free the same armed timer dispatches the new head once.
    runner.finish_run("t_created")
    results = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=1)
    )

    assert [row["action"] for row in results] == ["reopened"]
    assert len(_argvs(runner, "assign")) == 2
    assert len(_check_run_posts(transport)) == 1
    assert ctx.state.meta_get("pr_force:sur9e!44") in (None, "")
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha111111111"
    assert entity.review_due_at is None


def test_supersede_reclaim_refusal_means_the_worker_finished_first(
    tmp_path, shipped_config, monkeypatch, caplog
):
    """Reclaim on a live worker kills it; its only refusal means it is gone."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    runner = RecorderRunner(
        {
            "reclaim": (
                1,
                "",
                "cannot reclaim t_created (not running or unknown id)",
            ),
        }
    )
    transport = github_transport({"head_sha": "sha222222222"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = _seed_due_new_head(
        ctx, old_sha="sha111111111", new_sha="sha222222222"
    )
    _seed_pending_check(ctx, "sha111111111", round_no=1)

    reads = {"n": 0}

    def show_response(argv, env):
        reads["n"] += 1
        status = "running" if reads["n"] == 1 else "review"
        return (
            0,
            json.dumps({"task": {"id": "t_created", "status": status}}),
            "",
        )

    runner.responses["show"] = show_response

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["reopened"]
    assert _commands(runner).count("reclaim") == 1
    assert _commands(runner).count("edit") == 1
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    assert len(_check_run_patches(transport)) == 1
    assert [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "prs.sweep_row_failed"
    ] == []
    assert [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "prs.reclaim_failed"
    ]
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.review_due_at is None
    assert entity.last_reviewed_sha == "sha222222222"


def test_done_reopen_lands_after_the_dispatch_state_and_promotes(
    tmp_path, shipped_config, monkeypatch
):
    """A done card that reopens into todo is promoted only after the writes."""
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen")
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_created",
        status="done",
        assignee="reviewer",
        title="[sur9e#44] Add sync engine (round 1)",
        body="OLD BRIEF",
        reopen_status="todo",
    )
    transport = github_transport({"head_sha": "sha111111111"})
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_created",
        board="sur9e",
        last_head_sha="sha111111111",
        last_reviewed_sha="sha000000000",
        status="review_requested",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", "sha000000000")
    ctx.state.meta_set("pr_verdict_sha:sur9e!44", "sha000000000")

    results = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in results] == ["reopened"]
    assert len(_check_run_posts(transport)) == 1
    ordered = [
        command
        for command in _commands(runner)
        if command in ("edit", "assign", "reopen", "promote")
    ]
    assert ordered == ["assign", "edit", "reopen", "promote"]
    assert runner.tasks["t_created"]["status"] == "ready"
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == "sha111111111"
    assert entity.review_due_at is None


def test_incident_order_never_reclaims_or_reviews_the_new_head_twice(
    tmp_path, shipped_config, monkeypatch
):
    """Replay t_96fabb7c: done reopen -> claim -> tick -> worker review.

    The card becomes dispatchable only after its new brief, ledger and check
    exist, so the claim cannot be refused and no later tick reclaims a live
    worker for the same head.
    """
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    old_sha = "0" * 40
    new_sha = "1" * 40

    runner = StatefulKanbanRunner()
    runner.seed(
        "t_c0de0001",
        status="done",
        assignee="reviewer",
        title="[sur9e#44] Add sync engine (round 1)",
        body="OLD BRIEF for %s" % old_sha,
    )
    # The dispatcher polls the board: the instant a write makes the card
    # dispatchable it claims it (the 22:56:00 -> 22:56:03 race).
    runner.claim_on_reopen = True
    config = replace(
        shipped_config,
        reviews=replace(shipped_config.reviews, standby_comment=True),
    )
    transport = catch_up_transport([], head_sha=new_sha)
    ctx = make_ctx(tmp_path, config, runner, transport=transport)
    start = datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id="t_c0de0001",
        board="sur9e",
        last_head_sha=new_sha,
        last_reviewed_sha=old_sha,
        status="review_requested",
        review_due_at=prs.iso(start - timedelta(minutes=1)),
    )
    ctx.state.meta_set("pr_round:sur9e!44", 1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", old_sha)
    ctx.state.meta_set("pr_verdict_sha:sur9e!44", old_sha)

    first = prs.process_due_reviews(ctx, now=start)

    assert [row["action"] for row in first] == ["reopened"]
    assert _argvs(runner, "reclaim") == []
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    task = runner.tasks["t_c0de0001"]
    assert task["status"] == "running"
    assert task["claimed"] is True
    assert task["assignee"] == "reviewer"
    assert "Round 2" in task["body"]
    assert new_sha in task["body"]
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert ctx.state.meta_get("pr_round_sha:sur9e!44") == new_sha
    assert entity.last_reviewed_sha == new_sha
    assert entity.review_due_at is None
    standby = _issue_comments(transport)
    assert len(standby) == 1
    standby_body = json.loads(standby[0].body.decode("utf-8"))["body"]
    assert new_sha[:7] in standby_body
    assert "head ?" not in standby_body

    # The claimed worker already holds the new brief, never the old one.
    assert new_sha in task["claimed_body"]
    assert task["claimed_body"] == task["body"]

    # A stray due row while the run is live: the round is current, no writes.
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, review_due_at=prs.iso(start)
    )
    second = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=1)
    )

    assert [row["action"] for row in second] == ["running_current"]
    assert _argvs(runner, "reclaim") == []
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    assert _check_run_patches(transport) == []

    # The worker posts its review on the new head; its check can conclude.
    result = review_post.post_review(
        ctx,
        "sur9e",
        44,
        {
            "verdict": "Ship",
            "summary": "Looks good.",
            "round": 2,
            "head_sha": new_sha,
        },
    )
    assert result["posted"] is True
    patches = _check_run_patches(transport)
    assert len(patches) == 1
    assert json.loads(patches[0].body.decode("utf-8"))["conclusion"] == "success"

    # Another tick while it finishes posting still buys no second round.
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, review_due_at=prs.iso(start)
    )
    third = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=2)
    )

    assert [row["action"] for row in third] == ["running_current"]
    assert _argvs(runner, "reclaim") == []
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    assert len(_check_run_patches(transport)) == 1

    # Once the run finishes the same head is never dispatched again.
    runner.finish_run("t_c0de0001")
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, review_due_at=prs.iso(start)
    )
    fourth = prs.process_due_reviews(
        ctx, now=start + timedelta(minutes=3)
    )

    assert [row["action"] for row in fourth] == ["noop"]
    assert _argvs(runner, "reclaim") == []
    assert len(_argvs(runner, "assign")) == 1
    assert len(_check_run_posts(transport)) == 1
    assert len(_check_run_patches(transport)) == 1


# -- release PR check (Release Please) -------------------------------------
RELEASE_BRANCH = "release-please--branches--main--components--sur9e"
RELEASE_LOGIN = "github-actions[bot]"
RELEASE_SHA = "rel111aaa222"
RELEASE_FILES = [
    "CHANGELOG.md",
    ".release-please-manifest.json",
    "plugin.yaml",
    "pyproject.toml",
    "package.json",
]
RELEASE_RUN_TITLE = "Review not run — release PR"


def release_event(
    action="opened",
    *,
    number=130,
    repo="example-org/sur9e",
    login=RELEASE_LOGIN,
    head_repo="example-org/sur9e",
    base_repo="example-org/sur9e",
    head_ref=RELEASE_BRANCH,
    head_sha=RELEASE_SHA,
    draft=False,
):
    event = pr_event(
        action,
        number=number,
        repo=repo,
        login=login,
        draft=draft,
        title="chore(main): release 0.5.1",
        head_ref=head_ref,
        head_sha=head_sha,
    )
    event["pull_request"]["head"]["repo"] = (
        None if head_repo is None else {"full_name": head_repo}
    )
    event["pull_request"]["base"]["repo"] = {"full_name": base_repo}
    return event


def release_commit(login=RELEASE_LOGIN, *, name=None, sha="c0ffee0000aa"):
    """One commit as GET /pulls/{n}/commits returns it, in the real Release Please
    shape: a bot author, web-flow as committer, GitHub's verified signature.
    login None = null author. name = the git author name (never used by the guard).
    """
    return {
        "sha": sha,
        "author": None if login is None else {"login": login, "type": "Bot"},
        "committer": {"login": "web-flow"},
        "commit": {
            "author": {"name": login if name is None else name},
            "committer": {"name": "GitHub"},
            "verification": {"verified": True, "reason": "valid"},
        },
    }


def _signed_with(verification):
    """A real-shape release commit whose commit.verification is replaced."""
    commit = release_commit()
    commit["commit"]["verification"] = verification
    return commit


def _unverified_without_field():
    """A real-shape release commit with commit.verification removed entirely."""
    commit = release_commit()
    del commit["commit"]["verification"]
    return commit


def release_transport(
    *,
    files=None,
    files_status=200,
    files_body=None,
    commits=None,
    commits_status=200,
    runs=None,
    runs_status=200,
    size=60,
):
    """GitHub stub for the release path: PR files, commits, per-head runs, check POSTs."""
    entries = [
        {"filename": name} for name in (RELEASE_FILES if files is None else files)
    ]
    runs_by_sha = dict(runs or {})

    def respond(method, url, headers=None, body=None):
        path = url.split("?", 1)[0]
        if method == "GET" and path.endswith("/files"):
            if files_status != 200:
                return json_response(files_status, {"message": "boom"})
            return json_response(
                200, entries if files_body is None else files_body
            )
        if method == "GET" and path.endswith("/commits"):
            if commits_status != 200:
                return json_response(commits_status, {"message": "boom"})
            return json_response(
                200, [release_commit()] if commits is None else commits
            )
        if method == "GET" and "/commits/" in path and path.endswith("/check-runs"):
            if runs_status != 200:
                return json_response(runs_status, {"message": "boom"})
            sha = path.split("/commits/", 1)[1].split("/", 1)[0]
            return json_response(200, {"check_runs": runs_by_sha.get(sha, [])})
        if method == "POST" and path.endswith("/check-runs"):
            return json_response(201, {"id": 9001})
        return json_response(200, {})

    return FakeTransport([respond] * size)


def _release_posts(transport):
    return [json.loads(request.body) for request in _check_run_posts(transport)]


def _events(caplog):
    return [getattr(record, "event", None) for record in caplog.records]


def _refused_guards(caplog):
    return [
        record.guard
        for record in caplog.records
        if getattr(record, "event", None) == "prs.release_check_refused"
    ]


def _release_ctx(tmp_path, config, transport):
    runner = RecorderRunner()
    ctx = make_ctx(tmp_path, config, runner, transport=transport)
    return ctx, runner


def test_release_bot_pr_on_release_files_gets_the_neutral_check(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport()
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event("opened"))

    posts = _release_posts(transport)
    assert len(posts) == 1
    assert posts[0]["name"] == "Hermes review"
    assert posts[0]["head_sha"] == RELEASE_SHA
    assert posts[0]["status"] == "completed"
    assert posts[0]["conclusion"] == "neutral"
    assert posts[0]["output"]["title"] == RELEASE_RUN_TITLE
    assert _check_run_posts(transport)[0].url.endswith(
        "/repos/example-org/sur9e/check-runs"
    )
    # The file list is read from the API, once.
    files_reads = [
        r for r in transport.requests if r.url.split("?", 1)[0].endswith("/files")
    ]
    assert len(files_reads) == 1
    # The commit list is read from the API, once; every commit is the bot's.
    commit_reads = [
        r for r in transport.requests if r.url.split("?", 1)[0].endswith("/commits")
    ]
    assert len(commit_reads) == 1
    # No card, no round, no timer.
    assert _commands(runner) == []
    assert ctx.state.get_entity("sur9e", "pr", 130) is None
    assert "prs.release_check_posted" in _events(caplog)
    assert _refused_guards(caplog) == []


@pytest.mark.parametrize(
    "head_repo",
    ["forker/sur9e", None],
    ids=["fork_head", "head_repo_null_deleted_fork"],
)
def test_fork_or_unknown_head_repo_gets_no_check(
    tmp_path, shipped_config, caplog, head_repo
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport()
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event(head_repo=head_repo))

    assert transport.requests == []
    assert _refused_guards(caplog) == ["head_repo"]
    assert _commands(runner) == []


@pytest.mark.parametrize(
    "login", ["octocat", "dependabot[bot]", "release-please[bot]"]
)
def test_wrong_author_gets_no_check(tmp_path, shipped_config, caplog, login):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport()
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event(login=login))

    assert transport.requests == []
    assert _refused_guards(caplog) == ["author"]
    assert _commands(runner) == []


def test_configured_release_login_is_accepted(tmp_path, shipped_config):
    config = replace(
        shipped_config,
        prs=replace(shipped_config.prs, release_logins=("release-bot[bot]",)),
    )
    transport = release_transport(
        commits=[release_commit(login="release-bot[bot]")]
    )
    ctx, _runner = _release_ctx(tmp_path, config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx, release_event(login="release-bot[bot]")
        )

    assert len(_release_posts(transport)) == 1


def test_non_allowlisted_file_gets_no_check(tmp_path, shipped_config, caplog):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(files=RELEASE_FILES + ["mockreview/service.py"])
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]
    assert _commands(runner) == []


def test_rename_from_a_non_release_file_gets_no_check(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    entries = [
        {"filename": "CHANGELOG.md", "previous_filename": "mockreview/service.py"}
    ]
    transport = release_transport(files_body=entries)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"files_status": 404},
        {"files_body": {"message": "not a list"}},
        {"files_body": [{"status": "modified"}]},
        {"files_body": []},
    ],
    ids=["unreadable", "not_a_list", "entry_without_filename", "no_files"],
)
def test_unreadable_or_empty_file_list_fails_closed(
    tmp_path, shipped_config, caplog, kwargs
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(**kwargs)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]


def test_empty_release_allowlist_refuses_every_release_pr(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    config = replace(
        shipped_config,
        prs=replace(shipped_config.prs, release_files=()),
    )
    transport = release_transport()
    ctx, _runner = _release_ctx(tmp_path, config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]


def test_existing_hermes_review_run_on_the_head_gets_no_second_check(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    existing = {
        "id": 77,
        "name": "Hermes review",
        "status": "completed",
        "conclusion": "success",
    }
    transport = release_transport(runs={RELEASE_SHA: [existing]})
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["existing_run"]


def test_unreadable_check_runs_fail_closed(tmp_path, shipped_config, caplog):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(runs_status=404)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["existing_run"]


def test_human_commit_on_the_release_branch_gets_no_check(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(
        commits=[release_commit("octocat", sha="human000aaaa")]
    )
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["commit_author"]
    assert _commands(runner) == []


def test_mixed_commits_with_one_human_get_no_check(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(
        commits=[
            release_commit(),
            release_commit("octocat", sha="human000aaaa"),
            release_commit(),
        ]
    )
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["commit_author"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"commits_status": 404},
        {"commits": []},
        {"commits": {"message": "not a list"}},
    ],
    ids=["unreadable", "no_commits", "not_a_list"],
)
def test_unreadable_or_empty_commit_list_fails_closed(
    tmp_path, shipped_config, caplog, kwargs
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(**kwargs)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["commit_author"]


def test_commit_list_at_the_cap_may_be_truncated_and_fails_closed(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    commits = [release_commit(sha="%012d" % index) for index in range(250)]
    transport = release_transport(commits=commits)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["commit_author"]


@pytest.mark.parametrize(
    "commit,allowed",
    [
        (release_commit(), True),
        (release_commit("GitHub-Actions[bot]"), True),
        ({**release_commit(), "committer": {"login": "WEB-FLOW"}}, True),
        (release_commit(None, name="github-actions[bot]"), False),
        ({**release_commit(), "committer": {"login": "octocat"}}, False),
        (release_commit(None, name="octocat"), False),
        ({**release_commit(), "committer": None}, False),
        ({**release_commit(), "committer": {}}, False),
        (_signed_with({"verified": False, "reason": "unsigned"}), False),
        (_unverified_without_field(), False),
        (_signed_with(None), False),
        (_signed_with({"verified": "true", "reason": "valid"}), False),
        ({"sha": "f00ba4", "author": {}, "commit": {}}, False),
        ({"sha": "f00ba4", "author": "octocat"}, False),
        ("not-a-commit", False),
    ],
    ids=[
        "real_shape",
        "login_is_case_insensitive",
        "committer_login_is_case_insensitive",
        "null_author_is_refused",
        "human_committer_is_refused",
        "null_author_with_human_name",
        "null_committer_is_refused",
        "committer_without_login_is_refused",
        "unverified_is_refused",
        "missing_verification_is_refused",
        "null_verification_is_refused",
        "verified_string_is_refused",
        "author_without_login",
        "author_not_an_object",
        "entry_not_an_object",
    ],
)
def test_commit_author_rules(tmp_path, shipped_config, caplog, commit, allowed):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(commits=[commit])
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    if allowed:
        assert len(_release_posts(transport)) == 1
        assert _refused_guards(caplog) == []
    else:
        assert _release_posts(transport) == []
        assert _refused_guards(caplog) == ["commit_author"]


@pytest.mark.parametrize(
    "commit,detail",
    [
        (release_commit(None, name="github-actions[bot]"), "author is null"),
        (
            {**release_commit(), "committer": {"login": "octocat"}},
            "committer 'octocat' is not a release committer",
        ),
        ({**release_commit(), "committer": None}, "committer is null"),
        (
            _signed_with({"verified": False, "reason": "unsigned"}),
            "is not verified (reason: unsigned)",
        ),
        (_unverified_without_field(), "has no verification"),
    ],
    ids=[
        "null_author",
        "human_committer",
        "null_committer",
        "unverified",
        "missing_verification",
    ],
)
def test_commit_refusal_detail_names_the_failing_field(
    tmp_path, shipped_config, caplog, commit, detail
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(commits=[commit])
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["commit_author"]
    messages = [
        record.getMessage()
        for record in caplog.records
        if getattr(record, "event", None) == "prs.release_check_refused"
    ]
    assert len(messages) == 1
    assert "commit c0ffee0000aa " + detail in messages[0]


def test_nested_init_file_is_not_a_release_file(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    files = RELEASE_FILES[:4] + ["pkg/sub/__init__.py"]
    transport = release_transport(files=files)
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]


MOCK_REVIEW_REPO = "example-org/hermes-mock-review"


def _mock_review_extra_config(shipped_config):
    repos = dict(shipped_config.repos)
    repos["hermes-mock-review"] = replace(
        repos["hermes-mock-review"], release_files=("mockreview/__init__.py",)
    )
    return replace(shipped_config, repos=repos)


def test_repo_extra_release_file_gets_the_check_on_its_own_repo(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(files=["mockreview/__init__.py"])
    ctx, _runner = _release_ctx(
        tmp_path, _mock_review_extra_config(shipped_config), transport
    )

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx,
            release_event(
                repo=MOCK_REVIEW_REPO,
                head_repo=MOCK_REVIEW_REPO,
                base_repo=MOCK_REVIEW_REPO,
            ),
        )

    assert len(_release_posts(transport)) == 1
    assert _refused_guards(caplog) == []


def test_repo_extra_release_file_is_refused_on_a_repo_without_it(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.DEBUG, logger="tests.prs")
    transport = release_transport(files=["mockreview/__init__.py"])
    ctx, _runner = _release_ctx(
        tmp_path, _mock_review_extra_config(shipped_config), transport
    )

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == ["files"]


def test_release_refusal_is_logged_at_debug_not_info(
    tmp_path, shipped_config, caplog
):
    caplog.set_level(logging.INFO, logger="tests.prs")
    transport = release_transport(files=RELEASE_FILES + ["mockreview/service.py"])
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event())

    assert _release_posts(transport) == []
    assert _refused_guards(caplog) == []


def test_regenerated_head_gets_a_new_check_on_the_new_sha(
    tmp_path, shipped_config
):
    transport = release_transport()
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event("opened", head_sha="old000aaa111"))
    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(
            ctx, release_event("synchronize", head_sha="new222bbb333")
        )

    posts = _release_posts(transport)
    assert [post["head_sha"] for post in posts] == ["old000aaa111", "new222bbb333"]
    assert _commands(runner) == []


def test_redelivered_event_for_the_same_head_posts_once(
    tmp_path, shipped_config
):
    transport = release_transport()
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    for _ in range(2):
        with pytest.raises(router.SkipEvent):
            prs.handle_pull_request(ctx, release_event("opened"))

    assert len(_release_posts(transport)) == 1


def test_draft_release_pr_waits_for_ready_for_review(tmp_path, shipped_config):
    transport = release_transport()
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event("opened", draft=True))
    assert transport.requests == []

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event("ready_for_review"))
    assert len(_release_posts(transport)) == 1


def test_closed_release_pr_publishes_nothing(tmp_path, shipped_config):
    transport = release_transport()
    ctx, _runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent):
        prs.handle_pull_request(ctx, release_event("closed"))

    assert transport.requests == []


def test_release_bot_on_an_ordinary_branch_is_still_a_skipped_bot(
    tmp_path, shipped_config
):
    transport = release_transport()
    ctx, runner = _release_ctx(tmp_path, shipped_config, transport)

    with pytest.raises(router.SkipEvent, match="is a bot"):
        prs.handle_pull_request(
            ctx,
            pr_event("opened", login=RELEASE_LOGIN, head_ref="feat/ordinary"),
        )

    assert transport.requests == []
    assert _commands(runner) == []


@pytest.mark.parametrize(
    "filename,allowed",
    [
        ("CHANGELOG.md", True),
        (".release-please-manifest.json", True),
        ("plugin.yaml", True),
        ("pyproject.toml", True),
        ("__init__.py", True),
        ("gh_kanban_sync/__init__.py", True),
        ("a/b/__init__.py", True),
        ("docs/CHANGELOG.md", False),
        ("plugin.yaml.bak", False),
        ("mockreview/service.py", False),
        ("gh_kanban_sync/__init__.py.orig", False),
        ("my__init__.py", False),
    ],
)
def test_release_file_allowlist_matches_by_path(filename, allowed):
    patterns = (
        "CHANGELOG.md",
        ".release-please-manifest.json",
        "plugin.yaml",
        "pyproject.toml",
        "**/__init__.py",
    )
    assert prs._release_file_allowed(filename, patterns) is allowed
