from __future__ import annotations

import hashlib
import hmac
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "gh_kanban_sync_reconcile.sh"
PLIST = REPO_ROOT / "deploy" / "com.hermes.gh-webhook-forward.plist"
WRAPPER = REPO_ROOT / "deploy" / "gh_kanban_sync_webhook.py"


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()


FAKE_GH_SYNC = """#!/usr/bin/env python3
import json
import os
import sys

mode = os.environ.get("FAKE_RECONCILE_MODE", "clean")
if mode == "fail":
    sys.stderr.write("gh-sync: boom\\n")
    sys.exit(3)
if mode == "errors":
    print(json.dumps({
        "repos": 1,
        "kinds": {},
        "errors": ["example-org/x issue: RuntimeError: kaboom"],
    }))
elif mode == "partial":
    print(json.dumps({
        "repos": 2,
        "kinds": {},
        "errors": ["repo-a pr: boom"],
        "processed": 2,
        "warnings": ["repo-a pr: 1 row(s) failed; first: boom"],
    }))
elif mode == "all_failed":
    print(json.dumps({
        "repos": 2,
        "kinds": {},
        "errors": ["boom"],
        "processed": 0,
    }))
elif mode == "forwarder":
    print(json.dumps({
        "repos": 1,
        "kinds": {},
        "errors": [],
        "forwarder": {"line": "gh-sync: stale forwarder"},
    }))
elif mode == "notifications":
    print(json.dumps({
        "repos": 1,
        "kinds": {},
        "errors": [],
        "notifications": json.loads(os.environ["FAKE_NOTIFICATIONS"]),
    }))
else:
    print(json.dumps({"repos": 1, "kinds": {}, "errors": []}))
sys.exit(0)
"""


def _fake_bin(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "gh-sync"
    shim.write_text(FAKE_GH_SYNC, encoding="utf-8")
    shim.chmod(0o755)
    return shim


def _run_reconcile(tmp_path, shim, mode, extra_env=None):
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["GH_SYNC_BIN"] = str(shim)
    env["FAKE_RECONCILE_MODE"] = mode
    env["TMPDIR"] = str(tmpdir)
    env.pop("GH_SYNC_PYTHON", None)
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _fake_hermes_send(bindir, log_path):
    fake_hermes = bindir / "hermes"
    fake_hermes.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "log = os.environ.get('FAKE_HERMES_SEND_LOG')\n"
        "if log:\n"
        "    with open(log, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)
    return fake_hermes


def test_plist_label_and_settings():
    with PLIST.open("rb") as handle:
        data = plistlib.load(handle)

    assert data["Label"] == "com.hermes.gh-webhook-forward"
    assert "gateway" not in data["Label"].lower()
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] is True
    assert data["ThrottleInterval"] == 60
    assert data["StandardOutPath"].endswith("gh-webhook-forward.log")
    assert data["StandardErrorPath"].endswith("gh-webhook-forward.log")
    assert data["StandardOutPath"].startswith("__HOME__/")

    # The plist is a portable template: launchd cannot expand $HOME in an
    # EnvironmentVariables entry, so the operator pins it at install time and
    # the org is substituted for __ORG__. No per-box path may be hardcoded
    # (the repo hygiene test enforces the same rule tree-wide).
    assert "HOME" not in data["EnvironmentVariables"]
    assert "PATH" in data["EnvironmentVariables"]

    argv = data["ProgramArguments"]
    assert argv[0] == "/bin/bash"
    assert argv[1] == "__HOME__/.hermes/scripts/gh_webhook_forward.sh"
    assert argv[2] == "--org=__ORG__"
    assert len(argv) == 3
    # The wrapper owns the forwarder flags and reads the secret itself, so the
    # plist no longer expands the secret or hardcodes the forwarder URL. The
    # events/url/secret contract lives in deploy/gh_webhook_forward.sh and is
    # covered by tests/test_forwarder_wrapper.py.
    joined = " ".join(argv)
    assert "--secret" not in joined
    assert "gh-kanban-sync-webhook.secret" not in joined
    assert ("/" + "Users" + "/") not in joined


@pytest.mark.skipif(shutil.which("plutil") is None, reason="plutil not available")
def test_plutil_lint_passes():
    proc = subprocess.run(
        ["plutil", "-lint", str(PLIST)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_reconcile_script_clean_is_silent(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "clean")
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_reconcile_script_prints_each_error(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "errors")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert proc.returncode == 2
    assert lines == [
        "gh-sync reconcile error: example-org/x issue: RuntimeError: kaboom"
    ]


def test_reconcile_script_partial_pass_exits_zero_with_warning(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "partial")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "gh-sync reconcile error: repo-a pr: boom" in lines
    assert (
        "gh-sync reconcile warning: repo-a pr: 1 row(s) failed; first: boom"
        in lines
    )


def test_reconcile_script_all_failed_pass_exits_two(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "all_failed")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert proc.returncode == 2
    assert "gh-sync reconcile error: boom" in lines


def test_reconcile_script_cli_failure(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "fail")
    assert proc.returncode == 2
    assert proc.stdout.strip()
    assert "boom" in proc.stdout


def test_reconcile_script_forwarder_line(tmp_path):
    proc = _run_reconcile(tmp_path, _fake_bin(tmp_path), "forwarder")
    assert proc.returncode == 0
    assert proc.stdout.strip() == "gh-sync: stale forwarder"


@pytest.mark.parametrize(
    "target,expected",
    [
        ("12345", "discord:12345"),
        ("#dev", "discord:#dev"),
    ],
)
def test_reconcile_wrapper_preserves_configured_dev_target(
    tmp_path, target, expected
):
    shim = _fake_bin(tmp_path)
    bindir = tmp_path / "bin"
    log = tmp_path / "hermes-send.jsonl"
    _fake_hermes_send(bindir, log)
    notifications = [
        {
            "kind": "dev",
            "target": target,
            "text": "dev ping",
            "direct": False,
            "dry_run": False,
        }
    ]

    proc = _run_reconcile(
        tmp_path,
        shim,
        "notifications",
        {
            "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_HERMES_SEND_LOG": str(log),
            "FAKE_NOTIFICATIONS": json.dumps(notifications),
        },
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == ""
    records = [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["argv"] == ["send", "-t", expected, "-f", "-"]
    assert records[0]["stdin"] == "dev ping"


def test_reconcile_wrapper_rejects_empty_target(tmp_path):
    shim = _fake_bin(tmp_path)
    notifications = [
        {
            "kind": "dev",
            "target": "",
            "text": "dev ping",
            "direct": False,
            "dry_run": False,
        }
    ]
    proc = _run_reconcile(
        tmp_path,
        shim,
        "notifications",
        {"FAKE_NOTIFICATIONS": json.dumps(notifications)},
    )
    assert proc.returncode == 2
    assert "empty target" in proc.stdout
    assert proc.stdout.strip() != "dev ping"


def test_wrapper_resolves_package_and_is_quiet_on_stdout(
    tmp_path, repo_root, config_path
):
    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    env = dict(os.environ)
    env["GH_SYNC_REPO"] = str(repo_root)
    env["GH_SYNC_CONFIG"] = str(config_path)
    env["GH_SYNC_STATE_DIR"] = str(tmp_path / "state")
    env["HERMES_HOME"] = str(tmp_path / "home")
    env["HERMES_KANBAN_HOME"] = str(tmp_path / "home")  # isolation rule: pin Kanban too
    env["TMPDIR"] = str(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            str(WRAPPER),
            "--json",
            "--event",
            "issues",
            "--delivery",
            "d-wrapper",
            "--secret",
            "s3cr3t",
            "--signature",
            _sign("s3cr3t", raw.encode("utf-8")),
        ],
        input=raw,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    # After integration the C2 issues handler is registered, so a signed
    # issues delivery is handled (dry-run previews only, shipped config).
    assert payload["status"] == "handled"
    assert payload["delivery_id"] == "d-wrapper"


def test_wrapper_body_only_fails_closed(tmp_path, repo_root, config_path):
    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    env = dict(os.environ)
    env["GH_SYNC_REPO"] = str(repo_root)
    env["GH_SYNC_CONFIG"] = str(config_path)
    env["GH_SYNC_STATE_DIR"] = str(tmp_path / "state")
    env["HERMES_HOME"] = str(tmp_path / "home")
    env["HERMES_KANBAN_HOME"] = str(tmp_path / "home")  # isolation rule: pin Kanban too
    env["TMPDIR"] = str(tmp_path)

    proc = subprocess.run(
        [sys.executable, str(WRAPPER)],
        input=raw,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "no authenticated transport metadata" in proc.stderr
    assert "HERMES_WEBHOOK_EVENT_TYPE" in proc.stderr
    assert "HERMES_WEBHOOK_DELIVERY_ID" in proc.stderr
    assert "BLOCKED" not in proc.stderr


def test_wrapper_missing_package_exits_quietly(tmp_path):
    env = dict(os.environ)
    env["GH_SYNC_REPO"] = str(tmp_path / "does-not-exist")
    env["HOME"] = str(tmp_path / "empty-home")
    proc = subprocess.run(
        [sys.executable, str(WRAPPER)],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "not found" in proc.stderr


def _activation_section(section: str, end: str) -> str:
    text = (REPO_ROOT / "deploy" / "ACTIVATE.md").read_text(encoding="utf-8")
    start = text.index(section)
    return text[start:text.index(end)]


def _activation_install_script() -> str:
    """Literal non-live install commands from ACTIVATE.md step 3.

    Step 2 is `hermes plugins install`, which this suite must never run; the
    rehearsal stages the same files under a throwaway HOME instead.
    """
    lines = []
    for raw in _activation_section("## 3.", "## 4.").splitlines():
        line = raw.strip()
        if line.startswith(("mkdir ", "install ", "chmod ")):
            lines.append(line.replace("<repo>", str(REPO_ROOT)))
    assert lines, "ACTIVATE.md step 3 has no install commands"
    return "\n".join(lines)


def _install_assets(tmp_path):
    """Stage a documented plugin install plus ACTIVATE step 3 under fake HOME."""
    home = tmp_path / "home"
    home.mkdir()
    hermes_home = home / ".hermes"

    # Test scaffolding: mirror the directory plugin install without invoking
    # `hermes plugins install` (a real install is out of scope for this suite).
    plugin = hermes_home / "plugins" / "gh-kanban-sync"
    shutil.copytree(REPO_ROOT / "gh_kanban_sync", plugin / "gh_kanban_sync")
    (plugin / "bin").mkdir()
    shutil.copy2(REPO_ROOT / "bin" / "gh-sync", plugin / "bin" / "gh-sync")
    shutil.copy2(REPO_ROOT / "plugin.yaml", plugin / "plugin.yaml")
    shutil.copy2(REPO_ROOT / "__init__.py", plugin / "__init__.py")

    config = hermes_home / "gh-kanban-sync" / "config.yaml"
    config.parent.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "config.example.yaml", config)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("GH_SYNC_REPO", None)
    env.pop("GH_SYNC_CONFIG", None)
    env.pop("GH_SYNC_STATE_DIR", None)
    proc = subprocess.run(
        ["bash", "-c", _activation_install_script()],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    scripts = hermes_home / "scripts"
    assert (plugin / "gh_kanban_sync" / "__init__.py").is_file()
    assert (plugin / "bin" / "gh-sync").is_file()
    assert (scripts / "gh_kanban_sync_webhook.py").is_file()
    assert (scripts / "gh_kanban_sync_reconcile.sh").is_file()
    assert (scripts / "gh_kanban_sync_due.sh").is_file()
    assert (scripts / "gh_webhook_forward.sh").is_file()
    assert config.is_file()

    # Test scaffolding only: the documented command set does not create a venv
    # interpreter, so point the wrapper's preferred path at this test's Python.
    venv_dir = hermes_home / "hermes-agent" / "venv"
    venv_dir.parent.mkdir(parents=True)
    os.symlink(Path(sys.executable).resolve().parents[1], venv_dir)
    return home, hermes_home, plugin, scripts


def test_activation_documents_the_plugin_install_path():
    step_two = _activation_section("## 2.", "## 3.")
    # The documented command must be one that actually resolves: a bare path is
    # parsed as a GitHub owner/repo slug, so the file:// form is required.
    assert 'hermes plugins install "file://<repo>"' in step_two
    assert 'hermes plugins install "<repo>"' not in step_two
    assert "hermes plugins enable gh-kanban-sync" in step_two
    assert 'cp "<repo>/config.example.yaml" ~/.hermes/gh-kanban-sync/config.yaml' in step_two
    assert "hermes gh-sync status" in step_two
    # The hand-rsync install must be gone, and so must the deploy-script route
    # (plugin_deploy.sh has no gh-kanban-sync entry and exits 2).
    assert "rsync " not in step_two
    assert "plugin_deploy.sh" not in step_two
    assert 'bin/gh-sync' in step_two

    script = _activation_install_script()
    assert "mkdir -p ~/.hermes/scripts" in script
    assert "gh_kanban_sync_webhook.py" in script
    assert "gh_kanban_sync_reconcile.sh" in script
    assert "gh_webhook_forward.sh" in script
    assert "gh_kanban_sync_due.sh" in script
    assert script.count("install -m 755") == 4


def test_activation_subscribes_issue_comment_on_the_route():
    # Whitespace-normalise so a wrapped line in the doc cannot hide the event.
    step_four = " ".join(_activation_section("## 4.", "## 5.").split())
    assert (
        "--events issues,pull_request,issue_comment,repository,"
        "installation_repositories"
    ) in step_four
    assert "Command delivery path" in step_four
    assert "reconcile" in step_four

    # The verbatim subscribe block must carry the bare flag itself, not only
    # the prose above it (a copy-paste would otherwise drop it from the route).
    subscribe_at = step_four.index("hermes webhook subscribe gh-kanban-sync")
    subscribe_block = step_four[
        subscribe_at:step_four.index("--description", subscribe_at)
    ]
    assert "--require-delivery-metadata" in subscribe_block

    # The redeploy paragraph names all three mandatory steps in order.
    assert "install -m 755" in step_four
    assert "hermes webhook remove gh-kanban-sync" in step_four
    assert "Restart the forwarder" in step_four


def test_activation_forwarder_prose_names_issue_comment():
    step_five = " ".join(_activation_section("## 5.", "## 6.").split())
    assert "issues,pull_request,issue_comment,repository" in step_five
    # The App-level event stays out of the org webhook, and the doc says so.
    assert "installation_repositories" in step_five
    assert "HTTP 422" in step_five


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not available")
def test_installed_scripts_resolve_installed_package(tmp_path, repo_root):
    home, hermes_home, plugin, scripts = _install_assets(tmp_path)

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "HERMES_HOME": str(hermes_home),
            "HERMES_KANBAN_HOME": str(hermes_home),  # isolation rule
            "GH_SYNC_CONFIG": str(hermes_home / "gh-kanban-sync" / "config.yaml"),
            "GH_SYNC_STATE_DIR": str(tmp_path / "state"),
            "TMPDIR": str(tmp_path),
        }
    )
    env.pop("GH_SYNC_REPO", None)
    env.pop("GH_SYNC_PYTHON", None)

    webhook = subprocess.run(
        [
            sys.executable,
            str(scripts / "gh_kanban_sync_webhook.py"),
            "--json",
            "--event",
            "issues",
            "--delivery",
            "d-installed",
            "--secret",
            "s3cr3t",
            "--signature",
            _sign("s3cr3t", raw.encode("utf-8")),
        ],
        input=raw,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert webhook.returncode == 0, webhook.stderr
    # issues handler registered after integration (dry-run previews only)
    assert json.loads(webhook.stdout)["status"] == "handled"

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_hermes = fakebin / "hermes"
    fake_hermes.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "log = os.environ.get('FAKE_HERMES_LOG')\n"
        "if log:\n"
        "    with open(log, 'a', encoding='utf-8') as handle:\n"
        "        handle.write('called\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)
    env["PATH"] = str(fakebin) + os.pathsep + env.get("PATH", "")
    env["FAKE_HERMES_LOG"] = str(tmp_path / "hermes.log")

    reconcile = subprocess.run(
        ["bash", str(scripts / "gh_kanban_sync_reconcile.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    # No GitHub App is configured: the installed gh-sync resolves and reports
    # the real error, rather than failing to find a bin/package.
    assert reconcile.returncode == 2
    assert "gh-sync reconcile error: no GitHub client configured" in reconcile.stdout
    assert "No such file" not in (reconcile.stdout + reconcile.stderr)
    assert "can't open file" not in (reconcile.stdout + reconcile.stderr)


FAKE_NOTIFY_GH_SYNC = """#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.environ["GH_SYNC_REPO"])
import gh_kanban_sync.forwarder as forwarder
import gh_kanban_sync.reconcile as reconcile
from gh_kanban_sync import issues

forwarder.health = lambda ctx, **kwargs: {
    "alive": False,
    "pids": [],
    "last_event_at": None,
    "last_event_age_seconds": None,
    "stale": False,
    "line": None,
}


def fake_reconcile(ctx):
    issues._notify_new_issue(
        ctx,
        "sur9e",
        {"number": 7, "title": "E2E issue", "html_url": "https://example/7"},
    )
    return {"repos": 1, "kinds": {}, "errors": []}


reconcile.run_reconcile = fake_reconcile

from gh_kanban_sync import cli

sys.exit(cli.main(["--no-dry-run", "reconcile", "--json"]))
"""


def test_reconcile_wrapper_routes_real_c2_dev_notification(
    tmp_path, repo_root, config_path
):
    config_copy = tmp_path / "config.yaml"
    text = config_path.read_text(encoding="utf-8").replace(
        "app_id: null", "app_id: 1"
    )
    config_copy.write_text(text, encoding="utf-8")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh_sync = bindir / "gh-sync-notify"
    gh_sync.write_text(FAKE_NOTIFY_GH_SYNC, encoding="utf-8")
    gh_sync.chmod(0o755)

    hermes_log = tmp_path / "hermes-send.jsonl"
    fake_hermes = bindir / "hermes"
    fake_hermes.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "log = os.environ.get('FAKE_HERMES_SEND_LOG')\n"
        "if log:\n"
        "    with open(log, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)

    env = dict(os.environ)
    env.update(
        {
            "GH_SYNC_BIN": str(gh_sync),
            "GH_SYNC_PYTHON": sys.executable,
            "GH_SYNC_REPO": str(repo_root),
            "GH_SYNC_CONFIG": str(config_copy),
            "GH_SYNC_STATE_DIR": str(tmp_path / "state"),
            "HERMES_HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "PATH": str(bindir) + os.pathsep + env.get("PATH", ""),
            "FAKE_HERMES_SEND_LOG": str(hermes_log),
        }
    )

    proc = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    # The dev ping must not leak into cron stdout (the logs channel).
    assert proc.stdout == ""

    records = [
        json.loads(line)
        for line in hermes_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["argv"] == [
        "send",
        "-t",
        "discord:#dev",
        "-f",
        "-",
    ]
    assert records[0]["stdin"] == (
        "**example-org/sur9e#7** · E2E issue\n"
        "🆕 **New issue**\n"
        "<https://example/7>"
    )
