"""Read-only snapshots of the real ~/.hermes Kanban boards.

The macOS system ``sqlite3`` binary cannot open these with ``file:...?mode=ro``;
Python's ``sqlite3`` with ``uri=True`` can. Never open a live DB read-write.

The live boards are shared with the maintainer's other work, so cards appear and move
on them while a live test runs. A plain task COUNT therefore flakes on
unrelated activity. Instead each board is fingerprinted on the rows gh-sync (or
a gh-sync test) could have produced, and on the mutation surfaces those rows
carry:

* ownership - a row is owned when its idempotency key starts with ``gh:`` /
  ``gh-board:``, OR when its title matches a form gh-sync itself writes. The
  title forms below are derived from the code, not guessed:
    - ``gh_kanban_sync/issues.py::issue_title`` -> ``[sur9e#12] Crash on sync``
    - ``gh_kanban_sync/issues.py`` triager card -> ``triage sur9e#12``
    - ``gh_kanban_sync/prs.py::_ensure_card``   -> ``Review PR #44 - ...``
      (re-posts/rounds keep the ``Review PR #...`` / ``Re-review PR #...`` form)
    - ``gh_kanban_sync/discovery.py``           -> ``Create board for example-org/sur9e?``
    - dry-run/legacy fixture titles             -> ``Triage imported issue``,
      ``Triage: sur9e#12``
    - the live isolation probe in ``tests/test_issues.py`` -> ``isolation proof``
  This matters because the live matrix creates its fixture cards through the
  plain CLI *without* an idempotency key (``_live_create`` in
  ``tests/test_issues.py``), so key-only ownership misses them.
* per owned row: (id, status, assignee, title, body hash, created stamp,
  completed stamp, updated stamp). The stamp slots are always present in the
  tuple; a schema that lacks one of those columns contributes ``""`` there, so
  an optional ``updated_at`` is fingerprinted when it exists and the snapshot
  still works (and stays comparable) on the shipped schema, which has none.
* per board: the count and max id of ``task_comments``, ``task_events`` and
  ``task_refs`` rows restricted to owned task ids, so a body-only or
  comment-only write is visible. Columns are introspected with ``PRAGMA
  table_info`` so a leaner schema does not break the snapshot.

Foreign cards (no gh-sync key, no gh-sync title) are deliberately ignored: they
are other people's live work. The dict KEYS are the board DB paths, so a test
that creates a live board (the old ``isolationdb`` / ``harnessdb`` escape) still
fails the comparison.

What an unchanged snapshot means: no gh-sync-owned row and no gh-sync-owned
mutation surface changed between the two reads. It is *not* proof that nothing
at all was written to a live board.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path

OWNED_KEY_PREFIXES = ("gh:", "gh-board:")

# Title forms gh-sync handlers and their live fixtures actually write. See the
# module docstring for the exact call site behind each pattern.
OWNED_TITLE_PATTERNS = (
    re.compile(r"^\[[\w.-]+#\d+\]"),  # issue / triage-parent card title
    re.compile(r"^triage [\w.-]+#\d+\b"),  # triager card
    re.compile(r"^(?:re-)?review PR #\d+", re.IGNORECASE),  # PR review card
    re.compile(r"^Create board for "),  # discovery prompt card
    re.compile(r"^Triage: .*#"),  # legacy ``Triage: <repo>#<n>`` form
    re.compile(r"^Triage imported issue$"),  # dry-run fixture card
    re.compile(r"^isolation proof$"),  # live isolation probe
)

# Columns fingerprinted per owned row (only those the schema actually has).
_ROW_COLUMNS = ("title", "status", "assignee", "body", "idempotency_key")
# Timestamps fingerprinted per owned row. ``updated_at`` is optional: the shipped
# core schema has no such column, but a schema that adds one must still move the
# snapshot. Each slot is emitted unconditionally ("" when the column is absent).
_STAMP_COLUMNS = ("created_at", "completed_at", "updated_at")
# Tables whose rows attached to an owned card must be visible in the snapshot.
_SURFACE_TABLES = ("task_comments", "task_events", "task_refs")


def _columns(conn, table):
    return [row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)]


def _owned_key(key) -> bool:
    return isinstance(key, str) and key.startswith(OWNED_KEY_PREFIXES)


def _owned_title(title) -> bool:
    if not isinstance(title, str):
        return False
    return any(pattern.search(title) for pattern in OWNED_TITLE_PATTERNS)


def _body_digest(body) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:16]


def _fingerprint(path: Path):
    if not path.exists():
        return None
    conn = None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        task_columns = _columns(conn, "tasks")
        if "id" not in task_columns:
            # Not a Kanban board (e.g. the empty boards/_archived placeholder
            # DB): nothing gh-sync could own.
            return None

        selected = [name for name in _ROW_COLUMNS if name in task_columns]
        stamps = [name for name in _STAMP_COLUMNS if name in task_columns]
        sql = "SELECT %s FROM tasks ORDER BY id" % ", ".join(
            ["id"] + ["COALESCE(%s, '')" % name for name in selected + stamps]
        )

        owned = []
        titled = 0
        for row in conn.execute(sql).fetchall():
            values = dict(zip(selected + stamps, row[1:]))
            title = values.get("title", "")
            title_owned = _owned_title(title)
            if title_owned:
                titled += 1
            if not (title_owned or _owned_key(values.get("idempotency_key"))):
                continue  # foreign card: not gh-sync's to write
            owned.append(
                (
                    row[0],
                    values.get("status", ""),
                    values.get("assignee", "") or "",
                    title,
                    _body_digest(values.get("body")),
                    values.get("created_at", ""),
                    values.get("completed_at", ""),
                    values.get("updated_at", ""),
                )
            )

        owned_ids = [row[0] for row in owned]
        surfaces = {}
        for table in _SURFACE_TABLES:
            columns = _columns(conn, table)
            if "task_id" not in columns:
                continue
            if not owned_ids:
                surfaces[table] = (0, 0)
                continue
            stamp = "id" if "id" in columns else "rowid"
            marks = ",".join("?" for _ in owned_ids)
            count, latest = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(%s), 0) FROM %s WHERE task_id IN (%s)"
                % (stamp, table, marks),
                owned_ids,
            ).fetchone()
            surfaces[table] = (int(count), int(latest))

        return {
            "owned": owned,
            "owned_count": len(owned),
            # Rows carrying a gh-sync title form. Not zero on a healthy board
            # because the unkeyed live-matrix fixtures count as owned.
            "titled": titled,
            "surfaces": surfaces,
        }
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def board_db_paths(home=None) -> list:
    """Every candidate board DB under a Hermes home: the root DB + named boards.

    Pure path enumeration, no I/O beyond one directory listing. Callers that
    need real boards only must filter with ``live_board_paths``.
    """
    root = Path(home).expanduser() if home is not None else Path.home() / ".hermes"
    paths = [root / "kanban.db"]
    boards = root / "kanban" / "boards"
    if boards.is_dir():
        paths.extend(sorted(boards.glob("*/kanban.db")))
    return paths


def is_kanban_board(path) -> bool:
    """True only for a readable DB whose ``tasks`` table carries an ``id`` column.

    A named-board directory can hold something that is not a board: this box has
    a 0-byte ``boards/_archived/kanban.db`` placeholder, and a board can be
    created while its DB is still empty. Those are skipped, not treated as read
    failures. A DB that exists with content but cannot be read raises, because
    that is a real board and silently dropping it would hide a live read error.
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            return "id" in _columns(conn, "tasks")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise sqlite3.DatabaseError(
            "live board %s exists but cannot be read: %s" % (path, exc)
        ) from exc


def live_board_paths(home=None) -> list:
    """The real Kanban board DBs under a Hermes home, in snapshot order.

    Same discovery and "not a Kanban board" rule as ``snapshot_live_boards`` /
    ``_fingerprint``: a DB without a ``tasks`` table carrying an ``id`` column is
    skipped. Tests that count live boards must import this instead of globbing,
    so the placeholder cannot leak into a required-path list.
    """
    return [path for path in board_db_paths(home) if is_kanban_board(path)]


def assert_real_hermes_root(root) -> list:
    """Fail closed when the resolved root has no readable Kanban board.

    An empty live-board snapshot compares two empty homes and proves nothing, so
    a sanitized ``HOME`` (or a wrong ``HERMES_REAL_HOME``) must not silently turn
    a live isolation test into a vacuous check. Returns the board paths.
    """
    root = Path(root).resolve()
    boards = live_board_paths(root)
    if not boards:
        raise AssertionError(
            "real Hermes root %s has no readable Kanban board; the live-board "
            "snapshot would be vacuous. When HOME is sanitized, point "
            "HERMES_REAL_HOME at the operator's real home." % root
        )
    return boards


def real_hermes_root():
    """The operator's real Hermes root, even from a sanitized process env.

    Live-board snapshots must fingerprint the real boards. If ``Path.home()`` is
    redirected (or ``HOME`` is unset) by a reviewer/worker profile, the snapshot
    would silently compare two empty homes and prove nothing. ``HERMES_REAL_HOME``
    is the explicit escape hatch for those sanitized runs; otherwise use the
    process home. The resolved root must expose a readable board, or this fails
    closed (see :func:`assert_real_hermes_root`).
    """
    home = os.environ.get("HERMES_REAL_HOME") or str(Path.home())
    root = (Path(home).expanduser() / ".hermes").expanduser()
    assert_real_hermes_root(root)
    return root.resolve()


def snapshot_live_boards(home=None) -> dict:
    """Map every live board DB path to its gh-sync fingerprint (None if absent/unreadable).

    With no explicit ``home`` the snapshot is taken under the fail-closed real
    root, so a sanitized ``HOME`` cannot make the comparison vacuous. Callers
    that pass ``home=`` keep the permissive throwaway-root behaviour.
    """
    root = real_hermes_root() if home is None else home
    return {str(path): _fingerprint(path) for path in board_db_paths(root)}
