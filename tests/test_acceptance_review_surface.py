"""End-to-end acceptance for the PR review surface.

These tests drive the real handlers through the router (and the review-post
path directly) with the shared fake transport and recorder runner. They assert
only observable effects: HTTP requests, `hermes kanban` argv and state rows.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from gh_kanban_sync import checkruns, commands, prs, review_post, router
from gh_kanban_sync.config import RepoConfig
from gh_kanban_sync.context import Context
from gh_kanban_sync.gh import GitHub
from gh_kanban_sync.kanban import KanbanAdapter
from gh_kanban_sync.state import State
from tests.fakes import FakeAuth, FakeTransport, RecorderRunner, json_response

REPO = "widgets"
FULL = "example-org/widgets"
NUMBER = 44
SHA_A = "a1b2c3d4e5f6" + "0" * 28
SHA_B = "b1c2d3e4f5a6" + "0" * 28
SHA_C = "c1d2e3f4a5b6" + "0" * 28
MARKER = "<!-- hermes-review:standby -->"


def _config(shipped_config):
    repos = dict(shipped_config.repos)
    repos[REPO] = RepoConfig(board=REPO)
    reviews = replace(shipped_config.reviews, standby_comment=True)
    return replace(shipped_config, repos=repos, reviews=reviews)


def _pr_payload(
    *,
    number=NUMBER,
    head_sha=SHA_A,
    title="Add widgets",
    body="Does things",
    state="open",
    merged=False,
    draft=False,
):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "draft": draft,
        "merged": merged,
        "updated_at": "2026-11-06T12:00:00Z",
        "user": {"login": "octocat", "type": "User"},
        "head": {"sha": head_sha, "ref": "feat/widgets"},
        "base": {"sha": "def456abc123", "ref": "main"},
    }


def pr_event(action, *, number=NUMBER, head_sha=SHA_A, **overrides):
    return {
        "action": action,
        "number": number,
        "pull_request": _pr_payload(
            number=number, head_sha=head_sha, **overrides
        ),
        "repository": {"name": REPO, "full_name": FULL},
    }


def comment_event(body, *, number=NUMBER, comment_id=555, association="MEMBER"):
    return {
        "action": "created",
        "issue": {
            "number": number,
            "title": "Add widgets",
            "pull_request": {"url": "https://api.github.com/pulls/%s" % number},
        },
        "comment": {
            "id": comment_id,
            "body": body,
            "user": {"login": "alice", "type": "User"},
            "author_association": association,
        },
        "repository": {"name": REPO, "full_name": FULL},
    }


class _FakeGitHub:
    def __init__(self):
        self.head_sha = SHA_A
        self.pr_state = "open"
        self.pr_merged = False
        self.check_runs = []
        self.next_check_id = 7001
        self.comments = []
        self.next_comment_id = 900
        self.reviews = []

    def _path(self, url):
        return urlsplit(url).path

    def _run(self, check_id):
        for run in self.check_runs:
            if int(run.get("id", 0)) == int(check_id):
                return run
        return None

    def __call__(self, method, url, headers=None, body=None):
        path = self._path(url)
        payload = json.loads(body.decode("utf-8")) if body else {}

        if "/pulls/" in path and path.endswith("/reviews"):
            if method == "POST":
                review = {
                    "id": 8000 + len(self.reviews),
                    "body": payload.get("body"),
                    "html_url": "https://github.com/%s/pull/%s#review-%s"
                    % (FULL, NUMBER, 8000 + len(self.reviews)),
                }
                self.reviews.append(review)
                return json_response(201, dict(review))
            return json_response(200, list(self.reviews))

        if "/pulls/" in path:
            data = _pr_payload(
                number=int(path.split("/pulls/", 1)[1].split("/", 1)[0]),
                head_sha=self.head_sha,
                state=self.pr_state,
                merged=self.pr_merged,
            )
            return json_response(200, data)

        if method == "POST" and path.endswith("/check-runs"):
            run = {
                "id": self.next_check_id,
                "name": checkruns.CHECK_NAME,
                "head_sha": payload.get("head_sha"),
                "status": payload.get("status"),
                "conclusion": payload.get("conclusion"),
                "output": payload.get("output") or {},
            }
            self.next_check_id += 1
            self.check_runs.append(run)
            return json_response(201, {"id": run["id"]})

        if method == "PATCH" and "/check-runs/" in path:
            check_id = int(path.rsplit("/", 1)[-1])
            run = self._run(check_id)
            if run is not None:
                run["status"] = payload.get("status") or run.get("status")
                run["conclusion"] = payload.get("conclusion")
                run["output"] = payload.get("output") or {}
            return json_response(200, {"id": check_id})

        if method == "GET" and "/commits/" in path and path.endswith(
            "/check-runs"
        ):
            sha = path.split("/commits/", 1)[1].split("/", 1)[0]
            runs = [
                dict(run)
                for run in self.check_runs
                if run.get("head_sha") == sha
            ]
            query = parse_qs(urlsplit(url).query)
            if query.get("filter", ["latest"])[0] != "all":
                latest = {}
                for run in runs:
                    name = run.get("name")
                    if name not in latest or int(run.get("id") or 0) > int(
                        latest[name].get("id") or 0
                    ):
                        latest[name] = run
                runs = list(latest.values())
            return json_response(200, {"check_runs": runs})

        if method == "GET" and path.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})

        if method == "POST" and path.endswith("/reactions"):
            return json_response(201, {"id": 1})

        if method == "PATCH" and "/issues/comments/" in path:
            comment_id = int(path.rsplit("/", 1)[-1])
            for comment in self.comments:
                if int(comment["id"]) == comment_id:
                    comment["body"] = payload.get("body")
                    comment["updated_at"] = "2026-11-06T12:05:00Z"
                    return json_response(200, dict(comment))
            return json_response(404, {})

        if "/issues/" in path and path.endswith("/comments"):
            if method == "POST":
                comment = {
                    "id": self.next_comment_id,
                    "body": payload.get("body"),
                    "html_url": "https://github.com/%s/pull/%s#issuecomment-%s"
                    % (FULL, NUMBER, self.next_comment_id),
                    "created_at": "2026-11-06T12:00:00Z",
                    "updated_at": "2026-11-06T12:00:00Z",
                }
                self.next_comment_id += 1
                self.comments.append(comment)
                return json_response(201, dict(comment))
            return json_response(
                200, [dict(comment) for comment in self.comments]
            )

        return json_response(200, {})


@pytest.fixture(autouse=True)
def _hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))


def _make_ctx(tmp_path, shipped_config, runner, transport):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    store = State(state_dir / "state.db")
    store.migrate()

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    adapter = KanbanAdapter(
        home,
        runner=runner,
        dry_run=False,
        state_dir=state_dir,
        tmp_dir=state_dir / "tmp",
    )

    config = _config(shipped_config)
    cfg = replace(
        config,
        dry_run=False,
        state_dir_override=str(state_dir),
        github=replace(config.github, app_id=1),
    )
    gh = GitHub(
        cfg,
        FakeAuth(),
        transport=transport,
        installation_id=42,
    )
    ctx = Context(
        config=cfg,
        state=store,
        kanban=adapter,
        notify_fn=lambda *a, **k: None,
        gh=gh,
        dry_run=False,
        logger=logging.getLogger("tests.acceptance"),
    )
    gh.bind_context(ctx)
    return ctx


def _harness(tmp_path, shipped_config):
    runner = RecorderRunner()
    runner.responses["create"] = (
        0,
        json.dumps({"id": "t_c0de0001"}),
        "",
    )
    github = _FakeGitHub()
    transport = FakeTransport([github] * 400)
    ctx = _make_ctx(tmp_path, shipped_config, runner, transport)
    return ctx, runner, transport, github


def _request_json(request):
    return json.loads(request.body.decode("utf-8"))


def _check_posts(transport):
    return [
        request
        for request in transport.requests
        if request.method == "POST"
        and urlsplit(request.url).path.endswith("/check-runs")
    ]


def _check_patches(transport):
    return [
        request
        for request in transport.requests
        if request.method == "PATCH"
        and "/check-runs/" in urlsplit(request.url).path
    ]


def _comment_posts(transport):
    return [
        request
        for request in transport.requests
        if request.method == "POST"
        and "/issues/" in urlsplit(request.url).path
        and urlsplit(request.url).path.endswith("/comments")
    ]


def _comment_patches(transport):
    return [
        request
        for request in transport.requests
        if request.method == "PATCH"
        and "/issues/comments/" in urlsplit(request.url).path
    ]


def _argvs(runner, command):
    return [call["argv"] for call in runner.calls if call["command"] == command]


def _first_argv(runner, command):
    return _argvs(runner, command)[0]


def _round(ctx):
    return int(ctx.state.meta_get("pr_round:%s!%s" % (REPO, NUMBER), 1))


def _show_statuses(*statuses):
    pending = list(statuses)

    def respond(argv, env):
        status = pending.pop(0) if len(pending) > 1 else pending[0]
        return (
            0,
            json.dumps(
                {
                    "task": {"id": "t_created", "status": status},
                    "parents": [],
                }
            ),
            "",
        )

    return respond


def _report(verdict="Ship with nits", head_sha=SHA_A, round_no=1):
    return {
        "repo": REPO,
        "number": NUMBER,
        "head_sha": head_sha,
        "round": round_no,
        "verdict": verdict,
        "summary": "Looks good.",
    }


def _register():
    prs.register_handlers()
    commands.register_handlers()


def test_open_dispatches_round_one_check_and_one_standby_comment(
    tmp_path, shipped_config
):
    ctx, runner, transport, _github = _harness(tmp_path, shipped_config)

    prs.handle_pull_request(ctx, pr_event("opened"))

    creates = _argvs(runner, "create")
    assert len(creates) == 1
    create = creates[0]
    assert create[create.index("--idempotency-key") + 1] == (
        "gh:%s!%s" % (REPO, NUMBER)
    )
    assert create[create.index("create") + 1] == (
        "Review PR #%s — Add widgets" % NUMBER
    )

    posts = _check_posts(transport)
    assert len(posts) == 1
    body = _request_json(posts[0])
    assert body["head_sha"] == SHA_A
    assert body["status"] == "in_progress"
    assert body["output"]["title"] == "Review queued · round 1"

    comments = _comment_posts(transport)
    assert len(comments) == 1
    text = _request_json(comments[0])["body"]
    assert MARKER in text
    assert SHA_A[:7] in text
    assert "round 1" in text

    assert _round(ctx) == 1
    assert ctx.state.get_entity(REPO, "pr", NUMBER).card_id == "t_c0de0001"


def test_posted_verdict_completes_the_check_and_edits_the_same_comment(
    tmp_path, shipped_config
):
    ctx, _runner, transport, github = _harness(tmp_path, shipped_config)
    prs.handle_pull_request(ctx, pr_event("opened"))
    comment_id = github.comments[0]["id"]

    result = review_post.post_review(ctx, REPO, NUMBER, _report())

    assert result["posted"] is True
    patches = _check_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/7001")
    payload = _request_json(patches[0])
    assert payload["status"] == "completed"
    assert payload["conclusion"] == "success"
    assert payload["output"]["title"] == "Finished · ship with nits"

    edits = _comment_patches(transport)
    assert len(edits) == 1
    assert edits[0].url.endswith("/issues/comments/%s" % comment_id)
    text = _request_json(edits[0])["body"]
    assert "ship with nits" in text
    assert len(_comment_posts(transport)) == 1
    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.last_reviewed_sha == SHA_A
    assert ctx.state.meta_get("pr_verdict_sha:%s!%s" % (REPO, NUMBER)) == SHA_A


def test_push_while_round_is_running_supersedes_it_once_and_dispatches_one_followup(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref,reclaim")
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    start = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    assert _round(ctx) == 1
    assert len(_check_posts(transport)) == 1
    runner.responses["show"] = _show_statuses("running", "running", "ready")

    clock[0] = start + timedelta(seconds=5)
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    assert _check_patches(transport) == []
    assert _argvs(runner, "reclaim") == []
    assert ctx.state.get_entity(REPO, "pr", NUMBER).status == "superseded"

    results = prs.process_due_reviews(
        ctx,
        now=clock[0]
        + timedelta(seconds=ctx.config.reviews.coalesce_seconds + 1),
    )
    assert [row["action"] for row in results] == ["reopened"]

    patches = _check_patches(transport)
    assert len(patches) == 1
    assert patches[0].url.endswith("/check-runs/7001")
    cancelled = _request_json(patches[0])
    assert cancelled["conclusion"] == "cancelled"
    assert cancelled["output"]["title"] == "Review cancelled"

    assert len(_argvs(runner, "reclaim")) == 1
    reclaim = _first_argv(runner, "reclaim")
    assert reclaim[:6] == [
        "hermes",
        "kanban",
        "--board",
        REPO,
        "reclaim",
        "t_c0de0001",
    ]

    posts = _check_posts(transport)
    assert len(posts) == 2
    assert _request_json(posts[-1])["head_sha"] == SHA_B
    assert _request_json(posts[-1])["status"] == "in_progress"

    edits = _argvs(runner, "edit")
    assert len(edits) == 1
    title = edits[0][edits[0].index("--title") + 1]
    assert "(round 1)" in title
    assert _round(ctx) == 1
    assert len(_argvs(runner, "create")) == 1

    assert len(_comment_posts(transport)) == 1
    comment_edits = _comment_patches(transport)
    assert len(comment_edits) == 1
    text = _request_json(comment_edits[0])["body"]
    assert SHA_B[:7] in text


def test_full_review_command_forces_a_round_on_an_already_reviewed_head(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setenv("GH_SYNC_CAPABILITIES", "reopen,link-ref")
    ctx, runner, transport, _github = _harness(tmp_path, shipped_config)
    _register()

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    review_post.post_review(ctx, REPO, NUMBER, _report())
    assert len(_check_posts(transport)) == 1
    assert _round(ctx) == 1

    runner.responses["show"] = _show_statuses("done", "done", "ready")
    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review full review"),
        "d-full-review",
    )

    assert outcome.status == "handled"
    assert len(_check_posts(transport)) == 2
    assert _request_json(_check_posts(transport)[-1])["head_sha"] == SHA_A
    assert len(_argvs(runner, "edit")) == 1
    assert len(_argvs(runner, "reopen")) == 1
    assert _round(ctx) == 2
    assert "(round 2)" in _first_argv(runner, "edit")[
        _first_argv(runner, "edit").index("--title") + 1
    ]

    before_posts = len(_check_posts(transport))
    before_edits = len(_argvs(runner, "edit"))
    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review review"),
        "d-plain-review",
    )

    assert outcome.status == "handled"
    assert len(_check_posts(transport)) == before_posts
    assert len(_argvs(runner, "edit")) == before_edits
    text = _request_json(_comment_patches(transport)[-1])["body"]
    assert "already reviewed" in text


def test_pause_suppresses_automatic_round_and_resume_arms_exactly_one(
    tmp_path, shipped_config, monkeypatch
):
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    _register()
    runner.responses["show"] = _show_statuses("ready")

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    assert len(_check_posts(transport)) == 1

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review pause"),
        "d-pause",
    )
    assert outcome.status == "handled"
    patches = _check_patches(transport)
    assert len(patches) == 1
    paused = _request_json(patches[0])
    assert paused["conclusion"] == "neutral"
    assert paused["output"]["title"] == "Review paused"

    github.head_sha = SHA_B
    posts_before_sync = len(_check_posts(transport))
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))

    posts_after_pause = _check_posts(transport)[posts_before_sync:]
    assert all(
        _request_json(post).get("status") != "in_progress"
        for post in posts_after_pause
    )
    assert len(posts_after_pause) == 1
    assert _request_json(posts_after_pause[-1])["output"]["title"] == (
        "Review paused"
    )
    assert _argvs(runner, "edit") == []

    clock = [datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])
    ctx.state.upsert_entity(
        REPO,
        "pr",
        NUMBER,
        review_due_at=prs.iso(clock[0] - timedelta(seconds=1)),
        status="paused",
        last_head_sha=SHA_B,
    )
    paused_sweep = prs.process_due_reviews(ctx, now=clock[0])
    assert [row["action"] for row in paused_sweep] == ["paused"]
    assert len(_check_posts(transport)) == 2
    assert _argvs(runner, "edit") == []

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review resume"),
        "d-resume",
    )
    assert outcome.status == "handled"
    posts = _check_posts(transport)
    assert len(posts) == 3
    resumed = _request_json(posts[-1])
    assert resumed["status"] == "in_progress"
    assert resumed["head_sha"] == SHA_B
    assert len(_argvs(runner, "edit")) == 1
    edit = _first_argv(runner, "edit")
    assert SHA_B in edit[edit.index("--body") + 1]


def test_resume_after_pausing_the_same_head_starts_exactly_one_review(
    tmp_path, shipped_config, monkeypatch
):
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)
    _register()
    runner.responses["show"] = _show_statuses("ready")

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    start = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(prs, "utcnow", lambda: clock[0])
    github.head_sha = SHA_B
    prs.handle_pull_request(ctx, pr_event("synchronize", head_sha=SHA_B))
    prs.process_due_reviews(
        ctx,
        now=clock[0]
        + timedelta(seconds=ctx.config.reviews.coalesce_seconds + 1),
    )
    assert len(_check_posts(transport)) == 2
    assert len(_argvs(runner, "edit")) == 1
    assert ctx.state.get_entity(REPO, "pr", NUMBER).last_reviewed_sha == SHA_B

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review pause"),
        "d-pause-same-head",
    )
    assert outcome.status == "handled"
    assert len(_check_patches(transport)) == 1

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@hermes-review resume"),
        "d-resume-same-head",
    )

    assert outcome.status == "handled"
    posts = _check_posts(transport)
    assert len(posts) == 3
    resumed = _request_json(posts[-1])
    assert resumed["status"] == "in_progress"
    assert resumed["head_sha"] == SHA_B
    assert len(_argvs(runner, "edit")) == 2
    assert _round(ctx) == 1
    assert prs.paused(ctx, REPO, NUMBER) is False


def test_merged_pr_concludes_every_in_flight_run_on_the_head(
    tmp_path, shipped_config
):
    ctx, runner, transport, github = _harness(tmp_path, shipped_config)

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    checkruns.start(ctx, REPO, NUMBER, SHA_A, 2, card_id="t_c0de0001")
    assert len(github.check_runs) == 2
    runner.responses["show"] = _show_statuses("running")

    prs.handle_pull_request(
        ctx,
        pr_event("closed", head_sha=SHA_A, state="closed", merged=True),
    )

    assert _argvs(runner, "complete")
    assert _argvs(runner, "archive") == []
    runs = github.check_runs
    assert len(runs) == 2
    assert all(run["status"] == "completed" for run in runs)
    assert all(run["conclusion"] == "neutral" for run in runs)
    assert all(
        run["output"]["title"] == "Review not run — PR merged" for run in runs
    )


def test_merged_pr_completes_the_card_and_concludes_an_in_flight_check(
    tmp_path, shipped_config
):
    ctx, runner, transport, _github = _harness(tmp_path, shipped_config)

    prs.handle_pull_request(ctx, pr_event("opened", head_sha=SHA_A))
    assert len(_check_posts(transport)) == 1
    runner.responses["show"] = _show_statuses("running")

    prs.handle_pull_request(
        ctx,
        pr_event("closed", head_sha=SHA_A, state="closed", merged=True),
    )

    assert len(_argvs(runner, "complete")) == 1
    assert _argvs(runner, "archive") == []
    patches = _check_patches(transport)
    assert len(patches) == 1
    merged = _request_json(patches[0])
    assert merged["conclusion"] == "neutral"
    assert merged["output"]["title"] == "Review not run — PR merged"

    entity = ctx.state.get_entity(REPO, "pr", NUMBER)
    assert entity.status == "merged"
    assert entity.review_due_at is None
