"""Live isolation regression tests for ``scrubbed_env``.

Each test maps to one escape path in ``hermes_cli.kanban_db.kanban_home()``
(there are three; only two are real pre-fix escapes):

- ``test_scrubbed_env_profile_home_under_native_root_does_not_escape``: the
  primary production escape. The parent has no ``HERMES_KANBAN_HOME`` and its
  ``HERMES_HOME`` is a profile *under* the native ``~/.hermes``, so pre-fix
  ``get_default_hermes_root()`` collapses it back to the live root. This is the
  incident: ``~/.hermes/profiles/opencode`` and the reviewer's
  ``~/.hermes/profiles/reviewer/cache/scratch``.
- ``test_scrubbed_env_default_root_fallback_does_not_escape``: escape mode 2,
  an out-of-tree ``HERMES_HOME`` (e.g. ``$TMPDIR``). It already resolves to
  itself pre-fix, so the CLI stays isolated; the contract under test is that
  ``scrubbed_env`` pins ``HERMES_KANBAN_HOME`` explicitly. This is **not** the
  escape regression.
- ``test_scrubbed_env_ignores_inherited_kanban_home``: escape mode 3, an
  inherited decoy ``HERMES_KANBAN_HOME`` (as exported by the gateway) that must
  not win.
- ``test_write_path_stays_inside_throwaway_home``: write-path containment; it
  writes only to a throwaway root and must only ever run with the fix in place.
"""

from __future__ import annotations

import json
import sqlite3
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from gh_kanban_sync.kanban import KanbanAdapter, scrubbed_env
from tests.live_boards import real_hermes_root, snapshot_live_boards

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(shutil.which("hermes") is None, reason="hermes binary not found"),
]


def _live_slugs():
    """Live board slugs, derived lazily under the fail-closed real root.

    Resolving this at module import would silently degrade to an empty tuple
    when ``HOME`` is sanitized: the "did not escape" membership checks would then
    prove nothing. Deriving it per test routes the fail-closed guard message
    through the test instead of turning collection into the failure point.
    """
    boards_dir = real_hermes_root() / "kanban" / "boards"
    return tuple(sorted(path.parent.name for path in boards_dir.glob("*/kanban.db")))


def run_cli(argv, env, timeout=300):
    proc = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    assert proc.returncode == 0, "%s failed: %s" % (argv, proc.stderr[-2000:])
    return proc


def _json_payload(text: str):
    start = min(i for i, char in enumerate(text) if char in "[{")
    return json.loads(text[start:])


def test_scrubbed_env_profile_home_under_native_root_does_not_escape(monkeypatch):
    for name in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(name, raising=False)

    # A throwaway home *inside* the native root (the profile's own scratch area)
    # is the production shape: pre-fix get_default_hermes_root() collapses it to
    # ~/.hermes and the CLI reads the live boards.
    home = (
        Path.home()
        / ".hermes"
        / "profiles"
        / "opencode"
        / "cache"
        / "scratch"
        / ("iso-" + uuid.uuid4().hex)
    )
    home.mkdir(parents=True)
    try:
        live_slugs = _live_slugs()
        before = snapshot_live_boards()
        env = scrubbed_env(home)
        proc = run_cli(["hermes", "kanban", "boards", "list", "--json"], env)
        boards = _json_payload(proc.stdout)

        live = [
            (entry.get("slug"), entry.get("db_path"))
            for entry in boards
            if entry.get("slug") in live_slugs
        ]
        assert not live, "scrubbed_env escaped to live boards: %r" % (live,)
        for entry in boards:
            db_path = Path(entry["db_path"])
            assert db_path == home / "kanban.db" or home in db_path.parents, entry
        assert snapshot_live_boards() == before
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_scrubbed_env_default_root_fallback_does_not_escape(
    tmp_path, monkeypatch, make_hermes_home
):
    # Covers escape mode 2 (out-of-tree HERMES_HOME, already isolated pre-fix);
    # the HERMES_KANBAN_HOME pin is the contract. This is NOT the escape
    # regression.
    for name in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(name, raising=False)

    home = make_hermes_home("throwaway-home")

    live_slugs = _live_slugs()
    before = snapshot_live_boards()
    env = scrubbed_env(home)
    assert env["HERMES_KANBAN_HOME"] == str(home)
    proc = run_cli(["hermes", "kanban", "boards", "list", "--json"], env)
    boards = _json_payload(proc.stdout)

    slugs = [entry.get("slug") for entry in boards]
    assert not [slug for slug in slugs if slug in live_slugs], slugs
    for entry in boards:
        db_path = Path(entry["db_path"])
        assert db_path == home / "kanban.db" or home in db_path.parents, entry
    assert snapshot_live_boards() == before


def test_scrubbed_env_ignores_inherited_kanban_home(
    tmp_path, monkeypatch, make_hermes_home
):
    home = make_hermes_home("throwaway-home")
    inherited = tmp_path / "inherited-kanban-home"
    inherited.mkdir()
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(inherited))

    live_slugs = _live_slugs()
    before = snapshot_live_boards()
    env = scrubbed_env(home)
    proc = run_cli(["hermes", "kanban", "boards", "list", "--json"], env)
    boards = _json_payload(proc.stdout)

    slugs = [entry.get("slug") for entry in boards]
    assert not [slug for slug in slugs if slug in live_slugs], slugs
    for entry in boards:
        db_path = Path(entry["db_path"])
        assert db_path == home / "kanban.db" or home in db_path.parents, entry
    assert env["HERMES_KANBAN_HOME"] == str(home)
    assert snapshot_live_boards() == before
    assert before == snapshot_live_boards()


def test_write_path_stays_inside_throwaway_home(tmp_path, make_hermes_home):
    home = make_hermes_home("throwaway-home")
    board = "isolatedboard"
    env = scrubbed_env(home)

    before = snapshot_live_boards()

    run_cli(["hermes", "kanban", "init"], env)
    run_cli(["hermes", "kanban", "boards", "create", board], env)

    adapter = KanbanAdapter(
        home, dry_run=False, state_dir=tmp_path / "gh-kanban-sync-state"
    )
    created = adapter.create_card(
        "sur9e",
        12,
        kind="issue",
        title="Isolation card",
        body="Only written to the throwaway root.\n",
        board=board,
        triage=True,
        assignee="reviewer",
    )
    assert created["id"].startswith("t_")

    board_db = home / "kanban" / "boards" / board / "kanban.db"
    assert board_db.is_file()
    conn = sqlite3.connect(str(board_db))
    try:
        rows = conn.execute(
            "SELECT id, idempotency_key FROM tasks WHERE idempotency_key=?",
            ("gh:sur9e#12",),
        ).fetchall()
    finally:
        conn.close()
    assert rows == [(created["id"], "gh:sur9e#12")]

    after = snapshot_live_boards()
    assert after == before, "live boards changed:\nbefore=%r\nafter=%r" % (
        before,
        after,
    )
