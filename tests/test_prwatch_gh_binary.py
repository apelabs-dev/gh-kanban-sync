"""Unit tests: gh binary resolution must never guess an install prefix.

Regression: cron runs with a PATH that excludes ``~/.local/bin`` (where gh
actually lives on this host), and the old fallback was a hardcoded
``/opt/homebrew/bin/gh``. Every pr-watch call then failed with
``FileNotFoundError: /opt/homebrew/bin/gh``, which reads like a broken install
rather than a missing PATH entry.
"""

from __future__ import annotations

import os

import pytest

from gh_kanban_sync import prwatch


def test_override_wins_over_path():
    assert (
        prwatch.resolve_gh_binary(
            env={"PRWATCH_GH": "/custom/gh"}, which=lambda _: "/from/path/gh"
        )
        == "/custom/gh"
    )


def test_path_hit_beats_candidates():
    assert (
        prwatch.resolve_gh_binary(env={}, which=lambda _: "/from/path/gh")
        == "/from/path/gh"
    )


def test_local_bin_candidate_is_probed_first_when_path_misses():
    probed = []

    def executable(path: str) -> bool:
        probed.append(path)
        return path.endswith(".local/bin/gh")

    got = prwatch.resolve_gh_binary(
        env={}, which=lambda _: None, is_executable=executable
    )
    assert got == os.path.expanduser("~/.local/bin/gh")
    # The homebrew prefix is no longer trusted first — that was the bug.
    assert probed[0] == os.path.expanduser("~/.local/bin/gh")


def test_missing_binary_raises_a_named_error():
    with pytest.raises(prwatch.GhNotFound) as excinfo:
        prwatch.resolve_gh_binary(
            env={}, which=lambda _: None, is_executable=lambda _p: False
        )
    # The message names the binary, not a stale absolute path.
    assert "gh CLI not found" in str(excinfo.value)
    assert "PRWATCH_GH" in str(excinfo.value)


def test_ghcli_uses_the_resolver(monkeypatch):
    monkeypatch.setattr(prwatch, "resolve_gh_binary", lambda **_kw: "/resolved/gh")
    assert prwatch.GhCli().binary == "/resolved/gh"


def test_explicit_binary_still_wins(monkeypatch):
    monkeypatch.setattr(prwatch, "resolve_gh_binary", lambda **_kw: "/resolved/gh")
    assert prwatch.GhCli(binary="/explicit/gh").binary == "/explicit/gh"
