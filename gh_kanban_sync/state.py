"""SQLite state store: entity <-> card mapping, delivery dedupe, approvals."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS entities (
          repo TEXT NOT NULL,
          kind TEXT NOT NULL CHECK (kind IN ('issue','pr')),
          number INTEGER NOT NULL,
          card_id TEXT,
          board TEXT,
          last_updated_at TEXT,
          last_head_sha TEXT,
          last_reviewed_sha TEXT,
          review_due_at TEXT,
          status TEXT,
          created_at TEXT NOT NULL,
          PRIMARY KEY (repo, kind, number)
        );
        CREATE TABLE IF NOT EXISTS deliveries (
          delivery_id TEXT PRIMARY KEY,
          event TEXT NOT NULL,
          received_at TEXT NOT NULL,
          outcome TEXT
        );
        CREATE TABLE IF NOT EXISTS pending_board_approvals (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL UNIQUE,
          card_id TEXT,
          requested_at TEXT NOT NULL,
          decided_at TEXT,
          decision TEXT
        );
        CREATE TABLE IF NOT EXISTS outside_pr_watch (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          number INTEGER NOT NULL,
          author TEXT,
          last_state TEXT,
          last_ci_state TEXT,
          last_review_key TEXT,
          last_checked_at TEXT,
          UNIQUE (repo, number)
        );
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        """,
    ),
]


def _split_sql(sql: str) -> list[str]:
    return [part.strip() for part in sql.split(";") if part.strip()]


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


ENTITY_FIELDS = (
    "card_id",
    "board",
    "last_updated_at",
    "last_head_sha",
    "last_reviewed_sha",
    "review_due_at",
    "status",
)

OUTSIDE_PR_FIELDS = (
    "author",
    "last_state",
    "last_ci_state",
    "last_review_key",
    "last_checked_at",
)


@dataclass
class Entity:
    repo: str
    kind: str
    number: int
    card_id: Optional[str] = None
    board: Optional[str] = None
    last_updated_at: Optional[str] = None
    last_head_sha: Optional[str] = None
    last_reviewed_sha: Optional[str] = None
    review_due_at: Optional[str] = None
    status: Optional[str] = None
    created_at: Optional[str] = None


class State:
    def __init__(self, path: Any) -> None:
        self.path = Path(path).expanduser() if str(path) != ":memory:" else Path(":memory:")
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    # -- lifecycle ----------------------------------------------------
    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "State":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- migrations ---------------------------------------------------
    def migrate(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                row[0]
                for row in self.conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            for version, sql in MIGRATIONS:
                if version in applied:
                    continue
                for statement in _split_sql(sql):
                    self.conn.execute(statement)
                self.conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (version, utcnow_iso()),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def schema_version(self) -> int:
        try:
            row = self.conn.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()
        except sqlite3.OperationalError:
            return 0
        return int(row[0]) if row and row[0] is not None else 0

    # -- entities -----------------------------------------------------
    @staticmethod
    def _row_to_entity(row: Optional[sqlite3.Row]) -> Optional[Entity]:
        if row is None:
            return None
        return Entity(**{key: row[key] for key in row.keys()})

    def get_entity(self, repo: str, kind: str, number: int) -> Optional[Entity]:
        row = self.conn.execute(
            "SELECT * FROM entities WHERE repo=? AND kind=? AND number=?",
            (repo, kind, int(number)),
        ).fetchone()
        return self._row_to_entity(row)

    def upsert_entity(self, repo: str, kind: str, number: int, **fields: Any) -> Entity:
        if kind not in ("issue", "pr"):
            raise ValueError("kind must be 'issue' or 'pr', got %r" % (kind,))
        unknown = set(fields) - set(ENTITY_FIELDS)
        if unknown:
            raise ValueError("unknown entity field(s): %s" % ", ".join(sorted(unknown)))
        number = int(number)

        existing = self.get_entity(repo, kind, number)
        if existing is None:
            columns = ["repo", "kind", "number", "created_at"] + [
                k for k in fields if fields[k] is not None or k in fields
            ]
            values = [repo, kind, number, utcnow_iso()] + [fields[k] for k in columns[4:]]
            placeholders = ",".join("?" for _ in columns)
            self.conn.execute(
                "INSERT INTO entities (%s) VALUES (%s)"
                % (", ".join(columns), placeholders),
                values,
            )
        elif fields:
            assignments = ", ".join("%s=?" % key for key in fields)
            self.conn.execute(
                "UPDATE entities SET %s WHERE repo=? AND kind=? AND number=?"
                % assignments,
                list(fields.values()) + [repo, kind, number],
            )
        entity = self.get_entity(repo, kind, number)
        assert entity is not None
        return entity

    def set_card(
        self,
        repo: str,
        kind: str,
        number: int,
        card_id: str,
        board: str,
        status: Optional[str] = None,
    ) -> Entity:
        return self.upsert_entity(
            repo, kind, number, card_id=card_id, board=board, status=status
        )

    # -- deliveries ---------------------------------------------------
    def mark_delivery(
        self, delivery_id: str, event: str, outcome: Optional[str] = None
    ) -> bool:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO deliveries"
                "(delivery_id, event, received_at, outcome) VALUES (?, ?, ?, ?)",
                (delivery_id, event, utcnow_iso(), outcome),
            )
            first = cursor.rowcount == 1
            self.conn.execute("COMMIT")
            return first
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def finish_delivery(self, delivery_id: str, outcome: str) -> None:
        self.conn.execute(
            "UPDATE deliveries SET outcome=? WHERE delivery_id=?",
            (outcome, delivery_id),
        )

    def last_delivery(self) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM deliveries ORDER BY received_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    # -- board approvals ---------------------------------------------
    def request_board_approval(self, repo: str) -> bool:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT id, decided_at FROM pending_board_approvals WHERE repo=?",
                (repo,),
            ).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO pending_board_approvals(repo, requested_at) VALUES (?, ?)",
                    (repo, utcnow_iso()),
                )
                result = True
            elif row["decided_at"] is None:
                result = False
            else:
                self.conn.execute(
                    "UPDATE pending_board_approvals SET card_id=NULL, requested_at=?, "
                    "decided_at=NULL, decision=NULL WHERE repo=?",
                    (utcnow_iso(), repo),
                )
                result = True
            self.conn.execute("COMMIT")
            return result
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def decide_board_approval(self, repo: str, decision: str) -> bool:
        if decision not in ("approved", "declined"):
            raise ValueError("decision must be 'approved' or 'declined'")
        cursor = self.conn.execute(
            "UPDATE pending_board_approvals SET decided_at=?, decision=? "
            "WHERE repo=? AND decided_at IS NULL",
            (utcnow_iso(), decision, repo),
        )
        return cursor.rowcount == 1

    def pending_approvals(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM pending_board_approvals WHERE decided_at IS NULL "
            "ORDER BY requested_at"
        ).fetchall()
        return [dict(row) for row in rows]

    # -- outside PR watch (C4) ---------------------------------------
    def upsert_outside_pr(self, repo: str, number: int, **fields: Any) -> dict:
        unknown = set(fields) - set(OUTSIDE_PR_FIELDS)
        if unknown:
            raise ValueError(
                "unknown outside_pr field(s): %s" % ", ".join(sorted(unknown))
            )
        number = int(number)
        if not fields:
            self.conn.execute(
                "INSERT OR IGNORE INTO outside_pr_watch(repo, number) VALUES (?, ?)",
                (repo, number),
            )
        else:
            columns = ["repo", "number"] + list(fields)
            placeholders = ",".join("?" for _ in columns)
            assignments = ", ".join("%s=excluded.%s" % (k, k) for k in fields)
            self.conn.execute(
                "INSERT INTO outside_pr_watch (%s) VALUES (%s) "
                "ON CONFLICT(repo, number) DO UPDATE SET %s"
                % (", ".join(columns), placeholders, assignments),
                [repo, number] + list(fields.values()),
            )
        row = self.conn.execute(
            "SELECT * FROM outside_pr_watch WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        assert row is not None
        return dict(row)

    def outside_prs(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM outside_pr_watch ORDER BY repo, number"
        ).fetchall()
        return [dict(row) for row in rows]

    # -- meta ---------------------------------------------------------
    def meta_get(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def meta_set(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def meta_items(self, prefix: str = "") -> list[tuple[str, str]]:
        """Return ``(key, value)`` pairs whose key starts with *prefix*.

        Filtering happens in Python on purpose: SQL ``LIKE`` treats ``_`` and
        ``%`` as wildcards and repo names may contain ``_``.
        """
        rows = self.conn.execute(
            "SELECT key, value FROM meta ORDER BY key"
        ).fetchall()
        return [
            (row[0], row[1])
            for row in rows
            if row[0].startswith(prefix)
        ]

    # -- status helpers ----------------------------------------------
    def entity_counts(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT repo, kind, COUNT(*) AS n FROM entities GROUP BY repo, kind "
            "ORDER BY repo, kind"
        ).fetchall()
        return [dict(row) for row in rows]
