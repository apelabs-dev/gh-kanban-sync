from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

from gh_kanban_sync.kanban import (
    SPECIFY_TRIAGE_SNIPPET,
    KanbanAdapter,
    KanbanError,
    scrubbed_env,
)
from tests.fakes import RecorderRunner


@pytest.fixture
def runner():
    return RecorderRunner()


@pytest.fixture
def adapter(tmp_path, runner):
    return KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=False,
        state_dir=tmp_path / "state",
    )


def test_create_card_argv(adapter, runner):
    result = adapter.create_card(
        "sur9e",
        12,
        kind="issue",
        title="Issue title",
        body="body line\n",
        board="sur9e",
        triage=True,
        assignee="reviewer",
        parents=["t_parent1", "t_parent2"],
        workspace="worktree",
    )

    assert result["id"] == "t_created"
    argv = runner.calls[0]["argv"]
    assert argv[:6] == ["hermes", "kanban", "--board", "sur9e", "create", "Issue title"]
    assert argv[6] == "--body-file"
    assert runner.calls[0]["body"] == "body line\n"
    assert argv[8:] == [
        "--triage",
        "--assignee",
        "reviewer",
        "--parent",
        "t_parent1",
        "--parent",
        "t_parent2",
        "--workspace",
        "worktree",
        "--idempotency-key",
        "gh:sur9e#12",
        "--json",
    ]
    assert not Path(argv[7]).exists()


def test_create_card_requires_board(adapter):
    with pytest.raises(ValueError):
        adapter.create_card("sur9e", 1, kind="issue", title="x", body="y", board=None)


def test_edit_card_argv(adapter, runner):
    adapter.edit_card("t_1", board="sur9e", title="New title", body="New body")
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "edit",
        "t_1",
        "--title",
        "New title",
        "--body",
        "New body",
    ]


def test_comment_complete_archive_argv(adapter, runner):
    adapter.comment("t_1", "a comment", board="sur9e")
    adapter.complete("t_1", board="sur9e", summary="done")
    adapter.archive("t_1", board="sur9e")

    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "comment",
        "t_1",
        "a comment",
    ]
    assert runner.calls[1]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "complete",
        "t_1",
        "--summary",
        "done",
    ]
    assert runner.calls[2]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "archive",
        "t_1",
    ]


def test_complete_force_appends_the_cli_flag(adapter, runner):
    adapter.complete("t_1", board="sur9e", summary="done", force=True)

    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "complete",
        "t_1",
        "--summary",
        "done",
        "--force",
    ]


def test_link_assign_unblock_argv(adapter, runner):
    adapter.link("t_parent", "t_child", board="sur9e")
    adapter.assign("t_child", "reviewer", board="sur9e")
    adapter.unblock("t_child", board="sur9e")

    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "link",
        "t_parent",
        "t_child",
    ]
    assert runner.calls[1]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "assign",
        "t_child",
        "reviewer",
    ]
    assert runner.calls[2]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "unblock",
        "t_child",
    ]


def test_reopen_argv(adapter, runner):
    adapter.reopen("t_1", board="sur9e", reason="needs a re-review")
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reopen",
        "t_1",
        "--reason",
        "needs a re-review",
    ]


def test_reclaim_argv(adapter, runner):
    adapter.reclaim("t_1", board="sur9e", reason="superseded by a push")
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reclaim",
        "t_1",
        "--reason",
        "superseded by a push",
    ]


def test_reclaim_omits_an_empty_reason(adapter, runner):
    adapter.reclaim("t_1", board="sur9e")
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "reclaim",
        "t_1",
    ]


def test_reclaim_nonzero_rc_raises(tmp_path):
    runner = RecorderRunner({"reclaim": (2, "", "worker already finished")})
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=False,
        state_dir=tmp_path / "state",
    )

    with pytest.raises(KanbanError) as excinfo:
        adapter.reclaim("t_1", board="sur9e", reason="why")

    assert "rc=2" in str(excinfo.value)
    assert "worker already finished" in str(excinfo.value)


def test_reclaim_dry_run_is_gated(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=True,
        state_dir=tmp_path / "state",
    )

    result = adapter.reclaim("t_1", board="sur9e", reason="why")

    assert result == {
        "ok": True,
        "dry_run": True,
        "op": "kanban.reclaim",
        "card_id": "t_1",
    }
    assert runner.calls == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == ["kanban.reclaim"]


def test_link_ref_argv(adapter, runner):
    adapter.link_ref(
        "t_source",
        "sur9e:t_review",
        board="default",
        note="gh-sync review card for sur9e#44",
    )
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "default",
        "link-ref",
        "t_source",
        "sur9e:t_review",
        "--note",
        "gh-sync review card for sur9e#44",
    ]


def test_reopen_and_link_ref_dry_run_are_gated(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=True,
        state_dir=tmp_path / "state",
    )

    reopened = adapter.reopen("t_1", board="sur9e", reason="why")
    linked = adapter.link_ref(
        "t_1", "sur9e:t_2", board="sur9e", note="note"
    )

    assert reopened["op"] == "kanban.reopen"
    assert linked["op"] == "kanban.link_ref"
    assert runner.calls == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == [
        "kanban.reopen",
        "kanban.link_ref",
    ]


def test_notify_subscribe_argv(adapter, runner):
    adapter.notify_subscribe(
        "t_1",
        "discord",
        "123",
        board="sur9e",
        thread_id="456",
        chat_type="channel",
        delivery_mode="notify+wake",
    )
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "notify-subscribe",
        "t_1",
        "--platform",
        "discord",
        "--chat-id",
        "123",
        "--thread-id",
        "456",
        "--chat-type",
        "channel",
        "--delivery-mode",
        "notify+wake",
    ]


def test_env_is_scrubbed(adapter, runner, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_live")
    monkeypatch.setenv("HERMES_KANBAN_DB", "/live.db")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "live-board")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "/live")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", "/live-root")

    adapter.comment("t_1", "x", board="sur9e")
    env = runner.calls[0]["env"]

    for name in (
        "HERMES_DELEGATED_CHILD_CONTEXT",
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACE",
        "HERMES_KANBAN_WORKSPACES_ROOT",
    ):
        assert name not in env
    assert env["HERMES_HOME"] == str(tmp_path / "home")
    assert env["HERMES_KANBAN_HOME"] == str(tmp_path / "home")
    assert env["NO_COLOR"] == "1"
    assert env["TERM"] == "dumb"


def test_show_parses_banner_before_json(tmp_path):
    runner = RecorderRunner(
        {"show": (0, "warning: banner\nnot json\n\n{\"task\": {\"id\": \"t_1\"}}", "")}
    )
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)
    assert adapter.show("t_1", board="sur9e") == {"task": {"id": "t_1"}}


def test_show_nonzero_rc_raises_kanban_error(tmp_path):
    runner = RecorderRunner({"show": (1, "", "board not found")})
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)
    with pytest.raises(KanbanError) as excinfo:
        adapter.show("t_1", board="sur9e")
    message = str(excinfo.value)
    assert "rc=1" in message
    assert "board not found" in message


def test_show_passes_the_remaining_timeout_to_the_runner(tmp_path):
    runner = RecorderRunner({"show": (0, json.dumps({"task": {"id": "t_1"}}), "")})
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)

    adapter.show("t_1", board="sur9e", timeout=2.5)

    assert runner.calls[0]["timeout"] == 2.5


class _StrictTwoArgumentRunner:
    """A runner that accepts exactly ``(argv, env)`` and no timeout kwarg."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, env):
        self.calls.append({"argv": list(argv), "env": dict(env)})
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"task": {"id": "t_1"}}), ""
        )


def test_show_without_a_timeout_completes_through_a_two_argument_runner(
    tmp_path,
):
    runner = _StrictTwoArgumentRunner()
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)

    assert adapter.show("t_1", board="sur9e") == {"task": {"id": "t_1"}}
    assert len(runner.calls) == 1
    assert "timeout" not in runner.calls[0]


def test_show_without_a_timeout_passes_none(tmp_path):
    runner = RecorderRunner({"show": (0, json.dumps({"task": {"id": "t_1"}}), "")})
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)

    adapter.show("t_1", board="sur9e")

    assert runner.calls[0]["timeout"] is None


def test_list_filters(tmp_path):
    runner = RecorderRunner({"list": (0, json.dumps([{"id": "t_1"}]), "")})
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)
    rows = adapter.list("sur9e", status="triage", archived=True)
    assert rows == [{"id": "t_1"}]
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "list",
        "--status",
        "triage",
        "--archived",
        "--json",
    ]


def test_unknown_list_filter_is_rejected(adapter):
    with pytest.raises(ValueError):
        adapter.list("sur9e", nonsense="x")


# -- round 2: adapter-enforced dry-run gate -----------------------------

from gh_kanban_sync.config import load_config, with_overrides  # noqa: E402
from gh_kanban_sync.context import build_context  # noqa: E402

MUTATION_OPS = [
    "kanban.create",
    "kanban.edit",
    "kanban.comment",
    "kanban.complete",
    "kanban.archive",
    "kanban.link",
    "kanban.assign",
    "kanban.unblock",
    "kanban.notify_subscribe",
]


def _exercise_all_mutations(adapter):
    adapter.create_card(
        "sur9e", 12, kind="issue", title="T", body="B", board="sur9e"
    )
    adapter.edit_card("t_1", board="sur9e", title="X")
    adapter.comment("t_1", "note", board="sur9e")
    adapter.complete("t_1", board="sur9e", summary="done")
    adapter.archive("t_1", board="sur9e")
    adapter.link("t_parent", "t_child", board="sur9e")
    adapter.assign("t_1", "reviewer", board="sur9e")
    adapter.unblock("t_1", board="sur9e")
    adapter.notify_subscribe("t_1", "discord", "123", board="sur9e")


def test_all_documented_mutations_intercepted_in_dry_run(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=True,
        state_dir=tmp_path / "state",
        tmp_dir=tmp_path / "bodytmp",
    )

    first = adapter.create_card(
        "sur9e", 12, kind="issue", title="T", body="B", board="sur9e"
    )
    assert first == {
        "ok": True,
        "dry_run": True,
        "op": "kanban.create",
        "card_id": None,
        "id": None,
    }

    adapter.edit_card("t_1", board="sur9e", title="X")
    adapter.comment("t_1", "note", board="sur9e")
    adapter.complete("t_1", board="sur9e", summary="done")
    adapter.archive("t_1", board="sur9e")
    adapter.link("t_parent", "t_child", board="sur9e")
    adapter.assign("t_1", "reviewer", board="sur9e")
    adapter.unblock("t_1", board="sur9e")
    adapter.notify_subscribe("t_1", "discord", "123", board="sur9e")

    assert runner.calls == []

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == MUTATION_OPS
    for line in lines:
        assert line["summary"]
        assert isinstance(line["payload"], dict)
        assert line["payload"]["board"] == "sur9e"
        assert line["ts"].endswith("Z")

    assert not (tmp_path / "bodytmp").exists()

    adapter.show("t_1", board="sur9e")
    adapter.list("sur9e")
    assert len(runner.calls) == 2


def test_handler_using_only_documented_api_makes_no_calls_in_dry_run(
    tmp_path, config_path
):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    runner = RecorderRunner()
    ctx = build_context(config, runner=runner)

    def handler(ctx, payload):
        ctx.kanban.create_card(
            "sur9e", 12, kind="issue", title="T", body="B", board="sur9e"
        )
        ctx.kanban.edit_card("t_1", board="sur9e", title="X")
        ctx.kanban.comment("t_1", "note", board="sur9e")
        ctx.kanban.complete("t_1", board="sur9e")
        ctx.kanban.notify_subscribe("t_1", "discord", "123", board="sur9e")

    try:
        handler(ctx, {})
    finally:
        ctx.close()

    assert runner.calls == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == [
        "kanban.create",
        "kanban.edit",
        "kanban.comment",
        "kanban.complete",
        "kanban.notify_subscribe",
    ]


def test_live_mutations_execute_once(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=False,
        state_dir=tmp_path / "state",
        tmp_dir=tmp_path / "state" / "tmp",
    )

    _exercise_all_mutations(adapter)

    assert len(runner.calls) == 9
    actions = [
        json.loads(line)
        for line in (tmp_path / "state" / "sync-actions.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in actions] == MUTATION_OPS
    assert all(line["executed"] is True for line in actions)
    assert not (tmp_path / "state" / "dry-run.jsonl").exists()


def test_nested_act_records_once(tmp_path, config_path):
    runner = RecorderRunner()
    config = with_overrides(
        load_config(config_path), dry_run=False, state_dir=tmp_path / "live"
    )
    ctx = build_context(config, runner=runner)
    try:
        ctx.act(
            "kanban.comment",
            repo="sur9e",
            summary="nested comment",
            payload={"card_id": "t_1"},
            fn=lambda: ctx.kanban.comment("t_1", "hi", board="sur9e"),
        )
    finally:
        ctx.close()

    assert len(runner.calls) == 1
    live = [
        json.loads(line)
        for line in (tmp_path / "live" / "sync-actions.jsonl").read_text().splitlines()
    ]
    assert len(live) == 1
    assert live[0]["op"] == "kanban.comment"
    assert live[0]["repo"] == "sur9e"

    runner2 = RecorderRunner()
    config2 = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "dry"
    )
    ctx2 = build_context(config2, runner=runner2)
    try:
        ctx2.act(
            "kanban.comment",
            repo="sur9e",
            summary="nested comment",
            payload={"card_id": "t_1"},
            fn=lambda: ctx2.kanban.comment("t_1", "hi", board="sur9e"),
        )
    finally:
        ctx2.close()

    assert runner2.calls == []
    dry = [
        json.loads(line)
        for line in (tmp_path / "dry" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(dry) == 1
    assert dry[0]["repo"] == "sur9e"


def test_ungated_adapter_fails_closed(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(tmp_path / "home", runner=runner)

    with pytest.raises(KanbanError):
        adapter.comment("t_1", "x", board="sur9e")
    assert runner.calls == []

    assert adapter.show("t_1", board="sur9e") == {
        "task": {"id": "t_1"},
        "parents": [],
    }
    assert adapter.list("sur9e") == []


def test_promote_argv(adapter, runner):
    adapter.promote("t_1", board="sur9e")
    assert runner.calls[0]["argv"] == [
        "hermes",
        "kanban",
        "--board",
        "sur9e",
        "promote",
        "t_1",
    ]


def test_specify_triage_card_uses_current_interpreter(adapter, runner):
    result = adapter.specify_triage_card("t_1", board="sur9e")
    assert result["ok"] is True
    argv = runner.calls[0]["argv"]
    assert argv[0] == sys.executable
    assert "-c" in argv
    assert "specify_triage_task" in argv[argv.index("-c") + 1]
    assert argv[-2:] == ["t_1", "sur9e"]


def test_specify_snippet_bootstraps_the_agent_root():
    assert "HERMES_AGENT_ROOT" in SPECIFY_TRIAGE_SNIPPET
    assert "sys.path.insert" in SPECIFY_TRIAGE_SNIPPET
    assert '"hermes-agent"' in SPECIFY_TRIAGE_SNIPPET


def test_specify_triage_card_passes_discovered_agent_root(
    tmp_path, runner, monkeypatch
):
    root = tmp_path / "agent"
    (root / "hermes_cli").mkdir(parents=True)
    module = types.SimpleNamespace(
        __file__=str(root / "hermes_cli" / "__init__.py")
    )
    monkeypatch.setitem(sys.modules, "hermes_cli", module)
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=False,
        state_dir=tmp_path / "state",
    )

    adapter.specify_triage_card("t_1", board="sur9e")

    assert runner.calls[0]["env"]["HERMES_AGENT_ROOT"] == str(root)


def test_specify_triage_card_dry_run_is_gated(tmp_path):
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "home",
        runner=runner,
        dry_run=True,
        state_dir=tmp_path / "state",
    )
    result = adapter.specify_triage_card("t_1", board="sur9e")
    assert result == {
        "ok": True,
        "dry_run": True,
        "op": "kanban.specify",
        "card_id": "t_1",
    }
    assert runner.calls == []
    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == ["kanban.specify"]


HERMES_AGENT_ROOT = Path(
    os.environ.get("HERMES_AGENT_ROOT", Path.home() / ".hermes" / "hermes-agent")
)


@pytest.mark.skipif(
    not (HERMES_AGENT_ROOT / "hermes_cli").is_dir(),
    reason="hermes-agent core is not available",
)
def test_specify_triage_card_against_tmp_scratch_board(tmp_path):
    """Prove the exact core call works against a throwaway board DB."""
    home = tmp_path / "home"
    home.mkdir()
    board = "c2scratch"
    env = scrubbed_env(home, {"PYTHONPATH": str(HERMES_AGENT_ROOT)})
    setup = """
import sys
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_boards as kbb
from hermes_cli import kanban_db_connect as kbc

board = sys.argv[1]
kbb.create_board(board)
with kbc.connect_closing(board=board) as conn:
    card = kb.create_task(conn, title="scratch triage", triage=True, board=board)
print(card)
""".strip()
    proc = subprocess.run(
        [sys.executable, "-c", setup, board],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    card_id = proc.stdout.strip().splitlines()[-1]

    adapter = KanbanAdapter(
        home,
        env={"PYTHONPATH": str(HERMES_AGENT_ROOT)},
        dry_run=False,
        state_dir=tmp_path / "state",
    )
    result = adapter.specify_triage_card(card_id, board=board, repo="sur9e")
    assert result["promoted"] is True

    db = home / "kanban" / "boards" / board / "kanban.db"
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (card_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row[0] == "ready"
