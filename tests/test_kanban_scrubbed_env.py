from __future__ import annotations

from pathlib import Path

import pytest

from gh_kanban_sync.kanban import scrubbed_env


def test_scrubbed_env_pins_both_homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_KANBAN_HOME", "/live/hermes")
    monkeypatch.setenv("HERMES_KANBAN_DB", "/live/kanban.db")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "live-board")

    env = scrubbed_env(home)

    assert env["HERMES_HOME"] == str(home)
    assert env["HERMES_KANBAN_HOME"] == str(home)
    assert "HERMES_KANBAN_DB" not in env
    assert "HERMES_KANBAN_BOARD" not in env


def test_extra_cannot_reintroduce_live_kanban_overrides(tmp_path):
    home = tmp_path / "home"

    env = scrubbed_env(
        home,
        {
            "HERMES_KANBAN_HOME": "/live/hermes",
            "HERMES_KANBAN_DB": "/live/kanban.db",
            "HERMES_KANBAN_BOARD": "live-board",
            "GH_SYNC_DEBUG": "1",
        },
    )

    assert env["GH_SYNC_DEBUG"] == "1"
    assert env["HERMES_KANBAN_HOME"] == str(home)
    assert "HERMES_KANBAN_DB" not in env
    assert "HERMES_KANBAN_BOARD" not in env


def test_production_home_matches_default_hermes_root(monkeypatch):
    home = Path.home() / ".hermes"
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    env = scrubbed_env(home)

    assert env["HERMES_KANBAN_HOME"] == str(home)
    assert env["HERMES_HOME"] == str(home)

    constants = pytest.importorskip("hermes_constants")
    assert Path(env["HERMES_KANBAN_HOME"]) == constants.get_default_hermes_root()


def test_shared_root_replaces_both_homes(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "reviewer"
    profile.mkdir(parents=True)
    shared = tmp_path / "shared"
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(profile))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "live-board")

    env = scrubbed_env(profile, shared_home=shared)

    assert env["HERMES_HOME"] == str(shared)
    assert env["HERMES_KANBAN_HOME"] == str(shared)
    assert "HERMES_KANBAN_BOARD" not in env
    for value in env.values():
        assert str(profile) not in str(value)


def test_shared_root_keeps_an_inherited_db_inside_it(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    shared = tmp_path / "shared"
    inherited = shared / "kanban" / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(inherited))

    env = scrubbed_env(profile, shared_home=shared)

    assert env["HERMES_KANBAN_DB"] == str(inherited)


@pytest.mark.parametrize("db_name", ["kanban.db", "elsewhere/kanban.db"])
def test_shared_root_drops_an_inherited_db_outside_it(
    tmp_path, monkeypatch, db_name
):
    profile = tmp_path / "profile"
    shared = tmp_path / "shared"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / db_name))

    env = scrubbed_env(profile, shared_home=shared)

    assert "HERMES_KANBAN_DB" not in env


def test_extra_cannot_reintroduce_live_context_with_shared_root(
    tmp_path, monkeypatch
):
    profile = tmp_path / "profile"
    shared = tmp_path / "shared"
    inherited = shared / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(inherited))

    env = scrubbed_env(
        profile,
        {
            "HERMES_KANBAN_HOME": "/live/hermes",
            "HERMES_KANBAN_DB": "/live/kanban.db",
            "HERMES_KANBAN_BOARD": "live-board",
            "GH_SYNC_DEBUG": "1",
        },
        shared_home=shared,
    )

    assert env["GH_SYNC_DEBUG"] == "1"
    assert env["HERMES_KANBAN_HOME"] == str(shared)
    assert "HERMES_KANBAN_BOARD" not in env
    assert env["HERMES_KANBAN_DB"] == str(inherited)


def test_shared_unset_still_drops_an_inherited_db_inside_the_home(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban.db"))

    env = scrubbed_env(home)

    assert env["HERMES_HOME"] == str(home)
    assert env["HERMES_KANBAN_HOME"] == str(home)
    assert "HERMES_KANBAN_DB" not in env


def test_shared_home_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))

    env = scrubbed_env(tmp_path / "profile", shared_home="~/shared")

    assert env["HERMES_HOME"] == str(tmp_path / "user-home" / "shared")
    assert env["HERMES_KANBAN_HOME"] == str(tmp_path / "user-home" / "shared")


def test_adapter_passes_the_shared_root_to_children(tmp_path):
    from gh_kanban_sync.kanban import KanbanAdapter
    from tests.fakes import RecorderRunner

    shared = tmp_path / "shared"
    runner = RecorderRunner()
    adapter = KanbanAdapter(
        tmp_path / "profile",
        runner=runner,
        dry_run=False,
        state_dir=tmp_path / "state",
        shared_home=shared,
    )

    adapter.show("t_3d755bf6", board="sur9e")

    assert runner.calls[0]["env"]["HERMES_HOME"] == str(shared)
    assert runner.calls[0]["env"]["HERMES_KANBAN_HOME"] == str(shared)
