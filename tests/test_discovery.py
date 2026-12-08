from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from gh_kanban_sync import discovery, reconcile, router
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.features import discovery as discovery_feature
from tests.live_boards import is_kanban_board, live_board_paths


FAKE_HERMES = """#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]
body = None
if "--body-file" in argv:
    try:
        with open(argv[argv.index("--body-file") + 1], encoding="utf-8") as handle:
            body = handle.read()
    except OSError:
        body = None
record = {"argv": argv, "env": dict(os.environ), "body": body}
log = os.environ.get("FAKE_HERMES_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\\n")

def fail(flag, needle):
    return os.environ.get(flag) and any(item in argv for item in needle)

if os.environ.get("FAKE_HERMES_FAIL"):
    sys.stderr.write("fake hermes failure\\n")
    sys.exit(1)
if fail("FAKE_HERMES_FAIL_CREATE", ["create"]):
    sys.stderr.write("fake create failure\\n")
    sys.exit(1)
if fail("FAKE_HERMES_FAIL_BLOCK", ["block"]):
    sys.stderr.write("fake block failure\\n")
    sys.exit(1)
if "boards" in argv and "create" in argv:
    print(json.dumps({"board": argv[argv.index("create") + 1]}))
elif "create" in argv:
    print(json.dumps({"id": os.environ.get("FAKE_HERMES_CARD_ID", "t_approval_fake")}))
sys.exit(0)
"""


class Notifier:
    def __init__(self):
        self.calls = []
        self.result = None
        self.raise_exc = None

    def __call__(self, ctx, kind, text, *, direct=False, repo=None):
        self.calls.append(
            {"kind": kind, "text": text, "direct": direct, "repo": repo}
        )
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.result is not None:
            return self.result
        return text


@pytest.fixture
def shim(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    executable = bindir / "hermes"
    executable.write_text(FAKE_HERMES, encoding="utf-8")
    executable.chmod(0o755)

    log = tmp_path / "hermes-calls.jsonl"
    monkeypatch.setenv("FAKE_HERMES_LOG", str(log))
    monkeypatch.setenv(
        "PATH", str(bindir) + os.pathsep + os.environ.get("PATH", "")
    )
    return log


def calls(log: Path) -> list:
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def card_creates(records):
    return [
        record
        for record in records
        if record["argv"]
        and record["argv"][0] == "kanban"
        and "create" in record["argv"]
        and "boards" not in record["argv"]
    ]


def card_blocks(records):
    return [
        record
        for record in records
        if record["argv"]
        and record["argv"][0] == "kanban"
        and "block" in record["argv"]
    ]


def boards_creates(records):
    return [
        record
        for record in records
        if record["argv"][:3] == ["kanban", "boards", "create"]
    ]


def assert_isolated(records, home):
    assert records
    for record in records:
        env = record["env"]
        assert env["HERMES_HOME"] == str(home)
        assert env["HERMES_KANBAN_HOME"] == str(home)
        for key in (
            "HERMES_KANBAN_TASK",
            "HERMES_KANBAN_BOARD",
            "HERMES_KANBAN_DB",
            "HERMES_KANBAN_WORKSPACE",
            "HERMES_KANBAN_WORKSPACES_ROOT",
        ):
            assert key not in env


def make_ctx(tmp_path, config_path, monkeypatch, *, dry_run, state_dir=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_live")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "live-board")
    monkeypatch.setenv("HERMES_KANBAN_DB", "/live/kanban.db")

    config_copy = tmp_path / "config.yaml"
    shutil.copy(str(config_path), str(config_copy))
    config = with_overrides(
        load_config(config_copy),
        dry_run=dry_run,
        state_dir=state_dir or (tmp_path / "state"),
    )
    ctx = build_context(config)
    notifier = Notifier()
    ctx.notify_fn = notifier
    return ctx, config_copy, notifier, home


def test_feature_registers_handlers():
    discovery_feature.register_handlers()
    registered = router.registered()
    assert discovery.handle_repository in registered["repository"]
    assert (
        discovery.handle_installation_repositories
        in registered["installation_repositories"]
    )
    assert reconcile.registered_reconcilers()["issue"] == [
        discovery.discovery_reconciler
    ]


def test_board_slug_for():
    assert discovery.board_slug_for("example-org/sur9e") == "sur9e"
    assert discovery.board_slug_for("example-org/My_New.Repo") == "my-new-repo"
    assert discovery.board_slug_for("Sur9e") == "sur9e"
    assert discovery.board_slug_for("") == "board"


def test_board_create_command():
    command = discovery.board_create_command(
        None, "example-org/new-thing", "new-thing"
    )
    assert command == (
        'hermes kanban boards create new-thing --name "example-org/new-thing" '
        '--default-workdir "~/projects/new-thing"'
    )


def test_is_mapped(shipped_config):
    assert discovery.is_mapped(shipped_config, "sur9e") is True
    assert discovery.is_mapped(shipped_config, "example-org/sur9e") is True
    assert discovery.is_mapped(shipped_config, "example-org/new-thing") is False


def test_repository_discovery_asks_once(tmp_path, config_path, shim, monkeypatch):
    ctx, config_copy, notifier, home = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    repo = "example-org/new-thing"
    payload = {"action": "created", "repository": {"full_name": repo}}
    try:
        discovery.handle_repository(ctx, payload)
        discovery.handle_repository(ctx, payload)
        discovery.discovery_reconciler(ctx, repo)
    finally:
        ctx.close()

    assert len(notifier.calls) == 1
    assert notifier.calls[0]["text"] == (
        "**%s**\n📋 **Board ask** — new repo, no board yet" % repo
    )
    assert notifier.calls[0]["direct"] is True

    records = calls(shim)
    creates = card_creates(records)
    assert len(creates) == 1
    create = creates[0]
    assert create["argv"][:5] == [
        "kanban",
        "--board",
        "default",
        "create",
        "Create board for %s?" % repo,
    ]
    assert "--initial-status" in create["argv"]
    assert create["argv"][create["argv"].index("--initial-status") + 1] == "blocked"
    assert "gh-board:new-thing" in create["argv"]

    blocks = card_blocks(records)
    assert len(blocks) == 1
    assert blocks[0]["argv"][-2:] == ["--kind", "needs_input"]

    assert_isolated(records, home)


def test_approval_and_block_target_default_board_not_proposed(
    tmp_path, config_path, monkeypatch
):
    """Contract: card + block go to the DEFAULT board, never the proposed slug.

    Uses a typed fake process runner so no external ``hermes`` runs.
    """
    ctx, _, notifier, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    recorded = []

    class FakeProc:
        def __init__(self, stdout="", returncode=0):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    def fake_run(config, argv):
        recorded.append(list(argv))
        if "create" in argv and "boards" not in argv:
            return FakeProc(json.dumps({"id": "t_contract_card"}))
        return FakeProc()

    monkeypatch.setattr(discovery, "_run_hermes", fake_run)
    try:
        discovery.ask_for_board(ctx, "example-org/new-thing")
        card_id = ctx.state.meta_get("board_approval_card:new-thing")
        block_done = ctx.state.meta_get("board_block:new-thing")
        pending = ctx.state.pending_approvals()
    finally:
        ctx.close()

    assert card_id == "t_contract_card"
    assert block_done == "1"
    assert [row["repo"] for row in pending] == ["new-thing"]
    assert notifier.calls[0]["kind"] == "dev"

    creates = [
        argv
        for argv in recorded
        if "create" in argv and "boards" not in argv
    ]
    blocks = [argv for argv in recorded if "block" in argv]
    assert len(creates) == 1
    assert len(blocks) == 1
    assert creates[0][creates[0].index("--board") + 1] == "default"
    assert blocks[0][blocks[0].index("--board") + 1] == "default"
    assert creates[0][creates[0].index("--board") + 1] != "new-thing"
    assert blocks[0][blocks[0].index("--board") + 1] != "new-thing"


def test_approval_card_body_has_exact_commands(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, config_copy, notifier, home = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    repo = "example-org/new-thing"
    try:
        discovery.handle_repository(
            ctx, {"action": "created", "repository": {"full_name": repo}}
        )
    finally:
        ctx.close()

    body = card_creates(calls(shim))[0]["body"]
    assert (
        discovery.board_create_command(
            load_config(config_copy), repo, "new-thing"
        )
        in body
    )
    assert "gh-sync approve-board example-org/new-thing" in body
    assert "[--board new-thing]" in body
    assert "hermes kanban boards delete new-thing" in body
    assert "new-thing: {board: new-thing}" in body


def test_repository_discovery_ignores_other_actions(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    try:
        discovery.handle_repository(
            ctx,
            {"action": "deleted", "repository": {"full_name": "example-org/new-thing"}},
        )
        discovery.handle_repository(
            ctx,
            {"action": "renamed", "repository": {"full_name": "example-org/new-thing"}},
        )
    finally:
        ctx.close()

    assert notifier.calls == []
    assert calls(shim) == []


def test_repository_discovery_skips_mapped_repo(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    try:
        discovery.handle_repository(
            ctx,
            {"action": "created", "repository": {"full_name": "example-org/sur9e"}},
        )
    finally:
        ctx.close()

    assert notifier.calls == []
    assert calls(shim) == []


def test_repository_discovery_rejects_foreign_archived_and_disabled(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    try:
        discovery.handle_repository(
            ctx,
            {"action": "created", "repository": {"full_name": "other-org/new-thing"}},
        )
        discovery.handle_repository(
            ctx,
            {
                "action": "created",
                "repository": {
                    "full_name": "example-org/archived",
                    "archived": True,
                },
            },
        )
        discovery.handle_repository(
            ctx,
            {
                "action": "unarchived",
                "repository": {
                    "full_name": "example-org/disabled",
                    "disabled": True,
                },
            },
        )
    finally:
        ctx.close()

    assert notifier.calls == []
    assert calls(shim) == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_org_meta_repos_never_ask_for_a_board(
    tmp_path, config_path, shim, monkeypatch, dry_run
):
    ctx, _, notifier, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=dry_run
    )
    try:
        discovery.handle_repository(
            ctx,
            {"action": "created", "repository": {"full_name": "example-org/.github"}},
        )
        discovery.handle_installation_repositories(
            ctx,
            {
                "action": "added",
                "installation": {"account": {"login": "example-org"}},
                "repositories_added": [
                    {"full_name": "example-org/.github"},
                    {"full_name": "example-org/.GitHub-private"},
                ],
            },
        )
        discovery.discovery_reconciler(ctx, "example-org/.github")
        assert ctx.state.meta_get("board_intent:.github") is None
    finally:
        ctx.close()

    assert notifier.calls == []
    assert calls(shim) == []


def test_installation_repositories_asks_per_repo(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    payload = {
        "action": "added",
        "installation": {"account": {"login": "example-org"}},
        "repositories_added": [
            {"full_name": "example-org/alpha"},
            {"full_name": "example-org/beta"},
        ],
    }
    try:
        discovery.handle_installation_repositories(ctx, payload)
        discovery.handle_installation_repositories(ctx, payload)
    finally:
        ctx.close()

    assert len(notifier.calls) == 2
    assert len(card_creates(calls(shim))) == 2


def test_installation_repositories_rejects_foreign_account_and_repos(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    foreign = {
        "action": "added",
        "installation": {"account": {"login": "other-org"}},
        "repositories_added": [{"full_name": "other-org/alpha"}],
    }
    mixed = {
        "action": "added",
        "installation": {"account": {"login": "example-org"}},
        "repositories_added": [
            {"full_name": "other-org/alpha"},
            {"full_name": "example-org/beta"},
        ],
    }
    try:
        discovery.handle_installation_repositories(ctx, foreign)
        discovery.handle_installation_repositories(ctx, mixed)
    finally:
        ctx.close()

    assert len(notifier.calls) == 1
    assert "example-org/beta" in notifier.calls[0]["text"]
    assert len(card_creates(calls(shim))) == 1


def test_ask_for_board_dry_run_does_not_reserve_pending(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=True)
    repo = "example-org/new-thing"
    try:
        discovery.ask_for_board(ctx, repo)
        discovery.ask_for_board(ctx, repo)
        pending = ctx.state.pending_approvals()
        card_id = ctx.state.meta_get("board_approval_card:new-thing")
        intent = ctx.state.meta_get("board_intent:new-thing")
    finally:
        ctx.close()

    assert pending == []
    assert card_id is None
    assert intent == "dry-run"
    assert len(notifier.calls) == 1
    assert calls(shim) == []

    records = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [record["op"] for record in records] == [
        "kanban.create",
        "kanban.edit",
    ]
    assert records[0]["payload"]["block_kind"] == "needs_input"
    assert records[0]["payload"]["board"] == "new-thing"
    assert records[1]["payload"]["block_kind"] == "needs_input"
    for record in records:
        assert record["payload"].get("repo_name") == "new-thing"


def test_dry_run_then_live_actually_asks(
    tmp_path, config_path, shim, monkeypatch
):
    repo = "example-org/new-thing"
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=True)
    try:
        discovery.ask_for_board(ctx, repo)
    finally:
        ctx.close()

    ctx, _, notifier_live, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    try:
        discovery.ask_for_board(ctx, repo)
        pending = ctx.state.pending_approvals()
        card_id = ctx.state.meta_get("board_approval_card:new-thing")
        block_done = ctx.state.meta_get("board_block:new-thing")
    finally:
        ctx.close()

    assert len(notifier_live.calls) == 1
    assert [row["repo"] for row in pending] == ["new-thing"]
    assert card_id == "t_approval_fake"
    assert block_done == "1"
    records = calls(shim)
    assert len(card_creates(records)) == 1
    assert len(card_blocks(records)) == 1


def test_failed_ping_is_retried_without_reserving(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    repo = "example-org/new-thing"
    notifier.result = {"ok": False}
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.ask_for_board(ctx, repo)
        assert ctx.state.pending_approvals() == []
        assert ctx.state.meta_get("board_ping:new-thing") is None

        notifier.result = None
        discovery.ask_for_board(ctx, repo)
        assert ctx.state.meta_get("board_ping:new-thing") == "1"
        assert [row["repo"] for row in ctx.state.pending_approvals()] == ["new-thing"]
        discovery.ask_for_board(ctx, repo)
    finally:
        ctx.close()

    assert len(notifier.calls) == 2
    records = calls(shim)
    assert len(card_creates(records)) == 1
    assert len(card_blocks(records)) == 1


def test_failed_create_retries_without_repeating_ping(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    repo = "example-org/new-thing"
    monkeypatch.setenv("FAKE_HERMES_FAIL_CREATE", "1")
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.ask_for_board(ctx, repo)
        assert ctx.state.meta_get("board_ping:new-thing") == "1"
        assert ctx.state.meta_get("board_approval_card:new-thing") is None

        monkeypatch.delenv("FAKE_HERMES_FAIL_CREATE")
        discovery.ask_for_board(ctx, repo)
        assert ctx.state.meta_get("board_approval_card:new-thing") == "t_approval_fake"
        assert ctx.state.meta_get("board_block:new-thing") == "1"
        assert [row["repo"] for row in ctx.state.pending_approvals()] == ["new-thing"]
    finally:
        ctx.close()

    assert len(notifier.calls) == 1
    records = calls(shim)
    assert len(card_creates(records)) == 2
    assert len(card_blocks(records)) == 1


def test_failed_block_retries_without_repeating_ping_or_card(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, notifier, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    repo = "example-org/new-thing"
    monkeypatch.setenv("FAKE_HERMES_FAIL_BLOCK", "1")
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.ask_for_board(ctx, repo)
        assert ctx.state.meta_get("board_approval_card:new-thing") == "t_approval_fake"
        assert ctx.state.meta_get("board_block:new-thing") is None
        assert ctx.state.pending_approvals() == []

        monkeypatch.delenv("FAKE_HERMES_FAIL_BLOCK")
        discovery.ask_for_board(ctx, repo)
        assert ctx.state.meta_get("board_block:new-thing") == "1"
        assert [row["repo"] for row in ctx.state.pending_approvals()] == ["new-thing"]
    finally:
        ctx.close()

    assert len(notifier.calls) == 1
    records = calls(shim)
    assert len(card_creates(records)) == 1
    assert len(card_blocks(records)) == 2


def test_approve_board_dry_run_writes_only_one_record(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, config_copy, notifier, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=True
    )
    before = config_copy.read_text(encoding="utf-8")
    try:
        result = discovery.approve_board(ctx, "example-org/new-thing")
    finally:
        ctx.close()

    assert result["dry_run"] is True
    assert result["board"] == "new-thing"
    assert result["repo"] == "new-thing"
    assert result["board_created"] is False
    assert config_copy.read_text(encoding="utf-8") == before
    assert calls(shim) == []
    assert notifier.calls == []

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["op"] == "kanban.create"
    assert lines[0]["payload"]["scope"] == "board"
    assert lines[0]["payload"]["repo"] == "example-org/new-thing"
    assert lines[0]["payload"]["repo_name"] == "new-thing"
    assert lines[0]["payload"]["board"] == "new-thing"


def test_approve_board_fake_shim_live(tmp_path, config_path, shim, monkeypatch):
    ctx, config_copy, notifier, home = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    repo = "example-org/new-thing"
    try:
        ctx.state.request_board_approval("new-thing")
        result = discovery.approve_board(ctx, repo)
        decision = ctx.state.conn.execute(
            "SELECT decision FROM pending_board_approvals WHERE repo=?", ("new-thing",)
        ).fetchone()[0]
    finally:
        ctx.close()

    assert result["ok"] is True
    assert result["board_created"] is True
    assert result["repo"] == "new-thing"
    assert result["board"] == "new-thing"
    assert result["dry_run"] is False
    assert decision == "approved"

    reloaded = load_config(config_copy)
    assert reloaded.board_for("new-thing") == "new-thing"
    assert reloaded.board_for(repo) is None
    assert "new-thing: {board: new-thing}" in config_copy.read_text(encoding="utf-8")

    records = calls(shim)
    boards = boards_creates(records)
    assert len(boards) == 1
    assert boards[0]["argv"] == ["kanban", "boards", "create", "new-thing"]
    assert_isolated(records, home)

    assert notifier.calls[-1]["text"] == (
        "**%s**\n📋 **Board created** — board `new-thing`" % repo
    )


def test_approve_board_then_c2_c3_siblings_resolve_bare_key(
    tmp_path, config_path, shim, monkeypatch
):
    from tests.fixtures.siblings import issues, prs

    ctx, config_copy, _, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    repo = "example-org/new-thing"
    try:
        discovery.approve_board(ctx, repo)
    finally:
        ctx.close()

    reloaded = load_config(config_copy)
    sibling_ctx = SimpleNamespace(config=reloaded)

    name, board = issues._target(
        sibling_ctx, {"repository": {"full_name": repo}}
    )
    assert (name, board) == ("new-thing", "new-thing")

    pr_repo = prs.repo_name({"repository": {"full_name": repo}})
    assert pr_repo == "new-thing"
    assert reloaded.board_for(pr_repo) == "new-thing"


def test_approve_board_rejects_foreign_org(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, config_copy, _, _ = make_ctx(
        tmp_path, config_path, monkeypatch, dry_run=False
    )
    before = config_copy.read_text(encoding="utf-8")
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "other-org/new-thing")
    finally:
        ctx.close()
    assert config_copy.read_text(encoding="utf-8") == before
    assert calls(shim) == []


def test_approve_board_refuses_already_mapped(
    tmp_path, config_path, shim, monkeypatch
):
    ctx, _, _, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "example-org/sur9e")
    finally:
        ctx.close()
    assert calls(shim) == []


def test_approve_board_rejects_bad_names(tmp_path, config_path, shim, monkeypatch):
    ctx, _, _, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "")
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "has space")
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "a/b/c")
    finally:
        ctx.close()
    assert calls(shim) == []


def test_approve_board_failed_create_leaves_config_untouched(
    tmp_path, config_path, shim, monkeypatch
):
    monkeypatch.setenv("FAKE_HERMES_FAIL", "1")
    ctx, config_copy, _, _ = make_ctx(tmp_path, config_path, monkeypatch, dry_run=False)
    before = config_copy.read_text(encoding="utf-8")
    try:
        with pytest.raises(discovery.DiscoveryError):
            discovery.approve_board(ctx, "example-org/new-thing")
    finally:
        ctx.close()

    assert config_copy.read_text(encoding="utf-8") == before


def test_cli_approve_board_dry_run(tmp_path, config_path, shim, monkeypatch, capsys):
    from gh_kanban_sync import cli

    config_copy = tmp_path / "config.yaml"
    shutil.copy(str(config_path), str(config_copy))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    rc = cli.main(
        [
            "--config",
            str(config_copy),
            "--state-dir",
            str(tmp_path / "state"),
            "--dry-run",
            "--json",
            "approve-board",
            "example-org/new-thing",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["dry_run"] is True
    assert calls(shim) == []


# Derived from this box's live Kanban home: the root DB plus every named board
# that is actually a board. Discovery and the "not a Kanban board" rule (a DB
# without a ``tasks`` table carrying an ``id`` column is skipped - e.g. the
# 0-byte ``boards/_archived/kanban.db`` placeholder) live in
# ``tests/live_boards.py`` so this helper and the snapshot tests cannot drift.
LIVE_DB_PATHS = live_board_paths()


def _sqlite_ro_uri(path, immutable: bool) -> str:
    base = Path(path).resolve().as_uri()
    return base + ("?mode=ro&immutable=1" if immutable else "?mode=ro")


def _wal_nonempty(path) -> bool:
    try:
        return Path(str(path) + "-wal").stat().st_size > 0
    except OSError:
        return False


def _query_task_count(path, immutable: bool):
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path, immutable), uri=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise AssertionError(
            "cannot read required live DB %s: %s" % (path, exc)
        )
    return row[0] if row else None


def _read_task_count(path) -> int:
    """Read one live board count, failing closed on any read error.

    ``mode=ro`` cannot open an idle WAL-mode DB that has no sidecars, while
    ``mode=ro&immutable=1`` reads such a DB but ignores a live WAL.  Use normal
    read-only mode whenever the DB has a non-empty ``-wal`` sidecar; use
    ``immutable`` only when there is none, and re-read read-only if a WAL or a
    size/mtime change appears during the immutable read.
    """
    path = Path(path)
    if not path.is_file():
        raise AssertionError("required live DB missing: %s" % path)
    immutable = not _wal_nonempty(path)
    sig = (path.stat().st_size, path.stat().st_mtime_ns)
    value = _query_task_count(path, immutable)
    if immutable and (
        _wal_nonempty(path)
        or (path.stat().st_size, path.stat().st_mtime_ns) != sig
    ):
        value = _query_task_count(path, False)
    if not isinstance(value, int):
        raise AssertionError("non-numeric task count for %s" % path)
    return value


def _read_task_counts(paths):
    """Snapshot the task count of every board DB in ``paths``.

    Generic over an explicit list so tests can point it at throwaway fixtures;
    the live walkthrough calls :func:`_live_task_counts` for the real boards.
    """
    counts = {}
    for path in paths:
        counts[str(path)] = _read_task_count(path)
    return counts


def _live_task_counts():
    """Snapshot this host's real board counts; raise instead of returning None."""
    return _read_task_counts(LIVE_DB_PATHS)


def _make_board(path, rows=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE tasks (id TEXT)")
        for row in range(rows):
            conn.execute("INSERT INTO tasks VALUES (?)", ("t%d" % row,))
        conn.commit()
    finally:
        conn.close()


def test_live_board_discovery_skips_non_board_placeholders(tmp_path):
    """A 0-byte boards/_archived/kanban.db placeholder is not a board.

    Regression for the G2 de-hardcoding: globbing boards/*/kanban.db put the
    empty ``_archived`` placeholder into the required-path list, so the live
    walkthrough failed on a DB that has no ``tasks`` table.
    """
    home = tmp_path / "home"
    _make_board(home / "kanban.db")
    _make_board(home / "kanban" / "boards" / "real" / "kanban.db", rows=2)
    for slug in ("_archived", "empty"):
        path = home / "kanban" / "boards" / slug / "kanban.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")

    paths = live_board_paths(home)

    assert [str(path) for path in paths] == [
        str(home / "kanban.db"),
        str(home / "kanban" / "boards" / "real" / "kanban.db"),
    ]


def test_live_board_discovery_fails_loudly_on_a_corrupt_board(tmp_path):
    """A board that exists with content but cannot be read raises; it is not skipped."""
    home = tmp_path / "home"
    _make_board(home / "kanban.db")
    corrupt = home / "kanban" / "boards" / "broken" / "kanban.db"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text("not a sqlite database", encoding="utf-8")

    with pytest.raises(sqlite3.DatabaseError) as excinfo:
        live_board_paths(home)
    assert str(corrupt) in str(excinfo.value)


def test_live_board_discovery_covers_zero_one_and_two_boards(tmp_path):
    """Discovery is independent of this host's board inventory (0/1/many).

    The owner's home may hold no board at all, one, or several; only the
    placeholder-only ``_archived`` DB is never a board. These fixtures are
    throwaway homes, so the test means the same thing on every machine.
    """
    cases = []
    for boards in (0, 1, 2):
        home = tmp_path / ("home-%d" % boards)
        placeholder = home / "kanban" / "boards" / "_archived" / "kanban.db"
        placeholder.parent.mkdir(parents=True)
        placeholder.write_bytes(b"")
        expected = [str(home / "kanban.db")]
        _make_board(home / "kanban.db")
        for index in range(boards):
            path = home / "kanban" / "boards" / ("board-%d" % index) / "kanban.db"
            _make_board(path, rows=index + 1)
            expected.append(str(path))
        cases.append((home, expected))

    for home, expected in cases:
        paths = live_board_paths(home)
        assert [str(path) for path in paths] == expected
        for path in paths:
            assert Path(path).is_file(), path
            assert is_kanban_board(path), path
        # The 0-byte ``_archived`` placeholder exists but is not a board.
        assert str(home / "kanban" / "boards" / "_archived" / "kanban.db") not in {
            str(path) for path in paths
        }


def test_live_board_discovery_of_a_placeholder_only_home_is_empty(tmp_path):
    """A home with nothing but the placeholder DB discovers zero boards."""
    home = tmp_path / "home"
    placeholder = home / "kanban" / "boards" / "_archived" / "kanban.db"
    placeholder.parent.mkdir(parents=True)
    placeholder.write_bytes(b"")

    assert live_board_paths(home) == []
    assert live_board_paths(tmp_path / "absent") == []


def test_live_task_counts_helper_reads_throwaway_boards(tmp_path):
    """The counts helper reads whatever boards the caller supplies, 0/1/many."""
    for boards in (0, 1, 2):
        case = tmp_path / ("case-%d" % boards)
        paths = []
        for index in range(boards):
            path = case / ("board-%d.db" % index)
            _make_board(path, rows=index)
            paths.append(path)

        counts = _read_task_counts(paths)

        assert len(counts) == boards
        for index, path in enumerate(paths):
            assert counts[str(path)] == index


def test_live_task_counts_helper_fails_closed(tmp_path):
    missing = [tmp_path / ("missing-%d.db" % index) for index in range(2)]
    with pytest.raises(AssertionError):
        _read_task_counts(missing)

    paths = []
    for index in range(3):
        path = tmp_path / ("ok-%d.db" % index)
        _make_board(path)
        paths.append(path)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_text("not a sqlite database", encoding="utf-8")
    paths[2] = corrupt
    with pytest.raises(AssertionError):
        _read_task_counts(paths)


def test_live_task_counts_helper_tracks_the_module_level_board_list():
    """``_live_task_counts`` reads exactly the discovered real boards."""
    counts = _live_task_counts()

    assert list(counts) == [str(path) for path in LIVE_DB_PATHS]
    for path, value in counts.items():
        assert isinstance(value, int), (path, value)


@pytest.mark.live
@pytest.mark.skipif(
    shutil.which("hermes") is None, reason="hermes binary not found"
)
@pytest.mark.skipif(
    not os.environ.get("GH_SYNC_ALLOW_LIVE"),
    reason="live CLI proof deferred until t_e4929271 fixes scrubbed_env",
)
def test_approve_board_live_throwaway_home(
    tmp_path, config_path, monkeypatch, make_hermes_home
):
    """Live proof withheld until the isolation prerequisite is approved.

    Sets both ``HERMES_HOME`` and ``HERMES_KANBAN_HOME`` to a throwaway home,
    scrubs inherited board/db vars, snapshots all five live board DBs read-only
    before and after, and inspects the approval card's status + block_kind.
    Enable with ``GH_SYNC_ALLOW_LIVE=1`` only after t_e4929271 is resolved.
    """
    home = make_hermes_home("home")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    for key in (
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_WORKSPACE",
        "HERMES_KANBAN_WORKSPACES_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)

    before = _live_task_counts()

    config_copy = tmp_path / "config.yaml"
    shutil.copy(str(config_path), str(config_copy))
    config = with_overrides(
        load_config(config_copy), dry_run=False, state_dir=tmp_path / "state"
    )

    sent = []

    def recording_notify(context, kind, text, *, direct=False, repo=None):
        # Recording fake: never calls a real notifier, always reports success.
        sent.append(
            {
                "kind": kind,
                "text": text,
                "direct": direct,
                "repo": repo,
            }
        )
        return text

    repo = "example-org/new-thing"
    ctx = build_context(config)
    ctx.notify_fn = recording_notify
    result = None
    try:
        discovery._run_hermes(config, ["hermes", "kanban", "init"])
        # Ask creates ping + blocked approval card on the DEFAULT board.
        discovery.ask_for_board(ctx, repo)
        card_id = ctx.state.meta_get("board_approval_card:new-thing")
        assert card_id, "ask_for_board did not create an approval card"
        assert sent and sent[0]["kind"] == "dev"

        # Inspect the card on the default board BEFORE approve completes it.
        default_db = home / "kanban.db"
        conn = sqlite3.connect(_sqlite_ro_uri(default_db, False), uri=True)
        try:
            row = conn.execute(
                "SELECT status, block_kind FROM tasks WHERE id=?", (card_id,)
            ).fetchone()
        finally:
            conn.close()
        assert row == ("blocked", "needs_input")

        result = discovery.approve_board(ctx, repo)
    finally:
        after = _live_task_counts()
        try:
            assert after == before
        finally:
            ctx.close()

    assert result is not None
    assert result["board_created"] is True
    assert load_config(config_copy).board_for("new-thing") == "new-thing"

    board_db = home / "kanban" / "boards" / "new-thing" / "kanban.db"
    assert board_db.is_file()

    state_db = tmp_path / "state" / "state.db"
    conn = sqlite3.connect(_sqlite_ro_uri(state_db, False), uri=True)
    try:
        row = conn.execute(
            "SELECT decision FROM pending_board_approvals WHERE repo=?",
            ("new-thing",),
        ).fetchone()
    finally:
        conn.close()
    assert row == ("approved",)
