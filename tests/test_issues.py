from __future__ import annotations

import ast
import inspect
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from gh_kanban_sync import issues, plugins, router
from gh_kanban_sync.config import RepoConfig, load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.gh import GitHub
from gh_kanban_sync.issues import ISSUE_BODY_LIMIT
from gh_kanban_sync.kanban import KanbanAdapter, KanbanError, scrubbed_env
from tests.fakes import (
    FakeAuth,
    FakeTransport,
    RecorderRunner,
    StatefulKanbanRunner,
    json_response,
)
from tests.live_boards import (
    assert_real_hermes_root,
    board_db_paths,
    real_hermes_root,
    snapshot_live_boards,
)

pytestmark = pytest.mark.usefixtures("features")


@pytest.fixture
def features(monkeypatch):
    monkeypatch.setattr(plugins, "_LOADED", None)
    plugins.load_all()
    yield


def payload(
    action="opened",
    *,
    number=12,
    title="Crash on sync",
    body="Steps...",
    state="open",
    state_reason=None,
    labels=("type:bug",),
    author="octocat",
    repo="sur9e",
    org="example-org",
    changes=None,
    updated_at="2026-11-03T10:00:00Z",
    pull_request=None,
    label=None,
):
    issue = {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "state_reason": state_reason,
        "updated_at": updated_at,
        "user": {"login": author, "type": "User"},
        "labels": [{"name": name} for name in labels],
        "html_url": "https://github.com/%s/%s/issues/%s" % (org, repo, number),
    }
    if pull_request is not None:
        issue["pull_request"] = pull_request
    result = {
        "action": action,
        "issue": issue,
        "repository": {
            "id": 101,
            "name": repo,
            "full_name": "%s/%s" % (org, repo),
            "archived": False,
            "disabled": False,
            "owner": {"login": org},
        },
        "installation": {"id": 12345},
        "sender": {"login": author},
    }
    if changes is not None:
        result["changes"] = changes
    if label is not None:
        result["label"] = {"name": label}
    return result


def issue_item(
    number,
    *,
    state="open",
    title=None,
    body="Issue body",
    labels=("type:bug",),
    updated_at="2026-11-03T10:00:00Z",
    pull_request=None,
):
    item = {
        "number": number,
        "title": title or "Issue %s" % number,
        "body": body,
        "state": state,
        "updated_at": updated_at,
        "user": {"login": "octocat"},
        "labels": [{"name": name} for name in labels],
        "html_url": "https://github.com/example-org/sur9e/issues/%s" % number,
    }
    if pull_request is not None:
        item["pull_request"] = pull_request
    return item


class Runner(RecorderRunner):
    def __init__(self, show_by_id=None):
        self.show_by_id = dict(show_by_id or {})
        super().__init__({"create": self._create, "show": self._show})

    def _create(self, argv, env):
        title = argv[argv.index("create") + 1]
        if title.startswith("triage "):
            card_id = "t_triager_%s" % title.rsplit("#", 1)[1]
        else:
            card_id = "t_issue_%s" % title.split("#", 1)[1].split("]")[0]
        return (0, json.dumps({"id": card_id}), "")

    def _show(self, argv, env):
        card_id = argv[-2]
        task = {"id": card_id, "status": "ready"}
        if card_id.startswith("t_triager_"):
            task["body"] = "Issue card: t_issue_%s" % card_id.rsplit("_", 1)[1]
        task.update(self.show_by_id.get(card_id, {}))
        return (0, json.dumps({"task": task}), "")


def make_ctx(tmp_path, config_path, *, dry_run, runner=None, state_name="state"):
    config = with_overrides(
        load_config(config_path),
        dry_run=dry_run,
        state_dir=tmp_path / state_name,
    )
    return build_context(config, runner=runner)


def attach_gh(ctx, responses):
    config = replace(
        ctx.config,
        github=replace(
            ctx.config.github, app_id=1, api_url="https://api.github.com"
        ),
    )
    transport = FakeTransport(responses)
    gh = GitHub(
        config, FakeAuth(), transport=transport, installation_id=42
    )
    gh.bind_context(ctx)
    ctx.gh = gh
    return transport


def seed_card(ctx, card_id="t_issue_12", *, number=12, repo="sur9e", status="open"):
    ctx.state.set_card(repo, "issue", number, card_id, repo, status=status)


def handle(ctx, data, delivery="d-1"):
    return router.handle_event(ctx, "issues", data, delivery)


MUTATIONS = {
    "create",
    "edit",
    "comment",
    "complete",
    "archive",
    "link",
    "assign",
    "unblock",
    "reopen-review",
    "notify-subscribe",
}


def mutation_calls(runner):
    return [call for call in runner.calls if call["command"] in MUTATIONS]


def commands(runner, name):
    return [call["argv"] for call in runner.calls if call["command"] == name]


PARK_COMMANDS = ("assign", "unblock", "promote", "specify", "reopen-review")


def park_steps(runner):
    """The park-relevant CLI calls in recorded order, as (command, target) pairs."""
    steps = []
    for call in runner.calls:
        command = call["command"]
        if command not in PARK_COMMANDS:
            continue
        target = call["argv"][-2] if command == "specify" else call["argv"][-1]
        steps.append((command, target))
    return steps


def test_opened_creates_triage_card_and_triager_card(
    tmp_path, config_path, capsys
):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        outcome = handle(ctx, payload(), "d-open")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert outcome.errors == []

    creates = [call for call in runner.calls if call["command"] == "create"]
    assert len(creates) == 2
    issue_argv = creates[0]["argv"]
    triager_argv = creates[1]["argv"]

    assert issue_argv[:6] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "create",
        "[sur9e#12] Crash on sync",
    ]
    assert "--triage" in issue_argv
    assert issue_argv[issue_argv.index("--idempotency-key") + 1] == "gh:sur9e#12"

    issue_body = creates[0]["body"]
    assert "https://github.com/example-org/sur9e/issues/12" in issue_body
    assert "Author: octocat" in issue_body
    assert "Labels: type:bug" in issue_body
    assert "Steps..." in issue_body

    assert triager_argv[:6] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "create",
        "triage sur9e#12",
    ]
    assert "--parent" not in triager_argv
    assert triager_argv[triager_argv.index("--assignee") + 1] == "triager"
    assert (
        triager_argv[triager_argv.index("--idempotency-key") + 1]
        == "gh:sur9e#12:triage"
    )
    brief = creates[1]["body"]
    assert "Issue card: t_issue_12" in brief
    assert "board `sur9e`" in brief
    assert "promotes it to Ready" in brief
    assert "label sur9e 12" in brief

    comments = commands(runner, "comment")
    assert len(comments) == 1
    assert comments[0][5] == "t_issue_12"
    assert "t_triager_12" in comments[0][6]

    assert entity.card_id == "t_issue_12"
    assert triager == "t_triager_12"
    assert (
        "[#dev] **example-org/sur9e#12** · Crash on sync\n"
        "🆕 **New issue**\n"
        "<https://github.com/example-org/sur9e/issues/12>"
    ) in capsys.readouterr().out


def test_opened_twice_is_idempotent(tmp_path, config_path, capsys):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        first = handle(ctx, payload(), "d-first")
        second = handle(ctx, payload(), "d-second")
    finally:
        ctx.close()

    assert first.status == "handled"
    assert second.status == "handled"
    assert len([call for call in runner.calls if call["command"] == "create"]) == 2
    assert len(commands(runner, "comment")) == 1


def test_opened_unmapped_repo_skipped(tmp_path, config_path):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    try:
        outcome = handle(ctx, payload(repo="unknown"), "d-unmapped")
        with pytest.raises(router.SkipEvent):
            issues.on_issue(ctx, payload(repo="unknown"))
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert outcome.errors == []
    assert runner.calls == []
    assert not (tmp_path / "state" / "dry-run.jsonl").exists()


def test_opened_skips_pull_request(tmp_path, config_path):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    try:
        data = payload(pull_request={"url": "https://api.github.com/x"})
        outcome = handle(ctx, data, "d-pr")
        with pytest.raises(router.SkipEvent):
            issues.on_issue(ctx, data)
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert outcome.errors == []
    assert runner.calls == []
    assert not (tmp_path / "state" / "dry-run.jsonl").exists()


def test_edited_unassigned_edits_card(tmp_path, config_path):
    runner = Runner(
        show_by_id={"t_issue_12": {"status": "ready", "assignee": None}}
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(
            ctx,
            payload(
                "edited",
                title="Crash on sync v2",
                body="New body",
                changes={"title": {"from": "Crash on sync"}},
            ),
            "d-edit",
        )
    finally:
        ctx.close()

    assert outcome.status == "handled"
    edits = commands(runner, "edit")
    assert len(edits) == 1
    argv = edits[0]
    assert argv[5] == "t_issue_12"
    assert argv[argv.index("--title") + 1] == "[sur9e#12] Crash on sync v2"
    assert "New body" in argv[argv.index("--body") + 1]
    assert commands(runner, "comment") == []


def test_edited_assigned_comments_instead_of_editing(tmp_path, config_path):
    runner = Runner(
        show_by_id={
            "t_issue_12": {"status": "running", "assignee": "claude-code"}
        }
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(
            ctx,
            payload(
                "edited",
                title="Crash on sync v2",
                changes={"title": {"from": "Crash on sync"}},
            ),
            "d-edit-assigned",
        )
    finally:
        ctx.close()

    comments = commands(runner, "comment")
    assert len(comments) == 1
    assert "→" in comments[0][6]
    assert "Crash on sync" in comments[0][6]
    assert "Crash on sync v2" in comments[0][6]
    assert commands(runner, "edit") == []


def test_labeled_and_unlabeled_comment(tmp_path, config_path):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(
            ctx, payload("labeled", label="type:bug"), "d-label-added"
        )
        handle(
            ctx, payload("unlabeled", label="type:bug"), "d-label-removed"
        )
    finally:
        ctx.close()

    comments = commands(runner, "comment")
    assert len(comments) == 2
    assert "Label added on GitHub: `type:bug` (by octocat)" in comments[0][6]
    assert "Label removed on GitHub: `type:bug` (by octocat)" in comments[1][6]


def test_closed_completes_with_state_reason(tmp_path, config_path):
    runner = Runner(show_by_id={"t_issue_12": {"status": "ready"}})
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(
            ctx,
            payload("closed", state="closed", state_reason="not_planned"),
            "d-closed",
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    completes = commands(runner, "complete")
    assert len(completes) == 1
    argv = completes[0]
    assert argv[5] == "t_issue_12"
    assert "state_reason=not_planned" in argv[argv.index("--summary") + 1]
    assert entity.status == "closed"


def test_closed_already_done_updates_entity_state(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="done")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.upsert_entity(
        "sur9e", "issue", 12, last_updated_at="2026-01-01T00:00:00Z"
    )
    try:
        handle(
            ctx,
            payload("closed", state="closed", state_reason="completed"),
            "d-closed-done",
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert commands(runner, "complete") == []
    assert mutation_calls(runner) == []
    assert entity.status == "closed"
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"


def test_closed_while_triage_completes_with_reason(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(
            ctx,
            payload("closed", state="closed", state_reason="not_planned"),
            "d-closed-triage",
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert [call["command"] for call in runner.calls] == [
        "show",
        "specify",
        "complete",
    ]
    completes = commands(runner, "complete")
    assert len(completes) == 1
    assert "state_reason=not_planned" in (
        completes[0][completes[0].index("--summary") + 1]
    )
    assert runner.tasks["t_issue_12"]["status"] == "done"
    assert entity.status == "closed"


def test_closed_unknown_state_triage_specifies_then_completes(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage")
    runner.show_responses["t_issue_12"] = (1, "", "transient read failure")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(
            ctx,
            payload("closed", state="closed", state_reason="not_planned"),
            "d-closed-unknown-triage",
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert [call["command"] for call in runner.calls] == [
        "show",
        "complete",
        "specify",
        "complete",
    ]
    assert runner.tasks["t_issue_12"]["status"] == "done"
    assert entity.status == "closed"


def test_closed_unknown_state_second_failure_does_not_persist_closed(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage")

    def always_fail(command, argv, _runner):
        return command == "complete"

    runner.fail_once(always_fail)
    runner.fail_once(always_fail)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        with pytest.raises(KanbanError):
            issues.on_issue(
                ctx,
                payload("closed", state="closed", state_reason="completed"),
            )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert entity.status == "open"


def test_reopened_unblocks_blocked_card(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="blocked", title="[sur9e#12] x")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(ctx, payload("reopened"), "d-reopened-blocked")
    finally:
        ctx.close()

    unblocks = commands(runner, "unblock")
    assert len(unblocks) == 1
    assert unblocks[0][5] == "t_issue_12"
    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    comments = commands(runner, "comment")
    assert len(comments) == 1
    assert "Ready (unassigned)" in comments[0][6]
    assert commands(runner, "create") == []


def test_reopened_blocked_assigned_parks_unassigned(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="blocked", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(ctx, payload("reopened"), "d-reopened-blocked-assigned")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert entity.status == "open"
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"
    assert any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )


def test_park_unassigns_before_unblock(tmp_path, config_path):
    """An assigned blocked card is unassigned BEFORE it becomes dispatchable."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="blocked", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(ctx, payload("reopened"), "d-park-unassign-unblock")
    finally:
        ctx.close()

    assert outcome.status == "handled", outcome.errors
    assert park_steps(runner)[:2] == [
        ("assign", "none"),
        ("unblock", "t_issue_12"),
    ]
    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert any("Ready (unassigned)" in c["text"] for c in runner.comments)


def test_park_unassigns_before_specify_on_block_loop_triage(tmp_path, config_path):
    """Block-loop triage re-entry: unassign before specify_triage_task."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="ready", assignee="opencode", title="[sur9e#12] live"
    )
    runner.block_loop("t_issue_12")
    runner.seed(
        "t_triager_done",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert runner.tasks["t_issue_12"]["assignee"] == "opencode"
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    try:
        outcome = handle(ctx, payload("reopened"), "d-park-unassign-specify")
    finally:
        ctx.close()

    assert outcome.status == "handled", outcome.errors
    steps = park_steps(runner)
    assert ("assign", "none") in steps
    assert ("specify", "t_issue_12") in steps
    assert steps.index(("assign", "none")) < steps.index(("specify", "t_issue_12"))
    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert any("no new triager was created" in c["text"] for c in runner.comments)


def test_park_unassigns_before_promote_todo(tmp_path, config_path):
    """A todo card with an assignee is unassigned before promote."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="todo", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(ctx, payload("reopened"), "d-park-unassign-promote")
    finally:
        ctx.close()

    assert outcome.status == "handled", outcome.errors
    assert park_steps(runner)[:2] == [
        ("assign", "none"),
        ("promote", "t_issue_12"),
    ]
    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert any("Ready (unassigned)" in c["text"] for c in runner.comments)


def test_dry_run_blocked_assigned_previews_unassign_before_unblock(
    tmp_path, config_path
):
    """The dry-run preview keeps the new order and still mutates nothing."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="blocked", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx, "t_issue_12", status="closed")
    try:
        handle(ctx, payload("reopened"), "d-dry-park-unassign-unblock")
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    ops = [line["op"] for line in lines]
    assert ops.index("kanban.assign") < ops.index("kanban.unblock")
    assigns = [line for line in lines if line["op"] == "kanban.assign"]
    assert [line["payload"]["profile"] for line in assigns] == ["none"]
    assert runner.tasks["t_issue_12"]["status"] == "blocked"
    assert runner.tasks["t_issue_12"]["assignee"] == "opencode"


def test_reopened_review_card_parks_unassigned(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="review", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(ctx, payload("reopened"), "d-reopened-review")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert entity.status == "open"
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"
    assert any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )
    reopens = commands(runner, "reopen-review")
    assert len(reopens) == 1
    assert reopens[0][5] == "t_issue_12"
    assigns = commands(runner, "assign")
    assert len(assigns) == 1
    assert assigns[0][-1] == "none"


def test_reopened_review_card_restores_implementer_then_parks_unassigned(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="review",
        assignee=None,
        review_implementer="opencode",
        title="[sur9e#12] x",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(
            ctx, payload("reopened"), "d-reopened-review-unassigned"
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    task = runner.tasks["t_issue_12"]
    assert outcome.status == "handled"
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assigns = commands(runner, "assign")
    assert len(assigns) == 1
    assert assigns[0][-1] == "none"
    assert len(commands(runner, "reopen-review")) == 1
    assert any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )
    assert entity.status == "open"


def test_reopened_review_card_with_reviewer_assignee_parks_unassigned(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="review",
        assignee="reviewer",
        review_implementer=None,
        title="[sur9e#12] x",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(ctx, payload("reopened"), "d-reopened-review-reviewer")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    task = runner.tasks["t_issue_12"]
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assigns = commands(runner, "assign")
    assert len(assigns) == 1
    assert assigns[0][-1] == "none"
    assert entity.status == "open"


class _ReopenStaysAssignedRunner(StatefulKanbanRunner):
    """Leaves the card assigned after the reopen, so the post-check fires."""

    def __call__(self, argv, env, timeout=None):
        result = super().__call__(argv, env, timeout=timeout)
        if getattr(result, "returncode", 1) == 0:
            command = self._command(argv)
            if command in ("reopen-review", "assign"):
                card_id = argv[argv.index(command) + 1]
                task = self.tasks.get(card_id)
                if task is not None:
                    task["status"] = "ready"
                    task["assignee"] = "opencode"
        return result


def test_reopened_review_card_fails_closed_when_still_assigned(
    tmp_path, config_path
):
    runner = _ReopenStaysAssignedRunner()
    runner.seed(
        "t_issue_12", status="review", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(
            ctx, payload("reopened"), "d-reopened-review-still-assigned"
        )
    finally:
        ctx.close()

    assert outcome.status == "error"
    assert not any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )


def test_reopened_blocked_from_review_parks_ready_unassigned(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="blocked",
        assignee="reviewer",
        resume_status="review",
        review_implementer="opencode",
        title="[sur9e#12] x",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(
            ctx, payload("reopened"), "d-reopened-blocked-review"
        )
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    task = runner.tasks["t_issue_12"]
    assert outcome.status == "handled"
    assert task["status"] == "ready"
    assert task["assignee"] is None
    assert [argv[5] for argv in commands(runner, "unblock")] == ["t_issue_12"]
    assert [argv[5] for argv in commands(runner, "reopen-review")] == [
        "t_issue_12"
    ]
    assigns = commands(runner, "assign")
    assert len(assigns) == 1
    assert assigns[0][-1] == "none"
    assert any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )
    assert entity.status == "open"


class _NeverParksReviewRunner(StatefulKanbanRunner):
    """Leaves the card in review after every park attempt."""

    def __call__(self, argv, env, timeout=None):
        result = super().__call__(argv, env, timeout=timeout)
        if getattr(result, "returncode", 1) == 0:
            command = self._command(argv)
            if command in ("unblock", "reopen-review", "assign"):
                card_id = argv[argv.index(command) + 1]
                task = self.tasks.get(card_id)
                if task is not None:
                    task["status"] = "review"
                    task["assignee"] = "reviewer"
        return result


def test_reopened_blocked_from_review_fails_closed_when_it_never_parks(
    tmp_path, config_path
):
    runner = _NeverParksReviewRunner()
    runner.seed(
        "t_issue_12",
        status="blocked",
        assignee="reviewer",
        resume_status="review",
        review_implementer="opencode",
        title="[sur9e#12] x",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        outcome = handle(
            ctx, payload("reopened"), "d-reopened-blocked-review-loop"
        )
    finally:
        ctx.close()

    assert outcome.status == "error"
    assert not any(
        "Ready (unassigned)" in comment["text"]
        for comment in runner.comments
    )


def test_dry_run_blocked_resume_to_review_previews_without_mutation(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="blocked",
        assignee="reviewer",
        resume_status="review",
        review_implementer="opencode",
        title="[sur9e#12] x",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx, "t_issue_12", status="closed")
    try:
        handle(ctx, payload("reopened"), "d-dry-reopened-blocked-review")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    ops = [line["op"] for line in lines]
    assert "kanban.unblock" in ops
    assert "kanban.reopen_review" in ops
    assert "kanban.assign" in ops
    assigns = [line for line in lines if line["op"] == "kanban.assign"]
    assert [line["payload"]["profile"] for line in assigns] == ["none"]
    assert entity.status == "closed"
    assert runner.tasks["t_issue_12"]["status"] == "blocked"
    assert runner.tasks["t_issue_12"]["assignee"] == "reviewer"


def test_dry_run_review_reopen_previews_without_mutation(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="review", assignee="opencode", title="[sur9e#12] x"
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx, "t_issue_12", status="closed")
    try:
        handle(ctx, payload("reopened"), "d-dry-reopened-review")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    ops = [line["op"] for line in lines]
    assert "kanban.reopen_review" in ops
    assert "kanban.assign" in ops
    assigns = [line for line in lines if line["op"] == "kanban.assign"]
    assert [line["payload"]["profile"] for line in assigns] == ["none"]
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()
    assert entity.status == "closed"
    assert runner.tasks["t_issue_12"]["status"] == "review"


def test_reopened_done_creates_fresh_triager(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_old", status="done", title="[sur9e#12] old")
    runner.seed(
        "t_old_triager",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_old",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx, "t_old")
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    try:
        handle(ctx, payload("reopened"), "d-reopened-done")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    assert runner.tasks["t_old"]["status"] == "archived"
    assert [argv[5] for argv in commands(runner, "archive")] == ["t_old"]
    assert entity.card_id
    assert entity.card_id != "t_old"
    assert runner.tasks[entity.card_id]["status"] == "triage"
    assert triager != "t_old_triager"
    assert runner.tasks[triager]["status"] not in ("done", "archived")
    assert "Issue card: %s" % entity.card_id in runner.tasks[triager]["body"]
    assert (
        runner.tasks[triager]["idempotency_key"]
        == "gh:sur9e#12:triage:1"
    )
    assert generation == "1"
    assert entity.status == "open"
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"


def test_reopened_archived_card_creates_fresh_triager(tmp_path, config_path):
    """An archived card cannot be reopened: replace it, do not archive twice."""
    runner = StatefulKanbanRunner()
    runner.seed("t_old", status="archived", title="[sur9e#12] old")
    runner.seed(
        "t_old_triager",
        status="archived",
        title="triage sur9e#12",
        body="Issue card: t_old",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx, "t_old")
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    try:
        handle(ctx, payload("reopened"), "d-reopened-archived")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
    finally:
        ctx.close()

    assert commands(runner, "archive") == []
    assert entity.card_id != "t_old"
    assert runner.tasks[entity.card_id]["status"] == "triage"
    assert triager != "t_old_triager"
    assert runner.tasks[triager]["status"] not in ("done", "archived")
    assert "Issue card: %s" % entity.card_id in runner.tasks[triager]["body"]
    assert (
        runner.tasks[triager]["idempotency_key"]
        == "gh:sur9e#12:triage:1"
    )


def test_reopened_stale_done_triager_is_not_regenerated(
    tmp_path, config_path
):
    """A completed triager that named this card means triage already ran."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="triage",
        assignee="opencode",
        title="[sur9e#12] live",
    )
    runner.seed(
        "t_old_triager",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    try:
        outcome = handle(ctx, payload("reopened"), "d-reopened-stale-triager")
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    assert outcome.status == "handled"
    assert commands(runner, "create") == []
    assert triager == "t_old_triager"
    assert generation is None
    assert runner.tasks["t_issue_12"]["status"] == "ready"
    assert runner.tasks["t_issue_12"]["assignee"] is None
    assert any(
        "no new triager was created" in comment["text"]
        for comment in runner.comments
    )


def test_dry_run_done_reopen_previews_without_mutation(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_old", status="done", title="[sur9e#12] old")
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx, "t_old")
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    try:
        handle(ctx, payload("reopened"), "d-dry-reopened-done")
        unchanged_card_id = ctx.state.get_entity(
            "sur9e", "issue", 12
        ).card_id
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    ops = [line["op"] for line in lines]
    assert "kanban.archive" in ops
    assert ops.count("kanban.create") >= 1
    creates = [line for line in lines if line["op"] == "kanban.create"]
    kinds = {line["payload"]["kind"] for line in creates}
    assert kinds == {"issue", "triage"}
    triage = [line for line in creates if line["payload"]["kind"] == "triage"][0]
    assert (
        triage["payload"]["idempotency_key"] == "gh:sur9e#12:triage:1"
    )
    # No state was mutated.
    assert unchanged_card_id == "t_old"


def test_triager_brief_paths_come_from_the_package():
    """The brief's helper path is derived from the installed package, not baked in."""
    expected = str(Path(issues.__file__).resolve().parents[1] / "bin" / "gh-sync")
    assert issues.label_helper_path() == expected
    brief = issues.triager_brief(
        "sur9e", "sur9e", 12, "t_issue_12", {"title": "x", "html_url": "u"}, "/repo"
    )
    assert expected in brief
    assert brief.count(expected) == 2
    step3_lines = [
        line
        for line in brief.splitlines()
        if "post-triage" in line and "--body-file" in line
    ]
    assert len(step3_lines) == 1
    step3 = step3_lines[0]
    assert ("%s --config " % expected) in step3
    assert " post-triage " in step3
    assert brief.endswith("\n")


def test_triager_brief_never_asks_the_triager_to_move_the_issue_card(tmp_path):
    config_file = tmp_path / "cfg" / "config.yaml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text("org: example-org\n", encoding="utf-8")

    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path=str(config_file),
    )

    assert "specify_triage_task" not in brief
    assert "kanban_db" not in brief
    assert "HERMES_KANBAN_BOARD" not in brief
    assert "<<'PY'" not in brief
    assert "--config %s label sur9e 12" % config_file in brief
    assert "Do not move" in brief
    assert "promotes it to Ready" in brief
    assert "still do steps 2, 3 and 5" in brief


def test_triager_brief_renders_configured_areas_and_refusal_rule():
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        areas=("sync", "budgets", "ui"),
    )

    assert (
        "area: allowed values for this repo: sync, budgets, ui" in brief
    )
    assert (
        "The type: values are type:bug, type:feature, type:question, "
        "type:task;\n"
        "   the priority: values are priority:p0, priority:p1, priority:p2, "
        "priority:p3."
    ) in brief
    assert (
        "If the helper refuses a label, quote its stdout line verbatim in "
        "your summary; do not diagnose the interpreter or the toolchain."
    ) in brief
    assert "EXISTING labels only" not in brief
    assert "never create a label" not in brief
    assert "Never use status:*" in brief


def test_triager_brief_without_areas_says_none_configured():
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
    )

    assert "area: none configured for this repo" in brief
    assert "area: labels are refused unless they already exist" in brief


def test_triager_card_brief_uses_repo_configured_areas(tmp_path, config_path):
    runner = Runner()
    loaded = load_config(config_path)
    repos = dict(loaded.repos)
    repos["sur9e"] = RepoConfig(board="sur9e", areas=("sync", "budgets"))
    config = with_overrides(
        replace(loaded, repos=repos),
        dry_run=False,
        state_dir=tmp_path / "state",
    )
    ctx = build_context(config, runner=runner)
    try:
        handle(ctx, payload(), "d-areas")
    finally:
        ctx.close()

    triager_bodies = [
        call["body"]
        for call in runner.calls
        if call["command"] == "create"
        and call["argv"][call["argv"].index("create") + 1].startswith(
            "triage "
        )
    ]
    assert len(triager_bodies) == 1
    assert (
        "area: allowed values for this repo: sync, budgets"
        in triager_bodies[0]
    )


def _triage_create_calls(runner):
    return [
        call
        for call in runner.calls
        if call["command"] == "create"
        and call["argv"][call["argv"].index("create") + 1].startswith(
            "triage "
        )
    ]


def test_retriage_creates_new_triager_and_bumps_generation(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="triage",
        assignee="opencode",
        title="[sur9e#12] Crash on sync",
    )
    runner.seed(
        "t_old_triager",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    ctx.state.meta_set("triage_gen:sur9e#12", 2)
    transport = attach_gh(ctx, [json_response(200, payload()["issue"])])
    try:
        result = issues.retriage(ctx, "sur9e", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    creates = _triage_create_calls(runner)
    assert len(creates) == 1
    assert result["repo"] == "sur9e"
    assert result["number"] == 12
    assert result["generation"] == 3
    assert result["dry_run"] is False
    assert result["triager_card"] == triager
    assert triager and triager != "t_old_triager"
    assert (
        runner.tasks[triager]["idempotency_key"]
        == "gh:sur9e#12:triage:3"
    )
    assert generation == "3"
    assert [request.method for request in transport.requests] == ["GET"]

    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert runner.tasks["t_issue_12"]["assignee"] == "opencode"
    for call in runner.calls:
        if call["command"] in ("edit", "archive", "assign", "promote"):
            assert "t_issue_12" not in call["argv"]
    assert any(
        comment["card_id"] == "t_issue_12"
        and "Triager card:" in comment["text"]
        for comment in runner.comments
    )


def test_retriage_dry_run_makes_no_card_and_no_state_write(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] Crash")
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx, status="triage")
    ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
    ctx.state.meta_set("triage_gen:sur9e#12", 4)
    transport = attach_gh(ctx, [json_response(200, payload()["issue"])])
    try:
        result = issues.retriage(ctx, "sur9e", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    assert result == {
        "repo": "sur9e",
        "number": 12,
        "generation": 5,
        "dry_run": True,
        "triager_card": None,
        "would_create": True,
    }
    assert runner.calls == []
    assert triager == "t_old_triager"
    assert generation == "4"
    assert [request.method for request in transport.requests] == ["GET"]
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()
    gated = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert "kanban.create" in [line["op"] for line in gated]


def test_retriage_refuses_closed_issue(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    closed = dict(payload()["issue"], state="closed")
    transport = attach_gh(ctx, [json_response(200, closed)])
    try:
        with pytest.raises(issues.RetriageError) as excinfo:
            issues.retriage(ctx, "sur9e", 12)
    finally:
        ctx.close()

    assert "not open" in str(excinfo.value)
    assert _triage_create_calls(runner) == []
    assert [request.method for request in transport.requests] == ["GET"]


def test_retriage_refuses_when_no_issue_card_exists(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    transport = attach_gh(ctx, [json_response(200, payload()["issue"])])
    try:
        with pytest.raises(issues.RetriageError) as excinfo:
            issues.retriage(ctx, "sur9e", 12)
    finally:
        ctx.close()

    assert "nothing to re-triage" in str(excinfo.value)
    assert _triage_create_calls(runner) == []
    assert [request.method for request in transport.requests] == ["GET"]


def test_retriage_refuses_unmapped_repo_and_bad_number(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        with pytest.raises(issues.RetriageError):
            issues.retriage(ctx, "not-mapped", 12)
        with pytest.raises(issues.RetriageError):
            issues.retriage(ctx, "sur9e", 0)
    finally:
        ctx.close()

    assert runner.calls == []


def _brief_label_line(brief):
    for line in brief.splitlines():
        if "--config " in line and " label " in line:
            return line.strip()
    raise AssertionError("no label command line in the triager brief")


def test_triager_brief_label_command_uses_the_current_interpreter(tmp_path):
    config_path = tmp_path / "cfg.yaml"
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path=str(config_path),
    )
    line = _brief_label_line(brief)
    tokens = shlex.split(line)
    assert tokens[:2] == [sys.executable, issues.label_helper_path()]
    assert "--config %s label sur9e 12" % config_path in line


def test_quoted_interpreter_with_spaces_stays_one_token(tmp_path, monkeypatch):
    spaced = "/tmp/py with space/python3"
    # Pin the probe: this test is about quoting, not about interpreter choice.
    monkeypatch.setattr(
        issues, "interpreter_can_import_helper_deps", lambda interpreter: True
    )
    monkeypatch.setattr(issues.sys, "executable", spaced)
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path=str(tmp_path / "cfg.yaml"),
    )
    tokens = shlex.split(_brief_label_line(brief))
    assert tokens[0] == spaced


def test_rendered_label_command_runs_under_a_poisoned_path(tmp_path):
    config_path = tmp_path / "cfg.yaml"
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path=str(config_path),
    )
    tokens = shlex.split(_brief_label_line(brief))
    helper_path = issues.label_helper_path()
    helper_index = tokens.index(helper_path)
    prefix = tokens[:helper_index]

    poison = tmp_path / "poison"
    poison.mkdir()
    shim = poison / "python3"
    shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = str(poison)
    result = subprocess.run(
        prefix + [helper_path, "label", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "gh-sync label" in result.stdout
    assert "usage:" in result.stdout


def _bare_venv_python(tmp_path):
    bare_dir = tmp_path / "bare"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(bare_dir)],
        check=True,
        timeout=120,
    )
    return str(bare_dir / "bin" / "python")


def _clean_helper_env():
    """The triager worker's environment: no PYTHONPATH, no venv leak."""
    return {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}


def test_brief_label_interpreter_works_without_the_gateway_pythonpath(
    tmp_path, monkeypatch
):
    bare = _bare_venv_python(tmp_path)
    env = _clean_helper_env()
    precondition = subprocess.run(
        [bare, "-c", "import yaml"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert precondition.returncode != 0, (
        "the bare venv unexpectedly imports yaml; the box changed"
    )

    # Hermetic fallback: a throwaway $HERMES_HOME whose venv python is a wrapper
    # around this test's interpreter. The live ~/.hermes venv is irrelevant.
    hermes_home_root = tmp_path / "hermes-home"
    venv_python = hermes_home_root / "hermes-agent" / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(
        "#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(sys.executable),
        encoding="utf-8",
    )
    venv_python.chmod(0o755)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home_root))

    monkeypatch.setattr(issues.sys, "executable", bare)
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path=str(tmp_path / "cfg.yaml"),
    )
    tokens = shlex.split(_brief_label_line(brief))
    assert tokens[0] != bare
    assert tokens[0] == str(venv_python)

    probe = subprocess.run(
        [tokens[0], "-c", "import yaml, jwt"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr

    helper_path = issues.label_helper_path()
    prefix = tokens[: tokens.index(helper_path)]
    result = subprocess.run(
        prefix + [helper_path, "label", "--help"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


def test_label_helper_python_config_override_wins(monkeypatch):
    monkeypatch.setattr(
        issues, "interpreter_can_import_helper_deps", lambda interpreter: False
    )

    command = issues.label_helper_command("/some/explicit/py")
    assert shlex.split(command)[0] == "/some/explicit/py"

    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
        config_path="/tmp/cfg.yaml",
        label_python="/some/explicit/py",
    )
    assert shlex.split(_brief_label_line(brief))[0] == "/some/explicit/py"

    expanded = shlex.split(issues.label_helper_command("~/x/python3"))[0]
    assert expanded == str(Path.home() / "x" / "python3")


def test_helper_bin_prints_one_clear_line_when_deps_are_missing(tmp_path):
    bare = _bare_venv_python(tmp_path)
    result = subprocess.run(
        [bare, issues.label_helper_path(), "label", "--help"],
        env=_clean_helper_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    stderr_lines = result.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert bare in stderr_lines[0]
    assert "yaml" in stderr_lines[0]


def test_helper_bin_reraises_internal_import_errors_with_a_traceback(tmp_path):
    """A missing module inside the package is a bug, not a missing dependency.

    Build a scratch copy of the tree whose ``cli`` imports a module that does
    not exist, so only the wrapper's exception handling decides the output.
    The second half restores the clean tree and proves a genuinely missing
    third-party module still takes the one-line message path.
    """
    tree = tmp_path / "tree"
    shutil.copytree(
        Path(issues.label_helper_path()).resolve().parents[1] / "gh_kanban_sync",
        tree / "gh_kanban_sync",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (tree / "bin").mkdir()
    helper = tree / "bin" / "gh-sync"
    shutil.copy2(issues.label_helper_path(), helper)
    cli = tree / "gh_kanban_sync" / "cli.py"
    source = cli.read_text(encoding="utf-8")
    marker = "from __future__ import annotations\n"
    assert marker in source
    cli.write_text(
        source.replace(
            marker,
            marker + "from . import nonexistent_internal  # injected regression\n",
            1,
        ),
        encoding="utf-8",
    )

    internal = subprocess.run(
        [sys.executable, str(helper), "label", "--help"],
        env=_clean_helper_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert internal.returncode == 1
    assert "Traceback (most recent call last)" in internal.stderr
    assert "nonexistent_internal" in internal.stderr
    assert "needs PyYAML" not in internal.stderr

    # Control: with the package intact, the bare interpreter's missing yaml
    # must still get exactly one friendly line, not the internal-error path.
    cli.write_text(source, encoding="utf-8")
    bare = _bare_venv_python(tmp_path)
    missing = subprocess.run(
        [bare, str(helper), "label", "--help"],
        env=_clean_helper_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert missing.returncode == 2
    stderr_lines = missing.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert "yaml" in stderr_lines[0]
    assert "needs PyYAML" in stderr_lines[0]


def test_helper_dep_probe_requires_cryptography(tmp_path):
    """yaml+jwt without cryptography must not pass: auth.py needs all three."""
    fake = tmp_path / "python"
    fake.write_text(
        "#!/bin/sh\n"
        "case \"$2\" in\n"
        "    *cryptography*) exit 1 ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    assert issues.interpreter_can_import_helper_deps(str(fake)) is False


def test_card_body_truncates_at_the_limit():
    long_body = "x" * (ISSUE_BODY_LIMIT + 500)
    text = issues.card_body(
        "sur9e",
        12,
        {
            "body": long_body,
            "html_url": "u",
            "user": {"login": "octocat"},
            "labels": [],
            "state": "open",
            "updated_at": "2026-11-03T10:00:00Z",
        },
    )
    assert text.count("x") == ISSUE_BODY_LIMIT
    assert text.endswith("…(truncated)")
    assert "Labels: none" in text


def test_dry_run_previews_both_cards(tmp_path, config_path):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    try:
        handle(ctx, payload("opened"), "d-open-preview")
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    creates = [line for line in lines if line["op"] == "kanban.create"]
    assert len(creates) == 2
    kinds = {line["payload"]["kind"] for line in creates}
    assert kinds == {"issue", "triage"}
    triage = [line for line in creates if line["payload"]["kind"] == "triage"][0]
    assert triage["payload"]["title"] == "triage sur9e#12"
    assert triage["payload"]["assignee"] == "triager"
    assert triage["payload"]["parents"] == []
    assert triage["payload"]["triage"] is False
    assert "promotes it to Ready" in triage["payload"]["body"]


def test_transferred_and_deleted_comment_and_archive(tmp_path, config_path):
    runner = Runner(show_by_id={"t_issue_12": {"status": "ready"}})
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    try:
        handle(ctx, payload("transferred"), "d-transferred")
    finally:
        ctx.close()

    comments = commands(runner, "comment")
    archives = commands(runner, "archive")
    assert len(comments) == 1
    assert "Issue transferred on GitHub" in comments[0][6]
    assert len(archives) == 1

    runner2 = Runner(show_by_id={"t_issue_12": {"status": "archived"}})
    ctx2 = make_ctx(
        tmp_path, config_path, dry_run=False, runner=runner2, state_name="state2"
    )
    seed_card(ctx2)
    try:
        handle(ctx2, payload("deleted"), "d-deleted")
    finally:
        ctx2.close()

    comments2 = commands(runner2, "comment")
    assert len(comments2) == 1
    assert "Issue deleted on GitHub" in comments2[0][6]
    assert commands(runner2, "archive") == []


def test_reconcile_first_run_imports_all_open_issues_and_skips_prs(
    tmp_path, config_path
):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    items = [
        issue_item(1, updated_at="2026-11-03T10:00:00Z"),
        issue_item(2, updated_at="2026-11-03T11:00:00Z"),
        issue_item(3, pull_request={"url": "https://api.github.com/pr/3"}),
    ]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        watermark = ctx.state.meta_get("issues:synced_at:sur9e")
    finally:
        ctx.close()

    creates = commands(runner, "create")
    assert len(creates) == 4
    titles = [argv[5] for argv in creates]
    assert "[sur9e#1] Issue 1" in titles
    assert "[sur9e#2] Issue 2" in titles
    assert "triage sur9e#1" in titles
    assert "triage sur9e#2" in titles
    assert all("#3" not in title for title in titles)
    assert watermark == "2026-11-03T11:00:00Z"


def test_reconcile_twice_creates_no_duplicates(tmp_path, config_path):
    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    items = [issue_item(5)]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert len(commands(runner, "create")) == 2


def test_reconcile_closes_and_reopens_from_state(tmp_path, config_path):
    runner = Runner(show_by_id={"t_issue_5": {"status": "ready"}})
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx, "t_issue_5", number=5)
    closed = issue_item(5, state="closed", updated_at="2026-11-03T12:00:00Z")
    reopened = issue_item(5, state="open", updated_at="2026-11-03T13:00:00Z")
    attach_gh(
        ctx,
        [json_response(200, [closed]), json_response(200, [reopened])],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        issues.sync_open_issues(ctx, "example-org/sur9e")
        entity = ctx.state.get_entity("sur9e", "issue", 5)
    finally:
        ctx.close()

    completes = commands(runner, "complete")
    assert len(completes) == 1
    comments = commands(runner, "comment")
    assert any("Reopened on GitHub." in argv[6] for argv in comments)
    assert entity.status == "open"


def test_reconcile_recovers_missed_reopen_after_close(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="ready", title="[sur9e#12] x")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    closed = issue_item(12, state="closed", updated_at="2026-11-03T12:00:00Z")
    reopened = issue_item(12, state="open", updated_at="2026-11-03T13:00:00Z")
    attach_gh(
        ctx,
        [json_response(200, [closed]), json_response(200, [reopened])],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        after_close = ctx.state.get_entity("sur9e", "issue", 12)
        issues.sync_open_issues(ctx, "example-org/sur9e")
        after_reopen = ctx.state.get_entity("sur9e", "issue", 12)
        triager = ctx.state.meta_get("triage_card:sur9e#12")
    finally:
        ctx.close()

    assert after_close.status == "closed"
    assert runner.tasks["t_issue_12"]["status"] == "archived"
    assert after_reopen.status == "open"
    assert after_reopen.card_id != "t_issue_12"
    assert runner.tasks[after_reopen.card_id]["status"] == "triage"
    assert triager and triager != "" and "t_issue_12" not in triager
    assert runner.tasks[triager]["status"] not in ("done", "archived")


def test_reconcile_repairs_missing_triager_after_create_failure(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()

    def triager_create(command, argv, _runner):
        return command == "create" and argv[argv.index("create") + 1].startswith(
            "triage "
        )

    runner.fail_once(triager_create)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    items = [issue_item(5, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        failed_watermark = ctx.state.meta_get("issues:synced_at:sur9e")
        issue_cards = [
            task for task in runner.tasks.values()
            if task["title"].startswith("[sur9e#5]")
        ]
        assert len(issue_cards) == 1
        assert not any(
            task["title"].startswith("triage ") for task in runner.tasks.values()
        )

        issues.sync_open_issues(ctx, "example-org/sur9e")
        watermark = ctx.state.meta_get("issues:synced_at:sur9e")
        triager = ctx.state.meta_get("triage_card:sur9e#5")
    finally:
        ctx.close()

    assert failed_watermark is None
    assert watermark == "2026-11-03T10:00:00Z"
    triagers = [
        task for task in runner.tasks.values()
        if task["title"].startswith("triage ")
    ]
    assert len(triagers) == 1
    assert triager == triagers[0]["id"]
    issue_card_id = issue_cards[0]["id"]
    link_comments = [
        comment for comment in runner.comments
        if comment["card_id"] == issue_card_id
        and "Triager card:" in comment["text"]
    ]
    assert len(link_comments) == 1
    assert (
        len([
            task for task in runner.tasks.values()
            if task["title"].startswith("[sur9e#5]")
        ])
        == 1
    )


def test_reconcile_repairs_missing_link_comment_after_comment_failure(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()

    def link_comment(command, argv, _runner):
        return (
            command == "comment"
            and "Triager card:" in argv[argv.index("comment") + 2]
        )

    runner.fail_once(link_comment)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    items = [issue_item(5, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        failed_watermark = ctx.state.meta_get("issues:synced_at:sur9e")
        issues.sync_open_issues(ctx, "example-org/sur9e")
        watermark = ctx.state.meta_get("issues:synced_at:sur9e")
        triager = ctx.state.meta_get("triage_card:sur9e#5")
    finally:
        ctx.close()

    assert failed_watermark is None
    assert watermark == "2026-11-03T10:00:00Z"
    triagers = [
        task for task in runner.tasks.values()
        if task["title"].startswith("triage ")
    ]
    assert len(triagers) == 1
    assert triager == triagers[0]["id"]
    issue_cards = [
        task for task in runner.tasks.values()
        if task["title"].startswith("[sur9e#5]")
    ]
    assert len(issue_cards) == 1
    link_comments = [
        comment for comment in runner.comments
        if comment["card_id"] == issue_cards[0]["id"]
        and "Triager card:" in comment["text"]
    ]
    assert len(link_comments) == 1


def test_reconcile_healthy_twice_adds_no_cards_or_comments(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    items = [issue_item(5, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        first_tasks = len(runner.tasks)
        first_comments = len(runner.comments)
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert len(runner.tasks) == first_tasks == 2
    assert len(runner.comments) == first_comments


def test_reconcile_after_triage_completed_adds_no_triager(
    tmp_path, config_path
):
    """A completed triager must never be regenerated once triage is over."""
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="ready", title="[sur9e#12] done triage")
    runner.seed(
        "t_triager_done",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        first_comments = len(runner.comments)
        issues.sync_open_issues(ctx, "example-org/sur9e")
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    assert commands(runner, "create") == []
    assert first_comments == len(runner.comments) == 0
    assert triager == "t_triager_done"
    assert generation is None


def test_reconcile_triage_reentry_with_completed_triager_adds_no_triager(
    tmp_path, config_path
):
    """A core block-loop triage re-entry must not mint a new triager."""
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12",
        status="triage",
        assignee="opencode",
        title="[sur9e#12] live",
    )
    runner.seed(
        "t_triager_done",
        status="done",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    first = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    second = [issue_item(12, updated_at="2026-11-03T11:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, first), json_response(200, second)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
        issues.sync_open_issues(ctx, "example-org/sur9e")
        triager_again = ctx.state.meta_get("triage_card:sur9e#12")
        generation_again = ctx.state.meta_get("triage_gen:sur9e#12")
    finally:
        ctx.close()

    assert commands(runner, "create") == []
    assert triager == triager_again == "t_triager_done"
    assert generation is None
    assert generation_again is None
    assert runner.tasks["t_issue_12"]["status"] == "ready"
    assert runner.tasks["t_issue_12"]["assignee"] is None
    assert any(
        "no new triager was created" in comment["text"]
        for comment in runner.comments
    )


def test_reconcile_triager_done_promotes_issue_card(tmp_path, config_path):
    """A done triager promotes its issue card Ready/unassigned, no new triager."""
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed("t_triager_done", status="done", title="triage sur9e#12", body="")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert commands(runner, "create") == []
    assert park_steps(runner) == [("specify", "t_issue_12")]
    assert runner.tasks["t_issue_12"]["status"] == "ready"
    assert runner.tasks["t_issue_12"]["assignee"] is None
    assert any(
        "no new triager was created" in comment["text"]
        for comment in runner.comments
    )
    source = inspect.getsource(issues)
    assert "kanban_db" not in source
    assert "sqlite3" not in source


def test_reconcile_triager_blocked_pings_once_and_stays_in_triage(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_blocked",
        status="blocked",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        resume_status="triage",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_blocked")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        first = capsys.readouterr().out
        issues.sync_open_issues(ctx, "example-org/sur9e")
        second = capsys.readouterr().out
    finally:
        ctx.close()

    assert first.count("[#dev]") == 1
    assert (
        "[#dev] **example-org/sur9e#12**\n"
        "🚫 **Triage blocked** — triager t_triager_blocked\n"
        "- card: t_triager_blocked"
    ) in first
    assert "[#dev]" not in second
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []
    assert runner.comments == []


def test_reconcile_ready_issue_with_done_triager_does_nothing(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="ready", title="[sur9e#12] live")
    runner.seed("t_triager_done", status="done", title="triage sur9e#12", body="")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert park_steps(runner) == []
    assert runner.comments == []
    assert capsys.readouterr().out.count("[#dev]") == 0
    assert runner.tasks["t_issue_12"]["status"] == "ready"


def test_reconcile_triager_done_dry_run_records_promotion(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed("t_triager_done", status="done", title="triage sur9e#12", body="")
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert mutation_calls(runner) == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert "kanban.specify" in [line["op"] for line in lines]
    assert runner.tasks["t_issue_12"]["status"] == "triage"


def test_reconcile_unknown_triager_show_does_not_duplicate(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager",
        status="ready",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        idempotency_key="gh:sur9e#12:triage",
    )
    runner.show_responses["t_triager"] = (1, "", "transient read failure")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        triager = ctx.state.meta_get("triage_card:sur9e#12")
        generation = ctx.state.meta_get("triage_gen:sur9e#12")
        watermark = ctx.state.meta_get("issues:synced_at:sur9e")
    finally:
        ctx.close()

    assert commands(runner, "create") == []
    assert triager == "t_triager"
    assert generation is None
    assert watermark is None


def test_reconcile_reopen_unknown_state_does_not_replace_card(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    runner.seed("t_old", status="done", title="[sur9e#12] old")
    runner.show_responses["t_old"] = (1, "", "transient read failure")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx, "t_old", status="closed")
    items = [issue_item(12, updated_at="2026-11-03T13:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        failed_entity = ctx.state.get_entity("sur9e", "issue", 12)
        failed_watermark = ctx.state.meta_get("issues:synced_at:sur9e")
        failed_status = runner.tasks["t_old"]["status"]
        failed_creates = len(commands(runner, "create"))
        failed_archives = len(commands(runner, "archive"))
        failed_comments = list(runner.comments)

        runner.show_responses.pop("t_old", None)
        issues.sync_open_issues(ctx, "example-org/sur9e")
        entity = ctx.state.get_entity("sur9e", "issue", 12)
    finally:
        ctx.close()

    assert failed_status == "done"
    assert failed_entity.status == "closed"
    assert failed_entity.card_id == "t_old"
    assert failed_watermark is None
    assert failed_creates == 0
    assert failed_archives == 0
    assert any(
        "could not be read" in comment["text"]
        for comment in failed_comments
    )
    assert entity.status == "open"
    assert entity.card_id != "t_old"
    assert runner.tasks["t_old"]["status"] == "archived"
    assert runner.tasks[entity.card_id]["status"] == "triage"


def test_edited_show_failure_never_edits_body(tmp_path, config_path):
    failure_modes = {
        "rc1": (1, "", "board not found"),
        "malformed": (0, "not json at all", ""),
        "no_status": (
            0,
            json.dumps({"task": {"id": "t_issue_12"}}),
            "",
        ),
    }
    results = {}
    for path in ("webhook", "reconcile"):
        for mode, response in failure_modes.items():
            runner = StatefulKanbanRunner()
            runner.seed("t_issue_12", status="ready", title="old", body="old")
            runner.show_responses["t_issue_12"] = response
            ctx = make_ctx(
                tmp_path,
                config_path,
                dry_run=False,
                runner=runner,
                state_name="state-%s-%s" % (path, mode),
            )
            seed_card(ctx)
            ctx.state.upsert_entity(
                "sur9e",
                "issue",
                12,
                last_updated_at="2026-01-01T00:00:00Z",
            )
            runner.seed(
                "t_triager_12",
                status="ready",
                title="triage sur9e#12",
                body="Issue card: t_issue_12",
                idempotency_key="gh:sur9e#12:triage",
            )
            ctx.state.meta_set("triage_card:sur9e#12", "t_triager_12")
            ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
            ctx.state.meta_set(
                "issues:synced_at:sur9e", "2026-01-01T00:00:00Z"
            )
            item = issue_item(
                12, title="new", body="new", updated_at="2026-11-03T10:00:00Z"
            )
            if path == "reconcile":
                attach_gh(ctx, [json_response(200, [item])])
            try:
                if path == "webhook":
                    handle(
                        ctx,
                        payload(
                            "edited",
                            title="new",
                            body="new",
                            updated_at="2026-11-03T10:00:00Z",
                            changes={"body": {"from": "old"}},
                        ),
                        "d-edit-%s" % mode,
                    )
                else:
                    issues.sync_open_issues(ctx, "example-org/sur9e")
                entity = ctx.state.get_entity("sur9e", "issue", 12)
                watermark = ctx.state.meta_get("issues:synced_at:sur9e")
            finally:
                ctx.close()

            results[(path, mode)] = {
                "edits": len(commands(runner, "edit")),
                "comments": len(commands(runner, "comment")),
                "last_updated_at": entity.last_updated_at,
                "watermark": watermark,
            }

    for key, result in results.items():
        assert result["edits"] == 0, key
        assert result["comments"] == 1, key
        assert result["last_updated_at"] == "2026-01-01T00:00:00Z", key
    for mode in failure_modes:
        assert results[("reconcile", mode)]["watermark"] == (
            "2026-01-01T00:00:00Z"
        ), mode


def test_dry_run_intercepts_every_issue_path(
    tmp_path, config_path, monkeypatch
):
    tripwire = []

    def boom(*args, **kwargs):
        tripwire.append((args, kwargs))
        raise AssertionError("side effect in dry-run")

    monkeypatch.setattr(subprocess, "run", boom)

    runner = Runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    attach_gh(
        ctx,
        [json_response(200, [issue_item(7)])],
    )
    try:
        events = [
            payload("opened", number=12),
            payload("edited", number=13),
            payload("labeled", number=14, label="type:bug"),
            payload("closed", number=15, state="closed"),
            payload("reopened", number=16),
            payload("transferred", number=17),
        ]
        for index, data in enumerate(events):
            router.handle_event(ctx, "issues", data, "d-dry-%s" % index)
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert tripwire == []
    assert all(
        call["command"] in {"show", "list"} for call in runner.calls
    )

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert lines
    for line in lines:
        assert line["op"].startswith("kanban.") or line["op"] == "discord.send"
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


# -- live throwaway-home proof ---------------------------------------


def run_cli(argv, env, timeout=300):
    proc = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    assert proc.returncode == 0, "%s failed: %s" % (argv, proc.stderr[-2000:])
    return proc


def _assert_real_root_observable(root):
    """Fail closed when the resolved root has no readable Kanban board.

    An empty live-board snapshot compares two empty homes and proves nothing, so
    a sanitized ``HOME`` (or a wrong ``HERMES_REAL_HOME``) must not silently turn
    a live isolation test into a vacuous check. Returns the board paths.
    """
    return assert_real_hermes_root(root)


def _real_hermes_root():
    """The operator's real Hermes root, even from a sanitized process env.

    Live-board snapshots must fingerprint the real boards. If ``Path.home()`` is
    redirected (or ``HOME`` is unset) by a reviewer/worker profile, the snapshot
    would silently compare two empty homes and prove nothing. ``HERMES_REAL_HOME``
    is the explicit escape hatch for those sanitized runs; otherwise use the
    process home. The resolved root must expose a readable board, or this fails
    closed (see :func:`_assert_real_root_observable`).
    """
    return real_hermes_root()


def _live_board_roots(live_root=None):
    """Every path a throwaway temp DB must not equal or sit inside.

    Covers the root DB, the whole real kanban tree (``boards/`` and the
    ``current`` pointer live under it), and every named real board DB. The tree
    entry is what rejects a temp DB dropped beside real boards.
    """
    root = Path(live_root) if live_root is not None else _real_hermes_root()
    roots = [root / "kanban.db", root / "kanban"]
    roots.extend(Path(path) for path in board_db_paths(root))
    return roots


def _assert_temp_board_db_isolated(db_path, home, live_root=None):
    """Prove a temp board DB is inside *home* and collides with no live board.

    This replaces a substring ban (``str(Path.home() / ".hermes") not in
    resolved``) that rejected legitimate reviewer-profile scratch paths: pytest
    basetemps can live under the ``~/.hermes`` ancestor, so a throwaway home
    nested there is safe and must be allowed. Exact resolved containment plus a
    collision check against :func:`_live_board_roots` still rejects anything
    that would touch a real board.
    """
    resolved_db = Path(db_path).resolve()
    resolved_home = Path(home).resolve()
    try:
        resolved_db.relative_to(resolved_home)
    except ValueError:
        raise AssertionError(
            "temp board DB %s is not inside throwaway home %s"
            % (resolved_db, resolved_home)
        )
    for live in _live_board_roots(live_root):
        live_resolved = Path(live).resolve()
        if resolved_db == live_resolved:
            raise AssertionError(
                "temp board DB %s collides with live path %s"
                % (resolved_db, live_resolved)
            )
        try:
            resolved_db.relative_to(live_resolved)
        except ValueError:
            continue
        raise AssertionError(
            "temp board DB %s sits inside live path %s"
            % (resolved_db, live_resolved)
        )


def since_honouring_response(items):
    """An ``attach_gh`` response that honours ``?since=`` like the issues API.

    Returning every item regardless of ``since`` would fake an empty delta by
    accident; this helper filters on ``updated_at`` so a below-watermark issue
    genuinely is not returned.
    """

    def respond(method, url, headers, body):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        since = (query.get("since") or [None])[0]
        selected = [
            item
            for item in items
            if since is None or (item.get("updated_at") or "") >= since
        ]
        return json_response(200, selected)

    return respond


def _seed_done_triager(runner, number=12, repo="sur9e", triager="t_triager_done"):
    runner.seed("t_issue_%s" % number, status="triage", title="[%s#%s] live" % (repo, number))
    runner.seed(
        triager,
        status="done",
        title="triage %s#%s" % (repo, number),
        body="Issue card: t_issue_%s" % number,
    )


def test_reconcile_promotes_done_triager_below_sync_watermark(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    _seed_done_triager(runner)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    ctx.state.meta_set("issues:synced_at:sur9e", "2026-11-04T10:00:00Z")
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    transport = attach_gh(ctx, [since_honouring_response(items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert any("since=2026-11-04" in request.url for request in transport.requests)
    assert runner.tasks["t_issue_12"]["status"] == "ready"
    assert runner.tasks["t_issue_12"]["assignee"] is None
    assert park_steps(runner) == [("specify", "t_issue_12")]
    assert commands(runner, "create") == []

    # Control: an older watermark means the fake really returns the issue, and
    # the delta path promotes it too (so the fake is not just swallowing since).
    control_runner = StatefulKanbanRunner()
    _seed_done_triager(control_runner)
    control = make_ctx(
        tmp_path, config_path, dry_run=False, runner=control_runner,
        state_name="state-control",
    )
    seed_card(control)
    control.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    control.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    control.state.meta_set("issues:synced_at:sur9e", "2026-11-01T10:00:00Z")
    control_transport = attach_gh(
        control, [since_honouring_response(items)]
    )
    try:
        issues.sync_open_issues(control, "example-org/sur9e")
    finally:
        control.close()

    assert any(
        "since=2026-11-01" in request.url
        for request in control_transport.requests
    )
    assert control_runner.tasks["t_issue_12"]["status"] == "ready"
    assert control_runner.tasks["t_issue_12"]["assignee"] is None
    assert park_steps(control_runner) == [("specify", "t_issue_12")]
    assert commands(control_runner, "create") == []


def test_reconcile_archived_triager_after_transient_read_never_promotes(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_archived",
        status="archived",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
    )
    runner.fail_once(
        lambda command, argv, _: command == "show"
        and argv[-2] == "t_triager_archived"
    )
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]

    outputs = []
    for n in range(2):
        ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
        if n == 0:
            seed_card(ctx)
            ctx.state.meta_set("triage_card:sur9e#12", "t_triager_archived")
            ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
        attach_gh(ctx, [json_response(200, items)])
        try:
            issues.sync_open_issues(ctx, "example-org/sur9e")
        finally:
            ctx.close()
        outputs.append(capsys.readouterr().out)

    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert sum(out.count("[#dev]") for out in outputs) == 1


def test_reconcile_running_then_archived_triager_never_promotes(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager",
        status="running",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
    )
    changed = False

    def adapter_runner(argv, env, timeout=None):
        nonlocal changed
        result = runner(argv, env, timeout=timeout)
        if (
            not changed
            and runner._command(argv) == "show"
            and argv[-2] == "t_triager"
        ):
            runner.tasks["t_triager"]["status"] = "archived"
            changed = True
        return result

    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]

    outputs = []
    for n in range(2):
        ctx = make_ctx(
            tmp_path, config_path, dry_run=False, runner=adapter_runner
        )
        if n == 0:
            seed_card(ctx)
            ctx.state.meta_set("triage_card:sur9e#12", "t_triager")
            ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
        attach_gh(ctx, [json_response(200, items)])
        try:
            issues.sync_open_issues(ctx, "example-org/sur9e")
        finally:
            ctx.close()
        outputs.append(capsys.readouterr().out)

    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert sum(out.count("[#dev]") for out in outputs) == 1


@pytest.mark.parametrize(
    "triager_status", ["archived", "blocked", "scheduled", "running", None]
)
def test_promote_issue_card_refuses_non_done_status(
    tmp_path, config_path, triager_status
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    board = ctx.config.board_for("sur9e")
    seed_card(ctx)
    try:
        promoted = issues._promote_issue_card(
            ctx,
            "sur9e",
            board,
            12,
            "t_issue_12",
            triager_id="t_triager",
            triager_status=triager_status,
        )
    finally:
        ctx.close()

    assert promoted is False
    assert runner.calls == []
    assert runner.comments == []


def test_only_one_helper_promotes_issue_cards_from_triage():
    tree = ast.parse(Path(issues.__file__).read_text(encoding="utf-8"))
    called = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = set()
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
        called[node.name] = names

    park_callers = {
        name
        for name, names in called.items()
        if "_park_ready_unassigned" in names
    }
    promote_callers = {
        name
        for name, names in called.items()
        if "_promote_issue_card" in names
    }

    # Both allowlisted non-triage exits are documented in the module:
    # ``_reopen_issue`` parks a card that is NOT in Triage (reopen semantics),
    # and ``_close_issue`` specifies then completes (authorized by the GitHub
    # close event; the card never ends Ready).
    assert park_callers == {"_promote_issue_card", "_reopen_issue"}
    assert promote_callers == {"_apply_triager_outcome"}
    assert "_park_ready_unassigned" not in called["sync_open_issues"]
    assert "_promote_issue_card" not in called["sync_open_issues"]


def test_reconcile_delta_promotes_done_triager_once(tmp_path, config_path):
    runner = StatefulKanbanRunner()
    _seed_done_triager(runner)
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]

    for n in range(2):
        ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
        if n == 0:
            seed_card(ctx)
            ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
            ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
        attach_gh(ctx, [json_response(200, items)])
        try:
            issues.sync_open_issues(ctx, "example-org/sur9e")
        finally:
            ctx.close()

    assert runner.tasks["t_issue_12"]["status"] == "ready"
    assert runner.tasks["t_issue_12"]["assignee"] is None
    assert park_steps(runner) == [("specify", "t_issue_12")]
    assert commands(runner, "create") == []


def test_reconcile_backfills_seven_done_and_one_blocked_after_context_restart(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    for number in range(1, 9):
        runner.seed(
            "t_issue_%s" % number,
            status="triage",
            title="[sur9e#%s] live" % number,
        )
    for number in range(1, 8):
        runner.seed(
            "t_triager_%s" % number,
            status="done",
            title="triage sur9e#%s" % number,
            body="Issue card: t_issue_%s" % number,
        )
    runner.seed(
        "t_triager_8",
        status="blocked",
        title="triage sur9e#8",
        body="Issue card: t_issue_8",
        resume_status="triage",
    )

    items = [
        issue_item(number, updated_at="2026-11-03T10:00:00Z")
        for number in range(1, 9)
    ]

    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    for number in range(1, 9):
        seed_card(ctx, "t_issue_%s" % number, number=number)
        ctx.state.meta_set(
            "triage_card:sur9e#%s" % number, "t_triager_%s" % number
        )
    ctx.state.meta_set("issues:synced_at:sur9e", "2026-11-04T10:00:00Z")
    attach_gh(
        ctx,
        [
            since_honouring_response(items),
            since_honouring_response(items),
        ],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()
    first = capsys.readouterr().out

    restarted = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    attach_gh(restarted, [since_honouring_response(items)])
    try:
        issues.sync_open_issues(restarted, "example-org/sur9e")
    finally:
        restarted.close()
    second = capsys.readouterr().out

    assert first.count("[#dev]") == 1
    assert "[#dev]" not in second
    for number in range(1, 8):
        task = runner.tasks["t_issue_%s" % number]
        assert task["status"] == "ready"
        assert task["assignee"] is None
    assert runner.tasks["t_issue_8"]["status"] == "triage"
    assert not [step for step in park_steps(runner) if step[1] == "t_issue_8"]
    assert commands(runner, "create") == []


def _seed_archived_triager(runner, number=12, repo="sur9e"):
    runner.seed(
        "t_issue_%s" % number, status="triage", title="[%s#%s] live" % (repo, number)
    )
    runner.seed(
        "t_triager_archived",
        status="archived",
        title="triage %s#%s" % (repo, number),
        body="Issue card: t_issue_%s" % number,
    )


def test_reconcile_archived_triager_notifies_once(tmp_path, config_path, capsys):
    runner = StatefulKanbanRunner()
    _seed_archived_triager(runner)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_archived")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(
        ctx,
        [json_response(200, items), json_response(200, items)],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        first = capsys.readouterr().out
        issues.sync_open_issues(ctx, "example-org/sur9e")
        second = capsys.readouterr().out
    finally:
        ctx.close()

    assert first.count("[#dev]") == 1
    assert (
        "[#dev] **example-org/sur9e#12**\n"
        "🚫 **Triage archived** — triager t_triager_archived\n"
        "- card: t_triager_archived"
    ) in first
    assert "[#dev]" not in second
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []


def test_reopened_webhook_does_not_promote_archived_triager(
    tmp_path, config_path
):
    runner = StatefulKanbanRunner()
    _seed_archived_triager(runner)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_archived")
    try:
        outcome = handle(ctx, payload("reopened"), "d-reopened-archived-triager")
    finally:
        ctx.close()

    assert outcome.status == "handled", outcome.errors
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []


def test_reconcile_archived_triager_below_watermark_notifies_once(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    _seed_archived_triager(runner)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_archived")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    ctx.state.meta_set("issues:synced_at:sur9e", "2026-11-04T10:00:00Z")
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    transport = attach_gh(
        ctx,
        [
            since_honouring_response(items),
            since_honouring_response(items),
        ],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        first = capsys.readouterr().out
        issues.sync_open_issues(ctx, "example-org/sur9e")
        second = capsys.readouterr().out
    finally:
        ctx.close()

    assert any("since=2026-11-04" in request.url for request in transport.requests)
    assert first.count("[#dev]") == 1
    assert "[#dev]" not in second
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []


# The pytest process's sys.path insert does not cross a process boundary, so the
# child must put the hermes-agent core on its own path before importing it.
_CORE_PREAMBLE = """
import sys
from pathlib import Path
sys.path.insert(0, %r)
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
""".strip()


def run_core_helper(snippet, env, argv_extra=(), timeout=180):
    """Run a direct-core fixture step in a scrubbed, bounded subprocess.

    The pytest process may itself be a worker/delegated child: an inherited
    ``HERMES_DELEGATED_CHILD_CONTEXT`` marker fences every in-process Kanban
    mutation (``_assert_not_delegated_child_mutation``) and hands out ``mode=ro``
    connections, which breaks fixture setup before product code ever runs.
    ``scrubbed_env(home)`` drops that marker for the child, while ``timeout``
    bounds a hung core so a bad fixture cannot wedge the run.
    """
    proc = subprocess.run(
        [sys.executable, "-c", snippet, *argv_extra],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, "core helper failed: %s" % proc.stderr[-2000:]
    return proc


@pytest.mark.live
@pytest.mark.skipif(
    shutil.which("hermes") is None, reason="hermes binary not found"
)
def test_live_throwaway_home_proves_isolation(tmp_path, make_hermes_home):
    home = make_hermes_home()
    env = scrubbed_env(home)
    slug = "c2iso%s" % uuid.uuid4().hex[:8]

    before = snapshot_live_boards(_real_hermes_root())
    print("live boards before:", json.dumps(before, sort_keys=True))

    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", slug], env)
    run_cli(
        ["hermes", "kanban", "--board", slug, "create", "isolation proof"],
        env,
    )

    board_db = home / "kanban" / "boards" / slug / "kanban.db"
    assert board_db.exists()
    _assert_temp_board_db_isolated(board_db, home)

    conn = sqlite3.connect("file:%s?mode=ro" % board_db, uri=True)
    try:
        count = int(
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        )
        titles = [
            row[0]
            for row in conn.execute("SELECT title FROM tasks").fetchall()
        ]
    finally:
        conn.close()
    assert count >= 1
    assert any("isolation proof" in (title or "") for title in titles)

    after = snapshot_live_boards(_real_hermes_root())
    print("live boards after:", json.dumps(after, sort_keys=True))
    print(
        "live boards unchanged:",
        before == after,
        "counts:",
        sum(1 for value in before.values() if value is not None),
    )
    assert after == before
    # The stray live isolationdb board is operator cleanup only; never touch it.
    assert before.get(str(_real_hermes_root() / "kanban.db")) == (
        after.get(str(_real_hermes_root() / "kanban.db"))
    )


def test_temp_board_db_isolation_rule_allows_nested_scratch_rejects_live_and_sibling(
    tmp_path,
):
    """The isolation rule allows profile-local scratch but never a live board.

    Reviewer basetemps can nest under the real ``~/.hermes`` ancestor; the old
    substring ban rejected those. Exact containment must allow them while still
    rejecting the real root DB, a real board DB, a sibling scratch home, and any
    temp DB outside the throwaway home.
    """
    live_root = tmp_path / "live-hermes"
    live_db = live_root / "kanban.db"
    live_board_db = live_root / "kanban" / "boards" / "sur9e" / "kanban.db"
    live_db.parent.mkdir(parents=True, exist_ok=True)
    live_board_db.parent.mkdir(parents=True, exist_ok=True)
    live_db.write_bytes(b"")
    live_board_db.write_bytes(b"")

    scratch_home = (
        live_root
        / "profiles"
        / "reviewer"
        / "cache"
        / "scratch"
        / "run"
        / "hermes-home"
    )
    scratch_db = (
        scratch_home / "kanban" / "boards" / "c2iso1234" / "kanban.db"
    )
    scratch_db.parent.mkdir(parents=True, exist_ok=True)
    scratch_db.write_bytes(b"")

    # Case: nested reviewer-profile scratch under the ~/.hermes ancestor.
    _assert_temp_board_db_isolated(scratch_db, scratch_home, live_root)

    sibling_home = (
        live_root
        / "profiles"
        / "reviewer"
        / "cache"
        / "scratch"
        / "other"
        / "hermes-home"
    )
    sibling_db = (
        sibling_home / "kanban" / "boards" / "c2iso9999" / "kanban.db"
    )
    outside_db = (
        tmp_path
        / "outside"
        / "hermes-home"
        / "kanban"
        / "boards"
        / "c2iso0000"
        / "kanban.db"
    )

    reject_cases = [
        ("live root DB", live_db, live_root),
        ("live board DB", live_board_db, live_root),
        ("sibling scratch DB", sibling_db, scratch_home),
        ("outside temp DB", outside_db, scratch_home),
    ]
    for label, db_path, home in reject_cases:
        with pytest.raises(AssertionError) as excinfo:
            _assert_temp_board_db_isolated(db_path, home, live_root)
        assert str(Path(db_path).resolve()) in str(excinfo.value), (
            "case %r must reject %s: %s" % (label, db_path, excinfo.value)
        )


def test_real_hermes_root_fails_closed_without_readable_boards(
    tmp_path, monkeypatch
):
    """An empty real root must fail closed, not compare two empty homes.

    Regression for the vacuous-snapshot hole: with ``HOME`` sanitized and no
    ``HERMES_REAL_HOME``, the default isolation check used to pass while
    snapshotting nothing.
    """
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.delenv("HERMES_REAL_HOME", raising=False)

    expected_root = (empty_home / ".hermes").resolve()
    with pytest.raises(AssertionError) as excinfo:
        _real_hermes_root()
    message = str(excinfo.value)
    assert str(expected_root) in message
    assert "HERMES_REAL_HOME" in message

    home = empty_home / ".hermes" / "throwaway" / "hermes-home"
    db = home / "kanban" / "boards" / "board1" / "kanban.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")
    with pytest.raises(AssertionError) as excinfo:
        _assert_temp_board_db_isolated(db, home)
    assert str(excinfo.value) == message

    real_home = tmp_path / "fake-real-home"
    board = real_home / ".hermes" / "kanban" / "boards" / "board1" / "kanban.db"
    board.parent.mkdir(parents=True)
    conn = sqlite3.connect(board)
    try:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_REAL_HOME", str(real_home))

    assert Path(_real_hermes_root()).resolve() == (real_home / ".hermes").resolve()


@pytest.mark.live
@pytest.mark.skipif(
    shutil.which("hermes") is None, reason="hermes binary not found"
)
@pytest.mark.skipif(
    not (
        Path(
            os.environ.get(
                "HERMES_AGENT_ROOT",
                Path.home() / ".hermes" / "hermes-agent",
            )
        )
        / "hermes_cli"
    ).is_dir(),
    reason="hermes-agent core is not available",
)
def test_live_specify_and_complete_real_core(tmp_path, make_hermes_home):
    """The specify snippet must import the real core without PYTHONPATH help."""
    home = make_hermes_home()
    env = scrubbed_env(home)
    slug = "c2spec%s" % uuid.uuid4().hex[:8]

    before = snapshot_live_boards()
    print("live boards before:", json.dumps(before, sort_keys=True))

    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", slug], env)

    adapter = KanbanAdapter(home, dry_run=False)
    created = adapter.create_card(
        "sur9e",
        77,
        kind="issue",
        title="[sur9e#77] live specify",
        body="live specify body",
        board=slug,
        triage=True,
    )
    card_id = created["id"]

    state = adapter.show(card_id, board=slug)["task"]
    assert state["status"] == "triage"

    with pytest.raises(KanbanError):
        adapter.complete(card_id, board=slug, summary="must refuse triage")

    specified = adapter.specify_triage_card(card_id, board=slug, repo="sur9e")
    assert specified["promoted"] is True

    adapter.complete(card_id, board=slug, summary="completed by live test")
    final = adapter.show(card_id, board=slug)["task"]
    assert final["status"] == "done"

    after = snapshot_live_boards()
    print("live boards after:", json.dumps(after, sort_keys=True))
    assert after == before


LIVE_REOPEN_STATES = (
    "triage_reentry",
    "ready_assigned",
    "blocked_from_ready",
    "blocked_from_review",
    "review_null_implementer",
    "review_assigned",
    "scheduled",
    "todo",
    "block_loop_triage",
    "triage_first_pass",
)


def _live_board_row(db_path, sql, params=()):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _live_task_state(db_path, card_id):
    row = _live_board_row(
        db_path, "SELECT status, assignee FROM tasks WHERE id = ?", (card_id,)
    )
    assert row is not None
    return row["status"], row["assignee"]


def _live_comment_bodies(db_path, card_id):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id",
                (card_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _live_cli_json(argv, env):
    return json.loads(run_cli(argv, env).stdout)


def _live_create(env, slug, title, *extra):
    return _live_cli_json(
        ["hermes", "kanban", "--board", slug, "create", title, *extra, "--json"],
        env,
    )["id"]


def _live_reopen_ctx(home, tmp_path, config_path, slug, monkeypatch):
    from gh_kanban_sync.context import build_context

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    loaded = load_config(config_path)
    config = replace(
        loaded,
        dry_run=False,
        state_dir_override=str(tmp_path / "state"),
        repos={**loaded.repos, "sur9e": RepoConfig(board=slug)},
    )
    ctx = build_context(config)
    ctx.notify_fn = lambda *args, **kwargs: None
    return ctx, home


@pytest.mark.live
@pytest.mark.skipif(
    shutil.which("hermes") is None, reason="hermes binary not found"
)
@pytest.mark.skipif(
    not (
        Path(
            os.environ.get(
                "HERMES_AGENT_ROOT",
                Path.home() / ".hermes" / "hermes-agent",
            )
        )
        / "hermes_cli"
    ).is_dir(),
    reason="hermes-agent core is not available",
)
@pytest.mark.parametrize("state_name", LIVE_REOPEN_STATES)
def test_live_reopened_all_states_park_ready_unassigned(
    tmp_path, config_path, monkeypatch, state_name, make_hermes_home
):
    """Real core + real CLI: every reopened starting state parks ready/NULL.

    ``triage_first_pass`` is the one deliberate non-parking case: with no
    stored triager, the reopened handler creates one and the issue card stays
    in Triage.
    """
    home = make_hermes_home()
    env = scrubbed_env(home)
    slug = "c2mat%s" % uuid.uuid4().hex[:8]
    db_path = home / "kanban" / "boards" / slug / "kanban.db"

    before = snapshot_live_boards(_real_hermes_root())
    print("live boards before:", json.dumps(before, sort_keys=True))

    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", slug], env)

    ctx, _ = _live_reopen_ctx(home, tmp_path, config_path, slug, monkeypatch)
    try:
        agent_root = Path(
            os.environ.get(
                "HERMES_AGENT_ROOT", Path.home() / ".hermes" / "hermes-agent"
            )
        )
        if str(agent_root) not in sys.path:
            sys.path.insert(0, str(agent_root))

        number = 12
        if state_name == "triage_reentry":
            card_id = _live_create(
                env,
                slug,
                "[sur9e#12] triage reentry",
                "--triage",
                "--assignee",
                "opencode",
            )
            triager_id = _live_create(
                env,
                slug,
                "triage sur9e#12",
                "--body",
                "Issue card: %s" % card_id,
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "complete",
                    triager_id,
                    "--summary",
                    "triaged",
                ],
                env,
            )
            ctx.state.meta_set("triage_card:sur9e#12", triager_id)
            expected = ("triage", "opencode")

        elif state_name == "ready_assigned":
            card_id = _live_create(
                env, slug, "[sur9e#12] ready assigned", "--assignee", "opencode"
            )
            expected = ("ready", "opencode")

        elif state_name == "blocked_from_ready":
            card_id = _live_create(
                env, slug, "[sur9e#12] blocked from ready", "--assignee", "opencode"
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "block",
                    card_id,
                    "--kind",
                    "needs_input",
                ],
                env,
            )
            expected = ("blocked", "opencode")

        elif state_name == "blocked_from_review":
            card_id = _live_create(
                env, slug, "[sur9e#12] blocked from review", "--assignee", "opencode"
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "request-review",
                    card_id,
                    "--reviewer",
                    "reviewer",
                    "--summary",
                    "implemented",
                ],
                env,
            )
            claim = run_core_helper(
                _CORE_PREAMBLE % str(agent_root)
                + """
card_id, db_path = sys.argv[1], Path(sys.argv[2])
with kbc.connect_closing(db_path=db_path) as conn:
    claimed = kb.claim_review_task(conn, card_id, claimer="c2-live-matrix")
    assert claimed is not None, "claim_review_task returned None"
print("claimed", card_id)
""",
                scrubbed_env(home),
                (card_id, str(db_path)),
            )
            assert "claimed %s" % card_id in claim.stdout
            # Re-read the board so a silent child no-op cannot pass: a
            # successful claim leaves review, opens the run, and pins the lock.
            claimed_row = _live_board_row(
                db_path,
                "SELECT status, assignee, claim_lock FROM tasks WHERE id = ?",
                (card_id,),
            )
            assert claimed_row is not None
            assert claimed_row["status"] == "running"
            assert claimed_row["claim_lock"] == "c2-live-matrix"
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "block",
                    card_id,
                    "--kind",
                    "needs_input",
                ],
                env,
            )
            event = _live_board_row(
                db_path,
                "SELECT kind, payload FROM task_events WHERE task_id = ? "
                "AND kind IN ('blocked', 'block_loop_detected') "
                "ORDER BY id DESC LIMIT 1",
                (card_id,),
            )
            assert event is not None and event["kind"] == "blocked"
            assert json.loads(event["payload"])["source_status"] == "review"
            expected = ("blocked", "reviewer")

        elif state_name == "review_null_implementer":
            card_id = _live_create(
                env, slug, "[sur9e#12] review null", "--assignee", "opencode"
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "request-review",
                    card_id,
                    "--reviewer",
                    "reviewer",
                    "--summary",
                    "implemented",
                ],
                env,
            )
            run_cli(
                ["hermes", "kanban", "--board", slug, "assign", card_id, "none"],
                env,
            )
            expected = ("review", None)

        elif state_name == "review_assigned":
            card_id = _live_create(
                env, slug, "[sur9e#12] review assigned", "--assignee", "opencode"
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "request-review",
                    card_id,
                    "--reviewer",
                    "reviewer",
                    "--summary",
                    "implemented",
                ],
                env,
            )
            expected = ("review", "reviewer")

        elif state_name == "scheduled":
            card_id = _live_create(
                env, slug, "[sur9e#12] scheduled", "--assignee", "opencode"
            )
            run_cli(
                ["hermes", "kanban", "--board", slug, "schedule", card_id],
                env,
            )
            expected = ("scheduled", "opencode")

        elif state_name == "todo":
            parent_id = _live_create(env, slug, "[sur9e#12] parent")
            card_id = _live_create(
                env, slug, "[sur9e#12] todo child", "--parent", parent_id
            )
            assert _live_task_state(db_path, card_id)[0] == "todo"
            # Core ``promote_task`` refuses a todo card while a parent is open,
            # and both ``complete_task``/``archive_task`` recompute children and
            # would promote this one out of todo. Mark the parent terminal in
            # the board DB directly so the child keeps its todo start state and
            # the shipped promote transition can still run.
            run_core_helper(
                _CORE_PREAMBLE % str(agent_root)
                + """
parent_id, db_path = sys.argv[1], Path(sys.argv[2])
with kbc.connect_closing(db_path=db_path) as conn:
    conn.execute(
        "UPDATE tasks SET status = 'done' WHERE id = ?",
        (parent_id,),
    )
    conn.commit()
print("parent done", parent_id)
""",
                scrubbed_env(home),
                (parent_id, str(db_path)),
            )
            # Re-read so a silent child no-op cannot pass: the parent must now
            # be terminal or the child would not keep its todo start state.
            parent_row = _live_board_row(
                db_path,
                "SELECT status FROM tasks WHERE id = ?",
                (parent_id,),
            )
            assert parent_row is not None and parent_row["status"] == "done"
            expected = ("todo", None)

        elif state_name == "block_loop_triage":
            card_id = _live_create(
                env, slug, "[sur9e#12] block loop", "--assignee", "opencode"
            )
            for command in ("block", "unblock", "block"):
                argv = ["hermes", "kanban", "--board", slug, command, card_id]
                if command == "block":
                    argv += ["--kind", "needs_input"]
                run_cli(argv, env)
            event = _live_board_row(
                db_path,
                "SELECT kind FROM task_events WHERE task_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (card_id,),
            )
            assert event is not None and event["kind"] == "block_loop_detected"
            # A block-loop re-entry is always after an earlier triage, so the
            # completed triager that named this card is still the stored one.
            triager_id = _live_create(
                env,
                slug,
                "triage sur9e#12",
                "--body",
                "Issue card: %s" % card_id,
            )
            run_cli(
                [
                    "hermes",
                    "kanban",
                    "--board",
                    slug,
                    "complete",
                    triager_id,
                    "--summary",
                    "triaged",
                ],
                env,
            )
            ctx.state.meta_set("triage_card:sur9e#12", triager_id)
            expected = ("triage", "opencode")

        elif state_name == "triage_first_pass":
            card_id = _live_create(env, slug, "[sur9e#12] first triage", "--triage")
            expected = ("triage", None)

        else:  # pragma: no cover - the parametrization is fixed above
            raise AssertionError("unknown state %r" % (state_name,))

        assert _live_task_state(db_path, card_id) == expected

        ctx.state.set_card(
            "sur9e", "issue", number, card_id, slug, status="closed"
        )
        outcome = router.handle_event(
            ctx,
            "issues",
            payload(
                "reopened",
                number=number,
                repo="sur9e",
                updated_at="2026-11-03T12:00:00Z",
            ),
            "d-live-%s" % state_name,
        )
        assert outcome.status == "handled", outcome.errors

        status, assignee = _live_task_state(db_path, card_id)
        comments = _live_comment_bodies(db_path, card_id)
        if state_name == "triage_first_pass":
            assert status == "triage"
            conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
            try:
                triagers = conn.execute(
                    "SELECT id, body, assignee, status FROM tasks "
                    "WHERE title = ?",
                    ("triage sur9e#12",),
                ).fetchall()
            finally:
                conn.close()
            assert len(triagers) == 1
            triager_id, body, triager_assignee, triager_status = triagers[0]
            assert "Issue card: %s" % card_id in body
            assert triager_assignee == "triager"
            assert triager_status not in ("done", "archived")
            assert ctx.state.meta_get("triage_card:sur9e#12") == triager_id
            assert any(
                "Card stays in Triage" in text for text in comments
            )
        else:
            assert status == "ready"
            assert assignee is None
            assert any(
                "Ready (unassigned)" in text for text in comments
            ), comments
    finally:
        ctx.close()

    after = snapshot_live_boards(_real_hermes_root())
    print("live boards after:", json.dumps(after, sort_keys=True))
    print("live boards unchanged:", before == after)
    assert after == before


def test_blocked_then_archived_triager_notifies_once_across_contexts(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_one",
        status="blocked",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        resume_status="triage",
    )
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]

    def run_pass():
        ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
        seed_card(ctx)
        ctx.state.meta_set("triage_card:sur9e#12", "t_triager_one")
        ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
        attach_gh(ctx, [json_response(200, items)])
        try:
            issues.sync_open_issues(ctx, "example-org/sur9e")
        finally:
            ctx.close()
        return capsys.readouterr().out

    first = run_pass()
    check = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        assert check.state.meta_get("triage_notified:sur9e#12") == (
            "t_triager_one"
        ), "the unified key must record the first notification"
        assert (
            check.state.meta_get("triage_blocked_pinged:sur9e#12") is None
        ), "the unified key, not the legacy key, must be written"
    finally:
        check.close()
    runner.tasks["t_triager_one"]["status"] = "archived"
    second = run_pass()
    third = run_pass()

    assert first.count("[#dev]") == 1, first
    assert "[#dev]" not in second, second
    assert "[#dev]" not in third, third
    assert (
        first.count("[#dev]")
        + second.count("[#dev]")
        + third.count("[#dev]")
        == 1
    ), "one blocked-then-archived card must notify exactly once"
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []


def test_replacement_triager_gets_one_first_notification(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_a",
        status="archived",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
    )
    runner.seed(
        "t_triager_b",
        status="blocked",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
        resume_status="triage",
    )
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]

    def run_pass(triager_id):
        ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
        seed_card(ctx)
        ctx.state.meta_set("triage_card:sur9e#12", triager_id)
        ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
        attach_gh(ctx, [json_response(200, items)])
        try:
            issues.sync_open_issues(ctx, "example-org/sur9e")
        finally:
            ctx.close()
        return capsys.readouterr().out

    first = run_pass("t_triager_a")
    second = run_pass("t_triager_b")
    third = run_pass("t_triager_b")

    assert first.count("[#dev]") == 1, first
    assert second.count("[#dev]") == 1, second
    assert "[#dev]" not in third, third
    assert (
        first.count("[#dev]") + second.count("[#dev]") + third.count("[#dev]")
        == 2
    ), "a replacement triager gets exactly one first notification"
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []


def test_legacy_blocked_pinged_key_suppresses_archived_notification(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_legacy",
        status="archived",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_legacy")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    ctx.state.meta_set(
        "triage_blocked_pinged:sur9e#12", "t_triager_legacy"
    )
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [json_response(200, items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
    finally:
        ctx.close()

    assert capsys.readouterr().out.count("[#dev]") == 0, (
        "state written by the deployed build must stay silent on upgrade"
    )
    check = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    try:
        assert check.state.meta_get("triage_notified:sur9e#12") is None, (
            "an already-silenced card must not be re-recorded under the new key"
        )
    finally:
        check.close()
    assert runner.tasks["t_issue_12"]["status"] == "triage"
    assert park_steps(runner) == []
    assert commands(runner, "create") == []


def test_dry_run_notification_does_not_consume_dedupe(
    tmp_path, config_path, capsys
):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_archived",
        status="archived",
        title="triage sur9e#12",
        body="Issue card: t_issue_12",
    )
    ctx = make_ctx(tmp_path, config_path, dry_run=True, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_archived")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    ctx.state.meta_set("issues:synced_at:sur9e", "2026-11-04T10:00:00Z")
    state_dir = ctx.config.state_dir
    items = [issue_item(12, updated_at="2026-11-03T10:00:00Z")]
    attach_gh(ctx, [since_honouring_response(items)])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        out = capsys.readouterr().out
        assert ctx.state.meta_get("triage_notified:sur9e#12") is None, (
            "dry-run must not consume the unified notification key"
        )
        assert (
            ctx.state.meta_get("triage_blocked_pinged:sur9e#12") is None
        )
        assert (
            ctx.state.meta_get("triage_archived_pinged:sur9e#12") is None
        )
    finally:
        ctx.close()

    assert "[#dev]" not in out, "dry-run must not print a live #dev line"
    assert all(
        call["command"] in {"show", "list"} for call in runner.calls
    ), "dry-run must not mutate the board"
    records = [
        json.loads(line)
        for line in (Path(state_dir) / "dry-run.jsonl").read_text().splitlines()
    ]
    assert any(
        record["op"] == "discord.send" for record in records
    ), records
    assert runner.tasks["t_issue_12"]["status"] == "triage"


TRIAGE_NOTE_SECTIONS = (
    "Repro steps:\n1. Run the sync.\n\n"
    "Likely files: src/x.py:12 — the entry point.\n\n"
    "Severity: low — minor workflow.\n\n"
    "Possible duplicates: none found."
)


def test_triager_brief_asks_for_the_github_triage_comment():
    brief = issues.triager_brief(
        "sur9e",
        "sur9e",
        12,
        "t_issue_12",
        {"title": "x", "html_url": "u"},
        "/repo",
    )

    assert "post-triage" in brief
    assert "triage-note.md" in brief
    assert "github_comment" in brief
    assert (
        "Do not post to GitHub except labels and the one triage comment "
        "via post-triage." in brief
    )
    assert "Do not post to GitHub except labels." not in brief


def _promotable_runner(*, note=TRIAGE_NOTE_SECTIONS):
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_done", status="done", title="triage sur9e#12", body=""
    )
    if note is not None:
        runner.seed_comment("t_issue_12", note)
    return runner


def _promotion_items():
    return [issue_item(12, updated_at="2026-11-03T10:00:00Z")]


def test_promotion_posts_the_triage_note_to_the_issue(tmp_path, config_path):
    runner = _promotable_runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    transport = attach_gh(
        ctx,
        [
            json_response(200, _promotion_items()),
            json_response(200, issue_item(12)),
            json_response(200, []),
            json_response(201, {"id": 555}),
        ],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        comment_id = ctx.state.meta_get("triage_comment:sur9e#12")
        status = runner.tasks["t_issue_12"]["status"]
    finally:
        ctx.close()

    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
    ]
    assert len(posts) == 1
    assert urllib.parse.urlparse(posts[0].url).path == (
        "/repos/example-org/sur9e/issues/12/comments"
    )
    body = json.loads(posts[0].body.decode("utf-8"))["body"]
    assert body.startswith("<!-- hermes-triage -->")
    assert TRIAGE_NOTE_SECTIONS in body
    assert status == "ready"
    assert comment_id == "555"


def test_promotion_skips_the_post_when_the_comment_is_recorded(
    tmp_path, config_path
):
    runner = _promotable_runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("triage_comment:sur9e#12", "900")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    transport = attach_gh(ctx, [json_response(200, _promotion_items())])
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        status = runner.tasks["t_issue_12"]["status"]
    finally:
        ctx.close()

    assert status == "ready"
    assert [request.method for request in transport.requests] == ["GET"]
    assert not any(
        request.method in ("POST", "PATCH")
        for request in transport.requests
    )


def test_promotion_survives_a_failed_triage_comment(tmp_path, config_path):
    runner = _promotable_runner()
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    transport = attach_gh(
        ctx,
        [
            json_response(200, _promotion_items()),
            json_response(200, issue_item(12)),
            json_response(200, []),
            json_response(403, {}),
        ],
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        status = runner.tasks["t_issue_12"]["status"]
        comment_id = ctx.state.meta_get("triage_comment:sur9e#12")
    finally:
        ctx.close()

    assert status == "ready"
    assert comment_id is None
    assert any(
        request.method == "POST" for request in transport.requests
    )


def test_promotion_without_a_note_comments_nothing(tmp_path, config_path):
    runner = _promotable_runner(note=None)
    ctx = make_ctx(tmp_path, config_path, dry_run=False, runner=runner)
    seed_card(ctx)
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", json.dumps(["type:bug"]))
    transport = attach_gh(
        ctx, [json_response(200, _promotion_items())]
    )
    try:
        issues.sync_open_issues(ctx, "example-org/sur9e")
        status = runner.tasks["t_issue_12"]["status"]
    finally:
        ctx.close()

    assert status == "ready"
    assert [request.method for request in transport.requests] == ["GET"]
