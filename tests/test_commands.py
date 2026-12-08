from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from gh_kanban_sync import (
    checkruns,
    commands,
    plugins,
    pr_comment,
    prs,
    render_review,
    router,
)
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_prs import (
    _commands,
    make_ctx,
    pr_event,
)

SHA = "abc123def456"
SHA_NEW = "def456abc123"
MARKER = pr_comment.MARKER


@pytest.fixture(autouse=True)
def _hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))


def _config(shipped_config, *, standby=True, commands_enabled=None):
    reviews = SimpleNamespace(
        coalesce_seconds=shipped_config.reviews.coalesce_seconds,
        standby_comment=standby,
        # The install's own handle lives in config, so the tests prove the
        # config-driven path rather than a literal baked into the module.
        commands_mentions=("@acme-review",),
    )
    if commands_enabled is not None:
        reviews.commands = commands_enabled
    return replace(shipped_config, reviews=reviews)


def _state(**overrides):
    state = {
        "head": SHA,
        "pr": None,
        "check_runs": [],
        "reviews": [],
        "comments": [],
        "next_check_id": 9001,
        "next_comment_id": 900,
        "reaction_status": 201,
    }
    state.update(overrides)
    return state


def _path(url):
    return urlsplit(url).path


def github_responder(state):
    def respond(method, url, headers=None, body=None):
        path = _path(url)
        payload = json.loads(body.decode("utf-8")) if body else None

        if "/pulls/" in path and path.endswith("/reviews"):
            return json_response(200, state["reviews"])
        if "/pulls/" in path:
            data = dict(
                state["pr"]
                or pr_event(head_sha=state["head"])["pull_request"]
            )
            head = dict(data.get("head") or {})
            head["sha"] = state["head"]
            data["head"] = head
            return json_response(200, data)

        if method == "POST" and path.endswith("/check-runs"):
            run = {
                "id": state["next_check_id"],
                "name": checkruns.CHECK_NAME,
                "status": (payload or {}).get("status"),
                "conclusion": (payload or {}).get("conclusion"),
                "output": (payload or {}).get("output") or {},
            }
            state["next_check_id"] += 1
            state["check_runs"].insert(0, run)
            return json_response(201, {"id": run["id"]})
        if method == "PATCH" and "/check-runs/" in path:
            check_id = int(path.rsplit("/", 1)[-1])
            for run in state["check_runs"]:
                if int(run.get("id", 0)) == check_id:
                    run["status"] = "completed"
                    run["conclusion"] = (payload or {}).get("conclusion")
                    run["output"] = (payload or {}).get("output") or {}
            return json_response(200, {"id": check_id})
        if method == "GET" and path.endswith("/check-runs"):
            return json_response(200, {"check_runs": state["check_runs"]})
        if method == "GET" and path.endswith("/status"):
            return json_response(200, {"statuses": [], "state": "success"})

        if method == "POST" and path.endswith("/reactions"):
            if state["reaction_status"] >= 400:
                return json_response(
                    state["reaction_status"], {"message": "no"}
                )
            return json_response(201, {"id": 1})

        if method == "PATCH" and "/issues/comments/" in path:
            comment_id = int(path.rsplit("/", 1)[-1])
            for comment in state["comments"]:
                if int(comment["id"]) == comment_id:
                    comment["body"] = (payload or {}).get("body")
                    comment["updated_at"] = "2026-11-06T21:05:00Z"
                    return json_response(200, dict(comment))
            return json_response(404, {})

        if path.endswith("/comments"):
            if method == "POST":
                comment = {
                    "id": state["next_comment_id"],
                    "body": (payload or {}).get("body"),
                    "html_url": (
                        "https://github.com/example-org/sur9e/pull/44"
                        "#issuecomment-%d" % state["next_comment_id"]
                    ),
                    "updated_at": "2026-11-06T21:04:00Z",
                }
                state["next_comment_id"] += 1
                state["comments"].append(comment)
                return json_response(201, dict(comment))
            return json_response(
                200, [dict(comment) for comment in state["comments"]]
            )

        return json_response(200, {})

    return respond


def _ctx(tmp_path, shipped_config, state=None, *, config=None):
    state = state if state is not None else _state()
    runner = RecorderRunner()
    transport = FakeTransport([github_responder(state)] * 200)
    ctx = make_ctx(
        tmp_path,
        config or _config(shipped_config),
        runner,
        transport=transport,
    )
    return ctx, runner, transport, state


def _seed_entity(
    ctx,
    *,
    head=SHA,
    reviewed=None,
    card="t_created",
    status="review_requested",
    round_no=1,
    verdict_sha=None,
):
    ctx.state.upsert_entity(
        "sur9e",
        "pr",
        44,
        card_id=card,
        board="sur9e",
        last_head_sha=head,
        last_reviewed_sha=reviewed,
        status=status,
    )
    ctx.state.meta_set("pr_round:sur9e!44", round_no)
    ctx.state.meta_set("pr_round_sha:sur9e!44", head)
    if verdict_sha is not None:
        ctx.state.meta_set("pr_verdict_sha:sur9e!44", verdict_sha)


def _seed_standby(state, text="old text"):
    state["comments"].append(
        {
            "id": 900,
            "body": MARKER + "\n" + text,
            "html_url": (
                "https://github.com/example-org/sur9e/pull/44"
                "#issuecomment-900"
            ),
            "updated_at": "2026-11-06T21:00:00Z",
            "user": {"type": "Bot", "login": "example-app[bot]"},
        }
    )


def comment_event(
    body,
    *,
    action="created",
    repo="example-org/sur9e",
    number=44,
    login="alice",
    user_type="User",
    association="MEMBER",
    comment_id=555,
    pull_request=True,
):
    issue = {"number": number, "title": "Add sync engine"}
    if pull_request:
        issue["pull_request"] = {
            "url": "https://api.github.com/repos/%s/pulls/%s"
            % (repo, number)
        }
    return {
        "action": action,
        "issue": issue,
        "comment": {
            "id": comment_id,
            "body": body,
            "user": {"login": login, "type": user_type},
            "author_association": association,
        },
        "repository": {"name": repo.split("/")[-1], "full_name": repo},
    }


def _register():
    prs.register_handlers()
    commands.register_handlers()


def _body(request):
    return json.loads(request.body.decode("utf-8"))


def _writes(transport):
    return [
        request
        for request in transport.requests
        if request.method in ("POST", "PATCH", "DELETE")
    ]


def _check_posts(transport):
    return [
        request
        for request in _writes(transport)
        if request.method == "POST"
        and _path(request.url).endswith("/check-runs")
    ]


def _check_patches(transport):
    return [
        request
        for request in _writes(transport)
        if request.method == "PATCH" and "/check-runs/" in _path(request.url)
    ]


def _reactions(transport):
    return [
        request
        for request in _writes(transport)
        if request.method == "POST"
        and _path(request.url).endswith("/reactions")
    ]


def _issue_comment_writes(transport):
    return [
        request
        for request in _writes(transport)
        if "/issues/" in _path(request.url)
        and "reactions" not in _path(request.url)
    ]


def _comment_posts(transport):
    return [
        request
        for request in _writes(transport)
        if request.method == "POST"
        and _path(request.url).endswith("/comments")
    ]


# -- parser ---------------------------------------------------------------
@pytest.mark.parametrize(
    "body,verb,mention",
    [
        ("@acme-review review", "review", "@acme-review"),
        ("@hermes-review review", "review", "@hermes-review"),
        ("@hermes-review full review", "full review", "@hermes-review"),
        ("@ACME-REVIEW FULL REVIEW", "full review", "@acme-review"),
        ("@acme-review full   review", "full review", "@acme-review"),
        ("@acme-review pause", "pause", "@acme-review"),
        ("@acme-review resume", "resume", "@acme-review"),
        ("@acme-review status", "status", "@acme-review"),
        ("@acme-review review\n", "review", "@acme-review"),
        ("  @acme-review pause  ", "pause", "@acme-review"),
    ],
)
def test_parse_accepts_a_whole_command_comment(body, verb, mention):
    assert commands.parse(body, mentions=("@acme-review", "@hermes-review")) == commands.Command(
        verb=verb, mention=mention
    )


@pytest.mark.parametrize(
    "body",
    [
        None,
        42,
        ["@acme-review review"],
        "",
        "   ",
        "@acme-review",
        "@acme-review review thanks",
        "can you @acme-review review this?",
        "please review @acme-review",
        "@acme-review review\nplease",
        "can you @acme-review review this?\nthanks",
        "@acme-review merge",
        "@acme-review approve",
        "@acme-review lgtm",
        "`@acme-review review`",
        "```\n@acme-review review\n```",
        "~~~\n@acme-review review\n~~~",
        "@acme-review review\nplease `re-read`",
    ],
)
def test_parse_rejects_chatter_prose_code_and_unknown_verbs(body):
    assert commands.parse(body, mentions=("@acme-review", "@hermes-review")) is None


# -- filters --------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs",
    [
        {"login": "dependabot[bot]"},
        {"login": "release-please[bot]"},
        {"login": "someone", "user_type": "Bot"},
    ],
)
def test_bot_authors_do_nothing(tmp_path, shipped_config, kwargs):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event("@acme-review status", **kwargs)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


@pytest.mark.parametrize("association", ["CONTRIBUTOR", "NONE", "FIRST_TIME_CONTRIBUTOR"])
def test_untrusted_association_does_nothing(
    tmp_path, shipped_config, association
):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event(
        "@acme-review status", association=association
    )

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_trusted_association_acts(tmp_path, shipped_config, association):
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event(
        "@acme-review status", association=association
    )

    assert commands.handle_issue_comment(ctx, payload) is None

    reactions = _reactions(transport)
    assert len(reactions) == 1
    assert _body(reactions[0]) == {"content": "+1"}
    assert _issue_comment_writes(transport)


def test_generic_default_mention_works_with_no_configured_handles(tmp_path, shipped_config):
    """A fresh install with no commands_mentions still answers @hermes-review."""
    reviews = SimpleNamespace(
        coalesce_seconds=shipped_config.reviews.coalesce_seconds,
        standby_comment=True,
        commands_mentions=(),
    )
    config = replace(shipped_config, reviews=reviews)
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, config=config)
    payload = comment_event("@hermes-review status", association="MEMBER")

    assert commands.handle_issue_comment(ctx, payload) is None
    assert _reactions(transport), "the generic handle must still be accepted"


def test_configured_handle_leads_and_generic_default_stays_accepted(
    tmp_path, shipped_config
):
    """The install's own handle is first and the only one advertised; the
    generic default (someone else's GitHub account) is a silent fallback."""
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config)

    assert commands.mentions_for(ctx) == ("@acme-review", "@hermes-review")
    assert commands.advertised_mentions(ctx) == ("@acme-review",)

    payload = comment_event("@hermes-review status", association="MEMBER")
    assert commands.handle_issue_comment(ctx, payload) is None
    assert _reactions(transport), "the generic handle must still be accepted"


def test_unconfigured_handle_gets_a_hint_not_a_command(
    tmp_path, shipped_config
):
    """An unknown handle plus a valid verb is a credible attempt, not a verb."""
    reviews = SimpleNamespace(
        coalesce_seconds=shipped_config.reviews.coalesce_seconds,
        standby_comment=True,
        commands_mentions=(),
    )
    config = replace(shipped_config, reviews=reviews)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, config=config)
    payload = comment_event("@hermes-rewiew status", association="MEMBER")

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    posts = _comment_posts(transport)
    assert len(posts) == 1
    assert posts[0].url.endswith(
        "/repos/example-org/sur9e/issues/44/comments"
    )
    body = _body(posts[0])["body"]
    assert "@hermes-review" in body
    assert "not one of this install's command handles" in body
    assert _reactions(transport) == []
    assert _check_posts(transport) == []
    assert _check_patches(transport) == []
    assert not any(
        request.method == "PATCH" for request in transport.requests
    ), "a hint must not touch the standby comment"
    assert ctx.state.get_entity("sur9e", "pr", 44) is None
    assert ctx.state.meta_get("pr_round:sur9e!44") is None
    assert runner.calls == []


def test_unknown_verb_with_a_known_handle_gets_one_hint(
    tmp_path, shipped_config
):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event("@acme-review please take a look")

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    posts = _comment_posts(transport)
    assert len(posts) == 1
    body = _body(posts[0])["body"]
    assert "\n" not in body
    for verb in commands.VERBS:
        assert verb in body
    assert "@acme-review" in body
    assert "@hermes-review" not in body, "advertise the install's own handle"
    assert "whole comment" in body
    assert _reactions(transport) == []
    assert _check_posts(transport) == []
    assert _check_patches(transport) == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "body",
    [
        "@hermes review",
        "@acme-rewiew review",
        "@acme-revie review",
    ],
)
def test_a_valid_verb_under_a_near_miss_handle_gets_one_hint(
    tmp_path, shipped_config, body
):
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, comment_event(body))

    posts = _comment_posts(transport)
    assert len(posts) == 1
    text = _body(posts[0])["body"]
    assert "@acme-review" in text
    assert "@hermes-review" not in text, "advertise the install's own handle"
    assert "not one of this install's command handles" in text
    assert _reactions(transport) == []


@pytest.mark.parametrize(
    "body,kwargs",
    [
        ("@acme-review please take a look", {"login": "dependabot[bot]"}),
        ("@acme-review please take a look", {"user_type": "Bot"}),
        ("@acme-review please take a look", {"association": "CONTRIBUTOR"}),
        ("@acme-review please take a look", {"pull_request": False}),
        ("@acme-review please take a look", {"repo": "example-org/nope"}),
        ("@acme-review review\nplease take a look", {}),
        ("please take a look @acme-review", {}),
        ("`@acme-review review`", {}),
        ("@acme-review `review`", {}),
        ("~~~\n@acme-review review\n~~~", {}),
        # Other bots' and people's handles plus one known verb are ordinary
        # prose, not attempts at this install's command surface.
        ("@coderabbitai review", {}),
        ("@coderabbitai full review", {}),
        ("@copilot review", {}),
        ("@alice review", {}),
        ("@some-other-bot status", {}),
        ("@nobody full review", {}),
    ],
)
def test_a_non_credible_attempt_gets_no_hint(
    tmp_path, shipped_config, body, kwargs
):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event(body, **kwargs)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


def test_trailing_punctuation_on_the_correct_handle_is_a_rule_one_hint(
    tmp_path, shipped_config
):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(
            ctx, comment_event("@acme-review, pause")
        )

    posts = _comment_posts(transport)
    assert len(posts) == 1
    body = _body(posts[0])["body"]
    assert "unrecognized command" in body
    assert "not one of this install's" not in body
    assert _reactions(transport) == []
    assert runner.calls == []


def _real_issue_comment(body, *, login="alice", association="MEMBER", number=44):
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
            "user": {"login": login, "type": "User"},
            "author_association": association,
        },
        "repository": {"full_name": "example-org/sur9e"},
    }


def test_router_handles_a_real_shaped_issue_comment(tmp_path, shipped_config):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    plugins.load_all(logging.getLogger("tests.commands"))

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        _real_issue_comment("@acme-review pause"),
        "d-real-pause",
    )

    assert outcome.status == "handled"
    assert outcome.handlers_run >= 1
    posts = _check_posts(transport)
    assert len(posts) == 1
    check = _body(posts[0])
    assert check["conclusion"] == "neutral"
    assert check["output"]["title"] == "Review paused"
    assert len(_reactions(transport)) == 1


def test_router_ignores_a_plain_comment_on_the_same_path(
    tmp_path, shipped_config
):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    plugins.load_all(logging.getLogger("tests.commands"))

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        _real_issue_comment("Looks good to me, thanks!"),
        "d-real-prose",
    )

    assert outcome.status == "handled"
    assert outcome.handlers_run >= 1
    assert transport.requests == []
    assert runner.calls == []


def test_non_pr_issue_comment_is_ignored(tmp_path, shipped_config):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event("@acme-review status", pull_request=False)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


def test_unmapped_repo_is_ignored(tmp_path, shipped_config):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event(
        "@acme-review status", repo="example-org/nope"
    )

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


def test_edited_comment_is_ignored(tmp_path, shipped_config):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)
    payload = comment_event("@acme-review status", action="edited")

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(ctx, payload)

    assert transport.requests == []
    assert runner.calls == []


def test_prose_produces_no_reaction_and_no_write(tmp_path, shipped_config):
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config)

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(
            ctx, comment_event("can you @acme-review review this?")
        )

    assert transport.requests == []
    assert runner.calls == []


def test_commands_toggle_off_ignores_every_verb(tmp_path, shipped_config):
    config = _config(shipped_config, commands_enabled=False)
    ctx, runner, transport, _state_ = _ctx(
        tmp_path, shipped_config, config=config
    )

    with pytest.raises(router.SkipEvent):
        commands.handle_issue_comment(
            ctx, comment_event("@acme-review full review")
        )

    assert transport.requests == []
    assert runner.calls == []


# -- review / full review -------------------------------------------------
def test_review_on_an_unchanged_head_answers_already_reviewed(
    tmp_path, shipped_config
):
    state = _state()
    _seed_standby(state)
    state["reviews"] = [
        {
            "id": 77,
            "body": render_review.BODY_MARKER + "🟡 Ship with nits"
            + "\n\nLooks fine.",
        }
    ]
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA, verdict_sha=SHA)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review review"),
        "d-review-unchanged",
    )

    assert outcome.status == "handled"
    assert _check_posts(transport) == []
    assert _check_patches(transport) == []
    assert len(_reactions(transport)) == 1
    edits = [
        request
        for request in _issue_comment_writes(transport)
        if request.method == "PATCH"
    ]
    assert len(edits) == 1
    assert edits[0].url.endswith("/issues/comments/900")
    body = _body(edits[0])["body"]
    assert body.startswith(MARKER + "\n")
    assert "already reviewed" in body
    assert "last verdict ship with nits" in body
    assert "use full review to review it again" in body
    assert ctx.state.meta_get("pr_force:sur9e!44") is None
    assert _commands(runner).count("edit") == 0


def test_full_review_on_an_unchanged_head_dispatches_one_round(
    tmp_path, shipped_config
):
    state = _state()
    _seed_standby(state)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA, verdict_sha=SHA)
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review full review"),
        "d-full-unchanged",
    )

    assert outcome.status == "handled"
    posts = _check_posts(transport)
    assert len(posts) == 1
    assert _body(posts[0])["status"] == "in_progress"
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("assign") == 1
    assert len(_reactions(transport)) == 1
    assert ctx.state.meta_get("pr_force:sur9e!44") is None
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_reviewed_sha == SHA
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"


def test_review_after_a_new_head_dispatches(tmp_path, shipped_config):
    state = _state(head=SHA_NEW)
    _seed_standby(state)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA)
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review review"),
        "d-review-new-head",
    )

    assert outcome.status == "handled"
    assert len(_check_posts(transport)) == 1
    assert _commands(runner).count("edit") == 1
    assert _commands(runner).count("assign") == 1
    assert len(_reactions(transport)) == 1
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.last_head_sha == SHA_NEW
    assert entity.last_reviewed_sha == SHA_NEW
    assert ctx.state.meta_get("pr_round:sur9e!44") == "1"


# -- status ---------------------------------------------------------------
def test_status_edits_the_existing_standby_comment(tmp_path, shipped_config):
    state = _state()
    _seed_standby(state)
    state["check_runs"] = [
        {
            "id": 7,
            "name": checkruns.CHECK_NAME,
            "status": "completed",
            "conclusion": "success",
            "output": {"title": "Finished · ship"},
        }
    ]
    state["reviews"] = [
        {
            "id": 77,
            "body": render_review.BODY_MARKER + "🟡 Ship with nits",
        }
    ]
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA, round_no=3)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review status"),
        "d-status-existing",
    )

    assert outcome.status == "handled"
    writes = _issue_comment_writes(transport)
    assert len(writes) == 1
    assert writes[0].method == "PATCH"
    assert writes[0].url.endswith("/issues/comments/900")
    body = _body(writes[0])["body"]
    assert body.startswith(MARKER + "\n")
    assert "round 3" in body
    assert "head abc123d" in body
    assert "check completed/success" in body
    assert "last verdict ship with nits" in body
    assert len(_reactions(transport)) == 1
    assert not any(
        request.method == "POST"
        and _path(request.url).endswith("/reviews")
        for request in transport.requests
    )


def test_status_posts_the_comment_only_when_none_exists(
    tmp_path, shipped_config
):
    state = _state()
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, round_no=2)
    _register()

    router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review status"),
        "d-status-new",
    )

    writes = _issue_comment_writes(transport)
    assert len(writes) == 1
    assert writes[0].method == "POST"
    assert _path(writes[0].url).endswith("/issues/44/comments")
    body = _body(writes[0])["body"]
    assert "round 2" in body
    assert "check none" in body
    assert "last verdict none" in body


# -- guardrail / reaction -------------------------------------------------
def test_command_writes_stay_within_the_allowed_paths(
    tmp_path, shipped_config
):
    state = _state()
    _seed_standby(state)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA, verdict_sha=SHA)
    runner.responses["show"] = (
        0,
        json.dumps({"task": {"id": "t_created", "status": "ready"}}),
        "",
    )
    _register()

    for index, body in enumerate(
        (
            "@acme-review status",
            "@acme-review full review",
            "@acme-review pause",
        )
    ):
        outcome = router.handle_event(
            ctx,
            "issue_comment",
            comment_event(body),
            "d-guard-%d" % index,
        )
        assert outcome.status == "handled"

    allowed = re.compile(
        r"^/repos/[^/]+/[^/]+/"
        r"(issues/comments/\d+/reactions"
        r"|issues/\d+/comments"
        r"|issues/comments/\d+"
        r"|check-runs"
        r"|check-runs/\d+)$"
    )
    paths = [_path(request.url) for request in _writes(transport)]
    assert paths
    assert all(allowed.match(path) for path in paths), paths
    assert not any("/pulls/" in path for path in paths)
    assert not any("merge" in path for path in paths)

    for argv in runner.argvs:
        assert argv[:2] == ["hermes", "kanban"]
        assert not ({"push", "merge", "approve"} & set(argv))


def test_failing_reaction_does_not_stop_the_verb(tmp_path, shipped_config):
    state = _state()
    state["reaction_status"] = 403
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, round_no=1)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review status"),
        "d-reaction-fails",
    )

    assert outcome.status == "handled"
    assert len(_reactions(transport)) == 1
    assert _issue_comment_writes(transport)


def test_feature_shim_registers_the_issue_comment_handler():
    plugins.load_all()
    assert commands.handle_issue_comment in router.registered().get(
        "issue_comment", []
    )


def _seed_standby_record(ctx, sha):
    ctx.state.meta_set(
        "standby_comment:sur9e#44",
        json.dumps(
            {
                "comment_id": 900,
                "url": "https://github.com/example-org/sur9e/pull/44"
                "#issuecomment-900",
                "round": 1,
                "sha": sha,
                "text": MARKER + "\nold text",
                "started_at": "2026-11-06T21:00:00Z",
                "updated_at": "2026-11-06T21:00:00Z",
            },
            sort_keys=True,
        ),
    )


def test_status_writes_when_the_ledger_names_an_older_head(
    tmp_path, shipped_config
):
    old = "sha000000000"
    new = "sha111111111"
    state = _state(head=new)
    _seed_standby(state)
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=new, round_no=2)
    ctx.state.meta_set("pr_round_sha:sur9e!44", old)
    _seed_standby_record(ctx, old)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review status"),
        "d-status-stale-ledger",
    )

    assert outcome.status == "handled"
    writes = _issue_comment_writes(transport)
    assert len(writes) == 1
    assert writes[0].method == "PATCH"
    body = _body(writes[0])["body"]
    assert "head sha1111" in body
    assert "round 2" in body


def test_pause_with_a_new_head_writes_the_standby_and_a_new_check(
    tmp_path, shipped_config
):
    old = "sha000000000"
    new = "sha111111111"
    state = _state(head=new)
    _seed_standby(state)
    state["check_runs"] = [
        {
            "id": 7,
            "name": checkruns.CHECK_NAME,
            "status": "in_progress",
            "conclusion": None,
            "output": {"title": "Review queued · round 1"},
        }
    ]
    ctx, _runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=new, round_no=1)
    ctx.state.meta_set("pr_round_sha:sur9e!44", old)
    ctx.state.meta_set(
        "check_run:sur9e#44",
        json.dumps(
            {
                "check_id": 7,
                "sha": old,
                "round_no": 1,
                "card_id": "t_created",
                "completed": False,
            },
            sort_keys=True,
        ),
    )
    _seed_standby_record(ctx, old)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review pause"),
        "d-pause-new-head",
    )

    assert outcome.status == "handled"
    assert prs.paused(ctx, "sur9e", 44) is True
    assert len(_check_patches(transport)) == 0
    posts = _check_posts(transport)
    assert len(posts) == 1
    check = _body(posts[0])
    assert check["head_sha"] == new
    assert check["conclusion"] == "neutral"
    assert check["output"]["title"] == "Review paused"
    writes = _issue_comment_writes(transport)
    assert len(writes) == 1
    assert writes[0].method == "PATCH"
    body = _body(writes[0])["body"]
    assert "— paused · check completed/neutral · Review paused" in body
    assert "head sha1111" in body


def test_status_reports_the_live_head_and_the_paused_flag(
    tmp_path, shipped_config
):
    """`status` is the truth surface: the live head wins over stale state."""
    state = _state(head=SHA_NEW)
    _seed_standby(state)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=SHA)
    prs.set_paused(ctx, "sur9e", 44)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review status"),
        "d-status-live-head",
    )

    assert outcome.status == "handled"
    writes = [
        request
        for request in _issue_comment_writes(transport)
        if request.method == "PATCH"
    ]
    assert len(writes) == 1
    body = _body(writes[0])["body"]
    assert "head def456a" in body
    assert "— paused ·" in body


def test_review_on_a_head_dispatched_at_creation_answers_already_queued(
    tmp_path, shipped_config
):
    """`_ensure_card` leaves `last_reviewed_sha` empty; the dispatch ledger is
    what says this head already went to a reviewer."""
    state = _state()
    _seed_standby(state)
    ctx, runner, transport, _state_ = _ctx(tmp_path, shipped_config, state)
    _seed_entity(ctx, head=SHA, reviewed=None, verdict_sha=None)
    _register()

    outcome = router.handle_event(
        ctx,
        "issue_comment",
        comment_event("@acme-review review"),
        "d-review-creation-ledger",
    )

    assert outcome.status == "handled"
    assert _check_posts(transport) == []
    assert _check_patches(transport) == []
    assert len(_reactions(transport)) == 1
    edits = [
        request
        for request in _issue_comment_writes(transport)
        if request.method == "PATCH"
    ]
    assert len(edits) == 1
    body = _body(edits[0])["body"]
    assert "already queued" in body
    assert "use full review to review it again" in body
    assert ctx.state.meta_get("pr_force:sur9e!44") is None
    assert _commands(runner).count("edit") == 0
