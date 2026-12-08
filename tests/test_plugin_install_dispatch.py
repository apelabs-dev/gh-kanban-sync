"""LIVE: a real ``hermes plugins install`` of this checkout dispatches events.

``hermes plugins validate`` and a ``version``/``status`` smoke only prove the
package imports. They miss the load shape that actually ships: Hermes copies the
plugin into ``$HERMES_HOME/plugins/gh-kanban-sync`` and imports it as
``hermes_plugins.<slug>``, where a feature module imported by its absolute name
never lands in the router the CLI reads -- ``events`` answers ``{}`` and every
webhook is ignored, both with rc 0.

This test installs through the documented ``file://`` route into a throwaway
``HERMES_HOME``, runs the installed CLI from a directory outside the checkout
(so no top-level ``gh_kanban_sync`` can be imported), and asserts a populated
registry, a handled dry-run event with its intended actions recorded, and no
outbound write. Live boards are fingerprint-compared before and after.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from gh_kanban_sync.kanban import scrubbed_env
from tests.live_boards import snapshot_live_boards

REPO_ROOT = Path(__file__).resolve().parents[1]


def _worktree_is_clean() -> bool:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and not proc.stdout.strip()


pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(shutil.which("hermes") is None, reason="hermes binary not found"),
    # ``hermes plugins install file://<path>`` git-clones the checkout, so it
    # installs the committed tree -- never uncommitted edits. Skipping on a dirty
    # tree keeps this test from silently proving something about old code.
    pytest.mark.skipif(
        not _worktree_is_clean(), reason="worktree has uncommitted changes; install clones HEAD"
    ),
]


def run(argv, env, cwd, timeout=900):
    return subprocess.run(
        [str(item) for item in argv],
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def json_line(proc):
    """The CLI prints one JSON object; tolerate any banner line before it."""
    for line in reversed(proc.stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError("no JSON in stdout: %r\nstderr: %r" % (proc.stdout, proc.stderr))


def test_installed_plugin_registers_and_handles_an_event(
    tmp_path, config_path, make_hermes_home
):
    home = make_hermes_home("home")
    env = scrubbed_env(home)
    # Run from outside the checkout: the review defect only shows when the
    # plugin's package is NOT importable by its absolute name from the cwd.
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    state_dir = tmp_path / "state"
    config_copy = tmp_path / "config.yaml"
    shutil.copy(str(config_path), str(config_copy))

    before = snapshot_live_boards()

    install = run(["hermes", "plugins", "install", "file://%s" % REPO_ROOT], env, cwd)
    assert install.returncode == 0, install.stderr[-2000:] + install.stdout[-2000:]
    enable = run(["hermes", "plugins", "enable", "gh-kanban-sync"], env, cwd)
    assert enable.returncode == 0, enable.stderr[-2000:]
    listing = run(["hermes", "plugins", "list"], env, cwd)
    assert listing.returncode == 0, listing.stderr[-2000:]
    assert "gh-kanban-sync" in listing.stdout
    assert "enabled" in listing.stdout

    events_proc = run(["hermes", "gh-sync", "events", "--json"], env, cwd)
    combined = events_proc.stdout + events_proc.stderr
    assert events_proc.returncode == 0, combined[-2000:]
    assert "No module named" not in combined, combined[-2000:]
    assert "skipping feature module" not in combined, combined[-2000:]
    events = json_line(events_proc)
    assert {
        "repository",
        "installation_repositories",
        "issues",
        "pull_request",
    } <= set(events), events

    status_proc = run(
        [
            "hermes",
            "gh-sync",
            "status",
            "--json",
            "--config",
            config_copy,
            "--state-dir",
            state_dir,
        ],
        env,
        cwd,
    )
    status_combined = status_proc.stdout + status_proc.stderr
    assert status_proc.returncode == 0, status_combined[-2000:]
    assert "No module named" not in status_combined, status_combined[-2000:]
    status = json_line(status_proc)
    assert status["handlers"].get("repository") == 1, status["handlers"]
    assert status["org"] == "example-org"
    assert status["dry_run"] is True

    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps(
            {
                "action": "created",
                "repository": {
                    "full_name": "example-org/new-thing",
                    "archived": False,
                    "disabled": False,
                },
                "installation": {"account": {"login": "example-org"}},
            }
        ),
        encoding="utf-8",
    )
    handle_proc = run(
        [
            "hermes",
            "gh-sync",
            "handle",
            "--event",
            "repository",
            "--delivery",
            "installed-plugin-1",
            "--file",
            payload,
            "--json",
            "--config",
            config_copy,
            "--state-dir",
            state_dir,
        ],
        env,
        cwd,
    )
    handle_combined = handle_proc.stdout + handle_proc.stderr
    assert handle_proc.returncode == 0, handle_combined[-2000:]
    result = json_line(handle_proc)
    assert result["status"] == "handled", result
    assert result["handlers_run"] == 1, result
    assert result["errors"] == [], result

    logged = [
        json.loads(line)
        for line in (state_dir / "dry-run.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ops = [entry["op"] for entry in logged]
    assert "kanban.create" in ops, ops
    assert "discord.send" in ops, ops
    # Dry-run means no board and no card were created in the throwaway home.
    assert not (home / "kanban" / "boards" / "new-thing").exists()
    boards = home / "kanban" / "boards"
    assert not boards.exists() or not any(boards.iterdir())

    assert snapshot_live_boards() == before, "live boards changed during the install run"
