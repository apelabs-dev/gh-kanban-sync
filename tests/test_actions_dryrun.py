from __future__ import annotations

import json
import socket
import subprocess
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from gh_kanban_sync import actions, cli, router
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.gh import GitHub
from tests.fakes import FakeAuth, FakeTransport, RecorderRunner, load_fixture


def make_ctx(tmp_path, config_path, *, dry_run, runner=None):
    config = with_overrides(
        load_config(config_path), dry_run=dry_run, state_dir=tmp_path / "state"
    )
    return build_context(config, runner=runner)


def demo_handler(ctx, payload):
    repo = payload["repository"]["name"]
    number = payload["issue"]["number"]
    title = payload["issue"]["title"]
    ctx.act(
        "kanban.create",
        repo=repo,
        summary="create triage card for %s" % title,
        payload={"board": "sur9e", "title": title},
        fn=lambda: ctx.kanban.create_card(
            repo,
            number,
            kind="issue",
            title=title,
            body="body",
            board="sur9e",
            assignee="triager",
        ),
    )
    ctx.act(
        "kanban.comment",
        repo=repo,
        summary="post triage note",
        payload={"card_id": "t_card", "text": "triaged"},
        fn=lambda: ctx.kanban.comment("t_card", "triaged", board="sur9e"),
    )


@pytest.fixture
def tripwire(monkeypatch):
    calls = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("side effect in dry-run")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    return calls


def test_handle_event_dry_run_is_inert(tmp_path, config_path, tripwire):
    router.register("issues", demo_handler)
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        outcome = router.handle_event(
            ctx, "issues", load_fixture("issues_event.json"), "d1"
        )
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert outcome.errors == []
    assert tripwire == []

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 2
    assert {line["op"] for line in lines} == {"kanban.create", "kanban.comment"}
    for line in lines:
        assert line["repo"] == "sur9e"
        assert line["summary"]
        assert isinstance(line["payload"], dict)
        assert line["ts"].endswith("Z")


def test_cli_handle_dry_run_is_inert(tmp_path, config_path, tripwire):
    router.register("issues", demo_handler)
    state_dir = tmp_path / "cli-state"
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
            "handle",
            "--event",
            "issues",
            "--delivery",
            "d-cli",
            "--file",
            str(config_path.parent / "issues_event.json"),
        ]
    )

    assert rc == 0
    assert tripwire == []
    lines = (state_dir / "dry-run.jsonl").read_text().splitlines()
    assert len(lines) == 2


def test_live_path_runs_exactly_once_per_kanban_op(tmp_path, config_path):
    runner = RecorderRunner()
    router.register("issues", demo_handler)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        outcome = router.handle_event(
            ctx, "issues", load_fixture("issues_event.json"), "d-live"
        )
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert len(runner.calls) == 2

    create = runner.calls[0]["argv"]
    assert create[:5] == ["hermes", "kanban", "--board", "sur9e", "create"]
    assert create[5] == "Triage imported issue"
    assert create[6] == "--body-file"
    assert create[8:] == [
        "--triage",
        "--assignee",
        "triager",
        "--idempotency-key",
        "gh:sur9e#12",
        "--json",
    ]
    assert runner.calls[0]["body"] == "body"
    assert not Path(create[7]).exists()

    assert runner.calls[1]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "comment",
        "t_card",
        "triaged",
    ]

    actions = [
        json.loads(line)
        for line in (tmp_path / "state" / "sync-actions.jsonl").read_text().splitlines()
    ]
    assert len(actions) == 2
    assert all(line["executed"] is True for line in actions)
    assert not (tmp_path / "state" / "dry-run.jsonl").exists()


def test_github_write_goes_through_dry_run_gate(tmp_path, config_path):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    ctx = build_context(config)
    gh_config = replace(
        config, github=replace(config.github, app_id=123, api_url="https://api.github.com")
    )
    transport = FakeTransport([])
    gh = GitHub(gh_config, FakeAuth(), transport=transport, installation_id=42)
    gh.bind_context(ctx)

    try:
        response = gh.write(
            "POST",
            "/repos/example-org/sur9e/pulls/1/reviews",
            {"event": "COMMENT", "body": "review"},
            operation="github.write",
            summary="post review",
            meta={"repo": "sur9e"},
        )
        assert response.status == 0
        assert response.json() == {"dry_run": True}
        assert transport.call_count == 0
    finally:
        ctx.close()

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["op"] == "github.write"
    assert lines[0]["repo"] == "sur9e"
    assert lines[0]["payload"]["method"] == "POST"


def test_actions_never_append_on_duplicate_delivery(
    tmp_path, config_path
):
    router.register("issues", demo_handler)
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        first = router.handle_event(
            ctx, "issues", load_fixture("issues_event.json"), "same-id"
        )
        second = router.handle_event(
            ctx, "issues", load_fixture("issues_event.json"), "same-id"
        )
    finally:
        ctx.close()

    assert first.status == "handled"
    assert second.status == "duplicate"
    assert len((tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()) == 2


def test_ops_contains_reclaim():
    assert "kanban.reclaim" in actions.OPS
