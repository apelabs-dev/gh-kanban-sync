"""Non-live tests for deploy/gh_webhook_forward.sh.

A fake ``gh`` on PATH records every invocation and serves fixture JSON; the
wrapper itself must do the stale-hook selection. A fake HOME keeps the real
secret file out of reach.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "deploy" / "gh_webhook_forward.sh"

ORG = "example-org"
FORWARDER_URL = "https://webhook-forwarder.github.com/hook"
TARGET_URL = "http://localhost:8644/webhooks/gh-kanban-sync"
SECRET = "sup3r-s3cret-do-not-leak-42"

FAKE_GH = """#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]
log = os.environ.get("FAKE_GH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(argv) + "\\n")

if argv[:1] == ["api"]:
    if "-X" in argv:
        method = argv[argv.index("-X") + 1]
        if method.upper() == "DELETE":
            sys.exit(int(os.environ.get("FAKE_GH_DELETE_RC", "0")))
        sys.exit(0)
    rc = int(os.environ.get("FAKE_GH_LIST_RC", "0"))
    if rc != 0:
        sys.stderr.write("fake gh: list failed\\n")
        sys.exit(rc)
    path = os.environ.get("FAKE_GH_HOOKS_FILE")
    if path:
        with open(path, encoding="utf-8") as handle:
            sys.stdout.write(handle.read())
    else:
        sys.stdout.write("[]")
    sys.exit(0)

if argv[:2] == ["webhook", "forward"]:
    sys.exit(int(os.environ.get("FAKE_GH_FORWARD_RC", "0")))

sys.exit(0)
"""


def _make_home(tmp_path, secret=SECRET):
    home = tmp_path / "home"
    secrets = home / ".hermes" / "secrets"
    secrets.mkdir(parents=True)
    if secret is not None:
        (secrets / "gh-kanban-sync-webhook.secret").write_text(
            secret, encoding="utf-8"
        )
    return home


def _run(tmp_path, hooks=None, *, secret=SECRET, list_rc=0, delete_rc=0, org=ORG):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake_gh = bindir / "gh"
    fake_gh.write_text(FAKE_GH, encoding="utf-8")
    fake_gh.chmod(0o755)

    home = _make_home(tmp_path, secret=secret)
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(json.dumps(hooks if hooks is not None else []), encoding="utf-8")
    log = tmp_path / "gh-calls.jsonl"

    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PATH": str(bindir) + os.pathsep + env.get("PATH", ""),
            "FAKE_GH_LOG": str(log),
            "FAKE_GH_HOOKS_FILE": str(hooks_file),
            "FAKE_GH_LIST_RC": str(list_rc),
            "FAKE_GH_DELETE_RC": str(delete_rc),
        }
    )
    env.pop("GH_WEBHOOK_PYTHON", None)

    argv = ["bash", str(WRAPPER)]
    if org is not None:
        argv.append("--org=%s" % org)
    proc = subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    records = []
    if log.exists():
        records = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return proc, records


def _forward_records(records):
    return [record for record in records if record[:2] == ["webhook", "forward"]]


def _delete_urls(records):
    urls = []
    for record in records:
        if record[:1] == ["api"] and "-X" in record:
            if record[record.index("-X") + 1].upper() == "DELETE":
                urls.append(record[-1])
    return urls


def _expected_forward(org=ORG, secret=SECRET):
    return [
        "webhook",
        "forward",
        "--org=%s" % org,
        "--events=issues,pull_request,issue_comment,repository",
        "--url=%s" % TARGET_URL,
        "--secret",
        secret,
    ]


def test_stale_forwarder_hook_is_deleted_then_forwarder_execs(tmp_path):
    hooks = [
        {"id": 101, "name": "cli", "config": {"url": FORWARDER_URL}},
        {"id": 202, "name": "web", "config": {"url": "https://example.test/other"}},
    ]
    proc, records = _run(tmp_path, hooks)

    assert proc.returncode == 0, proc.stderr
    assert _delete_urls(records) == ["/orgs/%s/hooks/101" % ORG]
    assert "gh-webhook-forward: deleted stale forwarder hook 101" in proc.stdout
    assert _forward_records(records) == [_expected_forward()]

    # Pagination flags must reach the list call so a stale hook beyond the
    # first page cannot hide.
    list_calls = [
        record for record in records if record[:1] == ["api"] and "-X" not in record
    ]
    assert list_calls == [
        ["api", "--paginate", "--slurp", "/orgs/%s/hooks" % ORG]
    ]


def test_no_hooks_does_not_delete_and_execs_forwarder(tmp_path):
    proc, records = _run(tmp_path, [])

    assert proc.returncode == 0, proc.stderr
    assert _delete_urls(records) == []
    assert proc.stdout == ""
    assert _forward_records(records) == [_expected_forward()]


def test_other_hooks_are_never_deleted(tmp_path):
    hooks = [
        {"id": 303, "name": "cli", "config": {"url": "https://example.test/other"}},
        {"id": 404, "name": "web", "config": {"url": FORWARDER_URL}},
    ]
    proc, records = _run(tmp_path, hooks)

    assert proc.returncode == 0, proc.stderr
    assert _delete_urls(records) == []
    assert _forward_records(records) == [_expected_forward()]


def test_list_failure_exits_nonzero_and_does_not_exec(tmp_path):
    proc, records = _run(tmp_path, [], list_rc=1)

    assert proc.returncode != 0
    assert _forward_records(records) == []
    stderr_lines = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(stderr_lines) == 1
    assert "failed to list hooks" in stderr_lines[0]


def test_delete_failure_exits_nonzero_and_does_not_exec(tmp_path):
    hooks = [{"id": 606, "name": "cli", "config": {"url": FORWARDER_URL}}]
    proc, records = _run(tmp_path, hooks, delete_rc=1)

    assert proc.returncode != 0
    assert _delete_urls(records) == ["/orgs/%s/hooks/606" % ORG]
    assert _forward_records(records) == []
    stderr_lines = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(stderr_lines) == 1
    assert "failed to delete stale forwarder hook 606" in stderr_lines[0]


def test_slurped_page_shape_from_paginate_is_flattened(tmp_path):
    """`gh api --paginate --slurp` returns an array of page arrays.

    The committed fixtures above use a flat array; production always sees the
    slurped shape, so the flattening path needs its own test.
    """
    page_one = [{"id": 202, "name": "web", "config": {"url": "https://example.test/other"}}]
    page_two = [{"id": 707449578, "name": "cli", "config": {"url": FORWARDER_URL}}]
    proc, records = _run(tmp_path, [page_one, page_two])

    assert proc.returncode == 0, proc.stderr
    assert _delete_urls(records) == ["/orgs/%s/hooks/707449578" % ORG]
    assert _forward_records(records) == [_expected_forward()]


def test_secret_never_leaks_except_as_forward_secret_arg(tmp_path):
    hooks = [{"id": 505, "name": "cli", "config": {"url": FORWARDER_URL}}]
    proc, records = _run(tmp_path, hooks)

    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert SECRET not in combined

    for record in records:
        if record[:2] == ["webhook", "forward"]:
            assert record == _expected_forward()
            assert record[-2] == "--secret"
            assert record[-1] == SECRET
            continue
        assert all(SECRET not in arg for arg in record)


def test_missing_secret_exits_nonzero_without_exec(tmp_path):
    proc, records = _run(tmp_path, [], secret=None)

    assert proc.returncode != 0
    assert _forward_records(records) == []
    stderr_lines = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(stderr_lines) == 1
    assert "cannot read webhook secret" in stderr_lines[0]


def test_missing_org_exits_2_without_touching_gh(tmp_path):
    proc, records = _run(tmp_path, [], org=None)

    assert proc.returncode == 2
    assert records == []
    assert proc.stdout == ""
    assert "--org=<org> is required" in proc.stderr


def test_empty_org_exits_2_without_touching_gh(tmp_path):
    proc, records = _run(tmp_path, [], org="")

    assert proc.returncode == 2
    assert records == []
    assert "--org=<org> is required" in proc.stderr
