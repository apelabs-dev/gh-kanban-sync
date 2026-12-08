"""End-to-end forwarder alert contract.

The 12:30 PST false alarm: a quiet forwarder (last delivery 2h22m old) while a
repo's ``updated_at`` was 6 minutes old.  Repo stamps move for pushes, settings
and bot branch pushes the forwarder does not subscribe to, so they are not
evidence of a broken forwarder.  These tests drive the real shell wrapper with
a ``gh-sync`` shim that runs the real ``forwarder.health`` against a real
``State`` and a fake ``ps`` output.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "gh_kanban_sync_reconcile.sh"

PS_ALIVE = (
    "  111 /usr/local/bin/gh webhook forward "
    "--org=example-org "
    "--url=http://localhost:8644/webhooks/gh-kanban-sync --secret x\n"
)

FAKE_SCENARIO = """#!/usr/bin/env python3
import inspect
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.environ["GH_SYNC_REPO"])
from gh_kanban_sync import forwarder
from gh_kanban_sync.state import State


class FakeGh:
    def __init__(self, repos):
        self.repos = repos
        self.calls = []

    def get_all(self, path, params=None):
        self.calls.append(path)
        return self.repos


def iso_ago(seconds):
    stamp = datetime.now(timezone.utc).timestamp() - seconds
    return (
        datetime.fromtimestamp(stamp, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


db = Path(os.environ["FAKE_STATE_DB"])
db.parent.mkdir(parents=True, exist_ok=True)
state = State(db)
state.migrate()
state.mark_delivery("d1", "issues")
state.finish_delivery("d1", "handled")
state.conn.execute(
    "UPDATE deliveries SET received_at=? WHERE delivery_id='d1'",
    (iso_ago(int(os.environ["FAKE_EVENT_AGE"])),),
)

gh = FakeGh(
    [{"full_name": "example-org/x", "updated_at": iso_ago(6 * 60)}]
)
ctx = SimpleNamespace(
    state=state,
    gh=gh,
    config=SimpleNamespace(org="example-org"),
    logger=logging.getLogger("tests.shim"),
)

kwargs = {"ps_output": os.environ["FAKE_PS_OUTPUT"], "stale_after": 1800}
try:
    params = inspect.signature(forwarder.health).parameters
except Exception:
    params = {}
if "record_state" in params:
    kwargs["record_state"] = True
result = forwarder.health(ctx, **kwargs)

Path(os.environ["FAKE_CALL_LOG"]).write_text(str(len(gh.calls)) + "\\n")
print(json.dumps({"repos": 1, "kinds": {}, "errors": [], "forwarder": result}))
sys.exit(0)
"""


def _run_scenario(tmp_path, repo_root, *, event_age=142 * 60, ps_output=PS_ALIVE):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "gh-sync"
    shim.write_text(FAKE_SCENARIO, encoding="utf-8")
    shim.chmod(0o755)

    script = Path(repo_root) / "deploy" / "gh_kanban_sync_reconcile.sh"
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    call_log = tmp_path / "calls.txt"
    env = dict(os.environ)
    env.update(
        {
            "GH_SYNC_BIN": str(shim),
            "GH_SYNC_PYTHON": sys.executable,
            "GH_SYNC_REPO": str(repo_root),
            "FAKE_STATE_DB": str(tmp_path / "state" / "state.db"),
            "FAKE_EVENT_AGE": str(event_age),
            "FAKE_PS_OUTPUT": ps_output,
            "FAKE_CALL_LOG": str(call_log),
            "TMPDIR": str(tmpdir),
        }
    )
    for name in ("GH_SYNC_CONFIG", "GH_SYNC_STATE_DIR"):
        env.pop(name, None)

    proc = subprocess.run(
        ["bash", str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = None
    if call_log.is_file():
        calls = int(call_log.read_text(encoding="utf-8").strip())
    return proc, calls


def test_1230_false_alarm_produces_no_output_and_no_org_repo_calls(
    tmp_path, repo_root
):
    proc, calls = _run_scenario(tmp_path, repo_root)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == "", "clean run must print zero bytes, got: %r" % proc.stdout
    assert calls == 0, "forwarder.health() must make zero org-repos API calls"

    # A genuine forwarder notice is evidence-based and must never be gated on
    # repo activity: a dead forwarder on a first run prints its line here.
    down_dir = tmp_path / "down"
    down_dir.mkdir()
    down, down_calls = _run_scenario(down_dir, repo_root, ps_output="")
    assert down.returncode == 0, down.stdout + down.stderr
    assert down.stdout.strip().startswith("gh-sync:")
    assert "com.hermes.gh-webhook-forward" in down.stdout
    assert down_calls == 0


def test_alive_run_is_silent_even_with_stale_event_age(tmp_path, repo_root):
    proc, calls = _run_scenario(
        tmp_path, repo_root, event_age=10 * 60, ps_output=PS_ALIVE
    )
    assert proc.returncode == 0
    assert proc.stdout == ""
    assert calls == 0
