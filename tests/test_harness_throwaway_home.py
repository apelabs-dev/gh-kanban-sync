"""LIVE harness test: the only test allowed to shell out.

Runs the real hermes CLI against a throwaway HERMES_HOME and verifies every
live Kanban board DB (default plus named boards) is unchanged.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess

import pytest

from gh_kanban_sync.kanban import KanbanAdapter, scrubbed_env
from tests.live_boards import snapshot_live_boards

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(shutil.which("hermes") is None, reason="hermes binary not found"),
]


def run_cli(argv, env, timeout=300):
    proc = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    assert proc.returncode == 0, "%s failed: %s" % (argv, proc.stderr[-2000:])
    return proc


def test_throwaway_home_creates_and_reads_card(tmp_path, make_hermes_home):
    home = make_hermes_home()
    env = scrubbed_env(home)

    before = snapshot_live_boards()
    print("live boards before:", before)

    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", "harnessdb"], env)

    adapter = KanbanAdapter(
        home, dry_run=False, state_dir=tmp_path / "gh-kanban-sync-state"
    )
    first = adapter.create_card(
        "sur9e",
        12,
        kind="issue",
        title="Harness card",
        body="Body from the harness test.\n",
        board="harnessdb",
        triage=True,
        assignee="reviewer",
    )
    assert first["id"].startswith("t_")

    second = adapter.create_card(
        "sur9e",
        12,
        kind="issue",
        title="Harness card (duplicate attempt)",
        body="Should not create a second card.\n",
        board="harnessdb",
        triage=True,
        assignee="reviewer",
    )
    assert second["id"] == first["id"]

    shown = adapter.show(first["id"], board="harnessdb")
    task = shown["task"]
    assert task["title"] == "Harness card"
    assert task["assignee"] == "reviewer"
    assert task["status"] == "triage"

    board_db = home / "kanban" / "boards" / "harnessdb" / "kanban.db"
    conn = sqlite3.connect(str(board_db))
    try:
        rows = conn.execute(
            "SELECT id, idempotency_key FROM tasks WHERE idempotency_key=?",
            ("gh:sur9e#12",),
        ).fetchall()
    finally:
        conn.close()
    assert rows == [(first["id"], "gh:sur9e#12")]

    after = snapshot_live_boards()
    print("live boards after:", after)
    assert after == before, "live boards changed:\nbefore=%r\nafter=%r" % (
        before,
        after,
    )
