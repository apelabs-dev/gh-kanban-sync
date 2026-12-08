from __future__ import annotations

import sqlite3

from gh_kanban_sync.state import State


def test_fresh_db_migrates_to_v1(tmp_path):
    store = State(tmp_path / "state.db")
    store.migrate()
    assert store.schema_version() == 1
    store.close()


def test_migrate_is_idempotent(tmp_path):
    store = State(tmp_path / "state.db")
    store.migrate()
    store.migrate()
    assert store.schema_version() == 1
    store.close()


def test_v0_db_upgrades(tmp_path):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()

    store = State(path)
    assert store.schema_version() == 0
    store.migrate()
    assert store.schema_version() == 1
    store.meta_set("hello", "world")
    assert store.meta_get("hello") == "world"
    store.close()


def test_mark_delivery_first_time_only(state):
    assert state.mark_delivery("d1", "issues") is True
    assert state.mark_delivery("d1", "issues") is False
    state.finish_delivery("d1", "handled")
    assert state.last_delivery()["outcome"] == "handled"


def test_entity_upsert_preserves_unspecified_fields(state):
    state.upsert_entity(
        "sur9e", "issue", 12, last_updated_at="2026-11-03T10:00:00Z", status="open"
    )
    state.upsert_entity("sur9e", "issue", 12, last_head_sha="abc")
    entity = state.get_entity("sur9e", "issue", 12)
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"
    assert entity.status == "open"
    assert entity.last_head_sha == "abc"


def test_entity_card_round_trip(state):
    state.upsert_entity("sur9e", "issue", 12, last_updated_at="2026-11-03T10:00:00Z")
    state.set_card("sur9e", "issue", 12, "t_abc", "sur9e", "triage")
    entity = state.get_entity("sur9e", "issue", 12)
    assert entity.card_id == "t_abc"
    assert entity.board == "sur9e"
    assert entity.status == "triage"
    assert entity.last_updated_at == "2026-11-03T10:00:00Z"
    assert entity.created_at.endswith("Z")


def test_entity_missing_returns_none(state):
    assert state.get_entity("sur9e", "pr", 999) is None


def test_pending_board_approvals(state):
    assert state.request_board_approval("example-org/new-repo") is True
    assert state.request_board_approval("example-org/new-repo") is False
    pending = state.pending_approvals()
    assert len(pending) == 1
    assert pending[0]["repo"] == "example-org/new-repo"

    assert state.decide_board_approval("example-org/new-repo", "approved") is True
    assert state.pending_approvals() == []

    # A decided repo can be requested again.
    assert state.request_board_approval("example-org/new-repo") is True
    assert len(state.pending_approvals()) == 1


def test_outside_pr_upsert_is_idempotent(state):
    state.upsert_outside_pr("other/repo", 7, author="octocat", last_state="open")
    state.upsert_outside_pr("other/repo", 7, last_state="merged")
    rows = state.outside_prs()
    assert len(rows) == 1
    assert rows[0]["last_state"] == "merged"
    assert rows[0]["author"] == "octocat"


def test_meta_default_and_set(state):
    assert state.meta_get("missing", "fallback") == "fallback"
    state.meta_set("k", "v")
    assert state.meta_get("k") == "v"
    state.meta_set("k", "v2")
    assert state.meta_get("k") == "v2"


def test_entity_counts(state):
    state.upsert_entity("sur9e", "issue", 1)
    state.upsert_entity("sur9e", "issue", 2)
    state.upsert_entity("sur9e", "pr", 3)
    counts = {(row["repo"], row["kind"]): row["n"] for row in state.entity_counts()}
    assert counts[("sur9e", "issue")] == 2
    assert counts[("sur9e", "pr")] == 1
