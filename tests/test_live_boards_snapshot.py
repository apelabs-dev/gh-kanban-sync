"""Regressions for the live-board snapshot detector in ``tests/live_boards.py``.

These are the round-2 review findings for harness commit ``e2f0dbf``: the
detector used to miss the unkeyed fixture titles the live matrix itself writes,
and it only fingerprinted status/assignee, so an owned title/body edit or a
comment-only write was invisible.

The round-3 finding (``test_snapshot_detects_owned_updated_at_when_present``) is
the stamp gap: the per-row fingerprint carried ``created_at``/``completed_at``
but not the optional ``updated_at`` a future schema may add.

Every test builds a throwaway home with the REAL ``hermes kanban`` CLI through
``scrubbed_env`` and passes that home to ``snapshot_live_boards(home=...)``. No
test reads or writes a live board.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess

import pytest

from gh_kanban_sync.kanban import scrubbed_env
from tests.live_boards import snapshot_live_boards

requires_hermes = pytest.mark.skipif(
    shutil.which("hermes") is None, reason="hermes binary not found"
)

BOARD = "snapshotdb"
REPO_DB = ("kanban", "boards", BOARD, "kanban.db")


def run_cli(argv, env, timeout=120):
    proc = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    assert proc.returncode == 0, "%s failed: %s" % (argv, proc.stderr[-2000:])
    return proc


@pytest.fixture
def scratch_home(make_hermes_home):
    """A throwaway Kanban home (default board + one named board), built by the CLI."""
    home = make_hermes_home()
    env = scrubbed_env(home)
    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", BOARD], env)
    return home, env


def _board_db(home):
    return home.joinpath(*REPO_DB)


def _create(env, title, *extra):
    proc = run_cli(
        ["hermes", "kanban", "--board", BOARD, "create", title, *extra, "--json"], env
    )
    return json.loads(proc.stdout)["id"]


def _write(db_path, sql, params=()):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _table_columns(db_path, table="tasks"):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        return [row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)]
    finally:
        conn.close()


def _snapshot(home):
    snapshot = snapshot_live_boards(home)
    key = str(_board_db(home))
    assert key in snapshot, snapshot.keys()
    return snapshot, snapshot[key]


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_unkeyed_live_matrix_issue(scratch_home):
    """The live matrix writes ``[sur9e#12] ...`` with NO idempotency key."""
    home, env = scratch_home
    before, _ = _snapshot(home)

    _create(env, "[sur9e#12] blocked from ready", "--assignee", "opencode")

    after, board = _snapshot(home)
    assert after != before
    assert board["titled"] == 1
    assert [row[3] for row in board["owned"]] == ["[sur9e#12] blocked from ready"]
    # Key-only ownership would have missed it: the row has no gh-sync key.
    conn = sqlite3.connect("file:%s?mode=ro" % _board_db(home), uri=True)
    try:
        keys = [
            row[0] for row in conn.execute("SELECT idempotency_key FROM tasks").fetchall()
        ]
    finally:
        conn.close()
    assert keys == [None]


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_unkeyed_live_matrix_triager(scratch_home):
    """The live matrix writes the triager card ``triage sur9e#12`` unkeyed too."""
    home, env = scratch_home
    before, _ = _snapshot(home)

    _create(env, "triage sur9e#12", "--body", "Issue card: t_1")

    after, board = _snapshot(home)
    assert after != before
    assert board["titled"] == 1
    assert [row[3] for row in board["owned"]] == ["triage sur9e#12"]


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_owned_body_edit(scratch_home):
    """A body-only mutation of an owned row must move the snapshot."""
    home, env = scratch_home
    card_id = _create(
        env,
        "[sur9e#12] owned probe",
        "--body",
        "original body",
        "--idempotency-key",
        "gh:sur9e#12",
    )
    before, board_before = _snapshot(home)
    assert [row[0] for row in board_before["owned"]] == [card_id]

    _write(_board_db(home), "UPDATE tasks SET body = ? WHERE id = ?", ("mutated", card_id))

    after, board_after = _snapshot(home)
    assert after != before
    assert board_after["owned"][0][3] == "[sur9e#12] owned probe"  # title untouched
    assert board_after["owned"] != board_before["owned"]  # body hash moved


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_owned_comment(scratch_home):
    """A comment-only write on an owned card must move the snapshot."""
    home, env = scratch_home
    card_id = _create(
        env,
        "[sur9e#12] owned comment probe",
        "--idempotency-key",
        "gh:sur9e#12",
    )
    before, board_before = _snapshot(home)

    _write(
        _board_db(home),
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (card_id, "gh-sync", "comment written by the probe", 1),
    )

    after, board_after = _snapshot(home)
    assert after != before
    assert board_after["owned"] == board_before["owned"]  # the task row itself is unchanged
    assert board_after["surfaces"]["task_comments"] == (1, 1)
    assert board_before["surfaces"]["task_comments"] == (0, 0)


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_owned_updated_at_when_present(scratch_home):
    """An optional ``updated_at`` column must be fingerprinted when it exists.

    The shipped core schema has no ``updated_at``, so the first half is the
    missing-column control: the snapshot still works and reports that stamp slot
    as empty. Adding the column and mutating ONLY that stamp must then move the
    snapshot while every other fingerprinted value stays identical.
    """
    home, env = scratch_home
    card_id = _create(
        env,
        "[sur9e#12] owned stamp probe",
        "--body",
        "stamp probe body",
        "--assignee",
        "opencode",
        "--idempotency-key",
        "gh:sur9e#12",
    )
    db_path = _board_db(home)

    # Missing-column control: no updated_at on the real schema, snapshot usable.
    assert "updated_at" not in _table_columns(db_path)
    _, board_control = _snapshot(home)
    row_control = board_control["owned"][0]
    assert row_control[0] == card_id
    assert len(row_control) == 8, row_control
    assert row_control[-1] == ""

    # Add the column only because it is absent, then take the real baseline.
    _write(db_path, "ALTER TABLE tasks ADD COLUMN updated_at INTEGER")
    assert "updated_at" in _table_columns(db_path)
    before, board_before = _snapshot(home)
    row_before = board_before["owned"][0]
    assert row_before[-1] == ""  # COALESCE(NULL, '')

    _write(db_path, "UPDATE tasks SET updated_at = ? WHERE id = ?", (123, card_id))

    after, board_after = _snapshot(home)
    row_after = board_after["owned"][0]
    assert after != before
    # ONLY the updated_at slot moved: id/status/assignee/title/body hash and the
    # created/completed stamps are untouched, as are all mutation surfaces.
    assert row_after[:-1] == row_before[:-1]
    assert (row_before[-1], row_after[-1]) == ("", 123)
    assert board_after["surfaces"] == board_before["surfaces"]
    assert board_after["titled"] == board_before["titled"] == 1


@pytest.mark.live
@requires_hermes
def test_snapshot_ignores_foreign_card(scratch_home):
    """Foreign cards and their comments are other people's live work."""
    home, env = scratch_home
    before, _ = _snapshot(home)

    foreign_id = _create(env, "Buy groceries for the weekend", "--assignee", "opencode")
    _write(
        _board_db(home),
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (foreign_id, "clawbro", "a comment on a foreign card", 1),
    )

    after, board = _snapshot(home)
    assert after == before
    assert board["owned"] == []
    assert board["surfaces"]["task_comments"] == (0, 0)


@pytest.mark.live
@requires_hermes
def test_snapshot_detects_new_board(scratch_home):
    """A board DB that did not exist before shows up as a new snapshot key."""
    home, env = scratch_home
    before, _ = _snapshot(home)

    run_cli(["hermes", "kanban", "boards", "create", "escapedsnapshot"], env)

    after = snapshot_live_boards(home)
    assert after != before
    new_paths = set(after) - set(before)
    assert len(new_paths) == 1
    assert str(home / "kanban" / "boards" / "escapedsnapshot" / "kanban.db") in new_paths


def test_default_home_snapshot_fails_closed_without_readable_boards(tmp_path, monkeypatch):
    """A default-home snapshot must never compare two empty homes.

    Under a sanitized ``HOME`` (reviewer/worker profile or the G2 hermetic
    harness) the old default-home snapshot silently mapped zero boards, so the
    ``before == after`` isolation assertion passed while proving nothing. The
    placeholder-only case matters too: the 0-byte ``boards/_archived/kanban.db``
    is not a Kanban board, so it cannot satisfy the guard. No live board and no
    ``hermes`` binary is needed here: every scenario is a throwaway home.
    """
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.delenv("HERMES_REAL_HOME", raising=False)

    expected_root = (empty_home / ".hermes").resolve()
    with pytest.raises(AssertionError) as excinfo:
        snapshot_live_boards()
    message = str(excinfo.value)
    assert str(expected_root) in message
    assert "HERMES_REAL_HOME" in message

    # A lone 0-byte archived placeholder is still "no readable board".
    placeholder = expected_root / "kanban" / "boards" / "_archived" / "kanban.db"
    placeholder.parent.mkdir(parents=True)
    placeholder.write_bytes(b"")
    with pytest.raises(AssertionError) as excinfo:
        snapshot_live_boards()
    message = str(excinfo.value)
    assert str(expected_root) in message
    assert "HERMES_REAL_HOME" in message

    # An explicit HERMES_REAL_HOME with one real board gives a usable snapshot.
    fake_home = tmp_path / "fake-real-home"
    board = fake_home / ".hermes" / "kanban" / "boards" / "board1" / "kanban.db"
    board.parent.mkdir(parents=True)
    conn = sqlite3.connect(board)
    try:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_REAL_HOME", str(fake_home))

    snapshot = snapshot_live_boards()
    assert str(board) in snapshot
    assert snapshot[str(board)] is not None
    assert snapshot[str(board)]["owned_count"] == 0
