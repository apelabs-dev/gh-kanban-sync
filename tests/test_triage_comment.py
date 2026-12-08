from __future__ import annotations

import json
from dataclasses import replace
from urllib.parse import urlparse

import pytest

from gh_kanban_sync import cli
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.gh import GitHub
from tests.fakes import (
    FakeAuth,
    FakeTransport,
    RecorderRunner,
    json_response,
)

# Assembled on purpose: the release-hygiene test refuses the literal prefix in
# the shipped tree.
HOME_PREFIX = "/" + "Users" + "/"
FORBIDDEN_PREFIXES = (
    HOME_PREFIX,
    "/" + "Volumes" + "/",
    "/" + "home" + "/",
    "~/.hermes",
    "/" + "private" + "/",
    "/" + "tmp" + "/",
)
NOTE = (
    "Repro steps:\n"
    "1. Run the sync.\n"
    "\n"
    "Likely files: src/x.py:12 — the entry point.\n"
    "\n"
    "Severity: medium — one workflow is impaired.\n"
    "\n"
    "Possible duplicates: none found."
)


def _ctx(tmp_path, config_path, transport, *, dry_run=False):
    config = with_overrides(
        load_config(config_path),
        dry_run=dry_run,
        state_dir=tmp_path / "state",
    )
    ctx = build_context(config, runner=RecorderRunner())
    gh_config = replace(
        config,
        github=replace(
            config.github, app_id=1, api_url="https://api.github.com"
        ),
    )
    gh = GitHub(
        gh_config, FakeAuth(), transport=transport, installation_id=42
    )
    gh.bind_context(ctx)
    ctx.gh = gh
    return ctx


def _issue(number=42, **overrides):
    data = {
        "number": number,
        "title": "Crash on sync",
        "state": "open",
        "html_url": "https://github.com/example-org/sur9e/issues/%s" % number,
    }
    data.update(overrides)
    return data


def _writes(transport):
    return [
        request
        for request in transport.requests
        if request.method in ("POST", "PATCH", "PUT", "DELETE")
    ]


def _body(request):
    return json.loads(request.body.decode("utf-8"))["body"]


def _path(request):
    return urlparse(request.url).path


def _run_cli(
    tmp_path,
    config_path,
    monkeypatch,
    transport,
    note,
    *,
    dry_run=False,
):
    from gh_kanban_sync import triage_comment

    ctx = _ctx(tmp_path, config_path, transport, dry_run=dry_run)
    monkeypatch.setattr(triage_comment, "build_context", lambda config: ctx)
    body_file = tmp_path / "triage-note.md"
    body_file.write_text(note, encoding="utf-8")
    argv = [
        "--config",
        str(config_path),
        "--state-dir",
        str(tmp_path / "state"),
    ]
    argv.append("--dry-run" if dry_run else "--no-dry-run")
    argv += [
        "post-triage",
        "sur9e",
        "42",
        "--body-file",
        str(body_file),
    ]
    return cli.main(argv)


def test_render_is_exact():
    from gh_kanban_sync import triage_comment

    assert triage_comment.render_triage_comment(
        "acme/widgets", 42, "hello"
    ) == (
        "<!-- hermes-triage -->\n"
        "🔍 **Triage** · acme/widgets#42\n"
        "\n"
        "hello\n"
        "\n"
        "posted automatically by Hermes triage"
    )


def test_first_post_writes_one_comment_and_records_its_id(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
            json_response(201, {"id": 555}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "posted"
    assert result["comment_id"] == 555
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "POST",
    ]
    post = _writes(transport)[0]
    assert _path(post) == "/repos/example-org/sur9e/issues/42/comments"
    body = _body(post)
    assert body.startswith("<!-- hermes-triage -->\n")
    assert body == result["text"]
    assert "🔍 **Triage** · example-org/sur9e#42" in body
    assert NOTE in body
    assert "posted automatically by Hermes triage" in body
    assert recorded_id == "555"


def test_second_run_patches_the_recorded_comment_and_never_posts(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, {"id": 900}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    ctx.state.meta_set("triage_comment:sur9e#42", "900")
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
    finally:
        ctx.close()

    assert result["action"] == "edited"
    assert result["comment_id"] == 900
    assert [request.method for request in transport.requests] == [
        "GET",
        "PATCH",
    ]
    assert _path(transport.requests[-1]) == (
        "/repos/example-org/sur9e/issues/comments/900"
    )
    assert _body(transport.requests[-1]) == result["text"]
    assert not any(
        request.method == "POST" for request in transport.requests
    )


def test_marker_upsert_adopts_an_existing_comment_when_state_is_absent(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(
                200,
                [
                    {
                        "id": 777,
                        "body": "<!-- hermes-triage -->\nold note",
                        "user": {
                            "type": "Bot",
                            "login": "example-app[bot]",
                        },
                    }
                ],
            ),
            json_response(200, {"id": 777}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "edited"
    assert result["comment_id"] == 777
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "PATCH",
    ]
    assert _path(transport.requests[-1]) == (
        "/repos/example-org/sur9e/issues/comments/777"
    )
    assert not any(
        request.method == "POST" for request in transport.requests
    )
    assert recorded_id == "777"


def test_marker_comment_from_a_user_is_never_adopted(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(
                200,
                [
                    {
                        "id": 777,
                        "body": "<!-- hermes-triage -->\nnot ours",
                        "user": {"type": "User"},
                    }
                ],
            ),
            json_response(201, {"id": 888}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "posted"
    assert result["comment_id"] == 888
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "POST",
    ]
    assert not any(
        request.method == "PATCH" for request in transport.requests
    )
    assert _path(transport.requests[-1]) == (
        "/repos/example-org/sur9e/issues/42/comments"
    )
    assert recorded_id == "888"


def test_marker_comment_from_a_foreign_bot_is_never_adopted(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(
                200,
                [
                    {
                        "id": 777,
                        "body": "<!-- hermes-triage -->\nnot ours",
                        "user": {
                            "type": "Bot",
                            "login": "github-actions[bot]",
                        },
                    }
                ],
            ),
            json_response(201, {"id": 888}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "posted"
    assert result["comment_id"] == 888
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "POST",
    ]
    assert not any(
        request.method == "PATCH" for request in transport.requests
    )
    assert _path(transport.requests[-1]) == (
        "/repos/example-org/sur9e/issues/42/comments"
    )
    assert recorded_id == "888"


def test_marker_comment_from_our_own_bot_is_still_adopted(
    tmp_path, config_path
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(
                200,
                [
                    {
                        "id": 777,
                        "body": "<!-- hermes-triage -->\nold note",
                        "user": {
                            "type": "Bot",
                            "login": "example-app[bot]",
                        },
                    }
                ],
            ),
            json_response(200, {"id": 777}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    ctx.gh.bot_login = lambda: "example-app[bot]"
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "edited"
    assert result["comment_id"] == 777
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "PATCH",
    ]
    assert _path(transport.requests[-1]) == (
        "/repos/example-org/sur9e/issues/comments/777"
    )
    assert not any(
        request.method == "POST" for request in transport.requests
    )
    assert recorded_id == "777"


@pytest.mark.parametrize("prefix", FORBIDDEN_PREFIXES)
def test_local_path_note_is_refused_before_any_request(
    tmp_path, config_path, prefix
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError) as excinfo:
            triage_comment.post_triage_comment(
                ctx, "sur9e", 42, "See %snotes.md for details." % prefix
            )
    finally:
        ctx.close()

    assert "local absolute path" in str(excinfo.value)
    assert prefix in str(excinfo.value)
    assert transport.call_count == 0


def test_card_id_note_is_refused_before_any_request(tmp_path, config_path):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError) as excinfo:
            triage_comment.post_triage_comment(
                ctx, "sur9e", 42, "Follow-up on t_88721deb."
            )
    finally:
        ctx.close()

    assert "Kanban card id" in str(excinfo.value)
    assert "t_88721deb" in str(excinfo.value)
    assert transport.call_count == 0


def test_repo_relative_paths_are_accepted(tmp_path, config_path):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
            json_response(201, {"id": 556}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
    finally:
        ctx.close()

    assert result["action"] == "posted"
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
        "POST",
    ]
    assert "src/x.py:12" in _body(transport.requests[-1])


def test_empty_note_is_refused_before_any_request(tmp_path, config_path):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError):
            triage_comment.post_triage_comment(ctx, "sur9e", 42, " \n\t ")
    finally:
        ctx.close()

    assert transport.call_count == 0


def test_dry_run_reads_but_never_writes(tmp_path, config_path):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport, dry_run=True)
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "sur9e", 42, NOTE
        )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert result["action"] == "posted"
    assert result["text"].startswith("<!-- hermes-triage -->\n")
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
    ]
    assert _writes(transport) == []
    assert recorded_id is None


def test_pull_request_number_is_refused(tmp_path, config_path):
    transport = FakeTransport(
        [
            json_response(
                200,
                _issue(pull_request={"url": "https://api.github.com/x"}),
            )
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError):
            triage_comment.post_triage_comment(ctx, "sur9e", 42, NOTE)
    finally:
        ctx.close()

    assert [request.method for request in transport.requests] == ["GET"]
    assert _writes(transport) == []


def test_closed_issue_is_refused(tmp_path, config_path):
    transport = FakeTransport([json_response(200, _issue(state="closed"))])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError):
            triage_comment.post_triage_comment(ctx, "sur9e", 42, NOTE)
    finally:
        ctx.close()

    assert _writes(transport) == []


def test_unmapped_repo_is_refused_without_any_request(tmp_path, config_path):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError):
            triage_comment.post_triage_comment(
                ctx, "not-mapped", 42, NOTE
            )
    finally:
        ctx.close()

    assert transport.call_count == 0


def test_repo_outside_the_configured_org_is_refused_without_any_request(
    tmp_path, config_path
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        with pytest.raises(triage_comment.TriageCommentError):
            triage_comment.post_triage_comment(
                ctx, "other-org/sur9e", 42, NOTE
            )
        recorded_id = ctx.state.meta_get("triage_comment:sur9e#42")
    finally:
        ctx.close()

    assert transport.call_count == 0
    assert recorded_id is None


def test_same_org_qualified_repo_is_accepted(tmp_path, config_path):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
            json_response(201, {"id": 556}),
        ]
    )
    ctx = _ctx(tmp_path, config_path, transport)
    try:
        from gh_kanban_sync import triage_comment

        result = triage_comment.post_triage_comment(
            ctx, "example-org/sur9e", 42, NOTE
        )
    finally:
        ctx.close()

    assert result["action"] == "posted"
    writes = _writes(transport)
    assert [request.method for request in writes] == ["POST"]
    assert _path(writes[0]) == "/repos/example-org/sur9e/issues/42/comments"


def test_cli_refusal_prints_one_stdout_line_and_exits_two(
    tmp_path, config_path, monkeypatch, capsys
):
    transport = FakeTransport([])
    rc = _run_cli(
        tmp_path,
        config_path,
        monkeypatch,
        transport,
        "See %snotes.md for details." % HOME_PREFIX,
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out.startswith("refused: ")
    assert "local absolute path" in captured.out
    assert captured.err == ""
    assert transport.call_count == 0


def test_cli_card_id_refusal_exits_two_without_requests(
    tmp_path, config_path, monkeypatch, capsys
):
    transport = FakeTransport([])
    rc = _run_cli(
        tmp_path,
        config_path,
        monkeypatch,
        transport,
        "Follow-up on t_88721deb.",
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out.startswith("refused: ")
    assert "t_88721deb" in captured.out
    assert transport.call_count == 0


def test_cli_empty_body_exits_two_without_requests(
    tmp_path, config_path, monkeypatch, capsys
):
    transport = FakeTransport([])
    rc = _run_cli(
        tmp_path, config_path, monkeypatch, transport, "  \n  \n"
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out.startswith("refused: ")
    assert transport.call_count == 0


def test_cli_dry_run_prints_the_body_and_the_planned_post(
    tmp_path, config_path, monkeypatch, capsys
):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
        ]
    )
    rc = _run_cli(
        tmp_path,
        config_path,
        monkeypatch,
        transport,
        NOTE,
        dry_run=True,
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert "<!-- hermes-triage -->" in captured.out
    assert NOTE in captured.out
    assert "dry-run: would POST /repos/example-org/sur9e/issues/42/comments" in (
        captured.out
    )
    assert _writes(transport) == []
    assert transport.call_count == 2


def test_cli_post_prints_the_action_word(tmp_path, config_path, monkeypatch, capsys):
    transport = FakeTransport(
        [
            json_response(200, _issue()),
            json_response(200, []),
            json_response(201, {"id": 555}),
        ]
    )
    rc = _run_cli(tmp_path, config_path, monkeypatch, transport, NOTE)
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.out.strip() == "posted"
    assert _writes(transport)[0].method == "POST"
