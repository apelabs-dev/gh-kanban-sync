#!/bin/bash
# gh-kanban-sync reconcile wrapper for the Hermes cron job.
#
# Runs `gh-sync reconcile --json`, then prints ONLY actionable lines:
#   * one line per errors[] entry (logs channel)
#   * the forwarder notice when forwarder.line is present. It is edge-triggered
#     (down transition or recovery) and is not an error: a run whose only
#     output is that notice still exits 0.
#   * notifications[] routed by kind: dev pings go to Discord dev explicitly,
#     logs/other notifications print to cron stdout (the logs channel).
# A clean run prints nothing at all. Dry-run notifications are silent.
#
# The installed copy lives in ~/.hermes/scripts and resolves the installed
# plugin at ~/.hermes/plugins/gh-kanban-sync (bindir and package), falling back
# to this checkout when run from the repo. It prefers the Hermes venv
# interpreter; set GH_SYNC_PYTHON/GH_SYNC_BIN to override.
#
# Exit codes: 0 clean (or only a forwarder notice / partial-failure warnings),
# 2 CLI failure / failed dev notification / errors with no processed calls.
# A pass that processed some reconcilers but logged row failures is a warning,
# not a failed run. Safe for cron stdout delivery: no JSON dumps, no stack
# traces.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${0}")" && pwd)"

if [ -z "${GH_SYNC_BIN:-}" ]; then
    INSTALLED_BIN="${SCRIPT_DIR}/../plugins/gh-kanban-sync/bin/gh-sync"
    if [ -x "${INSTALLED_BIN}" ]; then
        GH_SYNC_BIN="${INSTALLED_BIN}"
    else
        GH_SYNC_BIN="$(dirname "${SCRIPT_DIR}")/bin/gh-sync"
    fi
fi

if [ -n "${GH_SYNC_PYTHON:-}" ]; then
    PYTHON="${GH_SYNC_PYTHON}"
elif [ -x "${HOME}/.hermes/hermes-agent/venv/bin/python" ]; then
    PYTHON="${HOME}/.hermes/hermes-agent/venv/bin/python"
else
    PYTHON="python3"
fi

TMP_ROOT="${TMPDIR:-/tmp}"
WORK_DIR="$(mktemp -d "${TMP_ROOT%/}/gh-kanban-sync-reconcile.XXXXXX")" || exit 2
cleanup() {
    rm -rf "${WORK_DIR}"
}
trap cleanup EXIT INT TERM

OUT_FILE="${WORK_DIR}/out.json"
ERR_FILE="${WORK_DIR}/err.txt"

"${PYTHON}" "${GH_SYNC_BIN}" reconcile --json >"${OUT_FILE}" 2>"${ERR_FILE}"
RC=$?

if [ "${RC}" -ne 0 ] && [ ! -s "${OUT_FILE}" ]; then
    FIRST_ERR=""
    if [ -s "${ERR_FILE}" ]; then
        FIRST_ERR="$(head -n 1 "${ERR_FILE}")"
    fi
    case "${FIRST_ERR}" in
        gh-sync:*) echo "${FIRST_ERR}" ;;
        *) echo "gh-sync reconcile error: command failed (rc=${RC})" ;;
    esac
    exit 2
fi

"${PYTHON}" - "${OUT_FILE}" "${RC}" <<'PY'
import json
import subprocess
import sys

path = sys.argv[1]
try:
    cli_rc = int(sys.argv[2]) if len(sys.argv) > 2 else 0
except ValueError:
    cli_rc = 0
try:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
except Exception:
    print("gh-sync reconcile error: invalid JSON output")
    sys.exit(2)

if not isinstance(data, dict):
    print("gh-sync reconcile error: invalid JSON output")
    sys.exit(2)

had_error = False
for item in data.get("errors") or []:
    text = str(item).strip()
    if not text:
        continue
    if text.startswith("gh-sync reconcile error:"):
        print(text)
    else:
        print("gh-sync reconcile error: %s" % text)
    had_error = True

for item in data.get("warnings") or []:
    text = str(item).strip()
    if not text:
        continue
    if text.startswith("gh-sync reconcile warning:"):
        print(text)
    else:
        print("gh-sync reconcile warning: %s" % text)

try:
    processed = int(data.get("processed") or 0)
except (TypeError, ValueError):
    processed = 0

dev_failed = False


def send_dev(target, text):
    # Preserve the configured target exactly (same contract as
    # notify._send_direct); never prepend '#', so discord:12345 and #dev both
    # stay as configured.
    channel = str(target) if target is not None else ""
    if not channel.strip():
        print("gh-sync reconcile notification error: dev delivery failed: empty target")
        return False
    argv = ["hermes", "send", "-t", "discord:%s" % channel, "-f", "-"]
    try:
        proc = subprocess.run(
            argv,
            input=text,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        print("gh-sync reconcile notification error: dev delivery failed: %s" % exc)
        return False
    if proc.returncode != 0:
        print(
            "gh-sync reconcile notification error: dev delivery failed (rc=%s)"
            % proc.returncode
        )
        return False
    return True


notifications = data.get("notifications") or []
if isinstance(notifications, list):
    for notification in notifications:
        if not isinstance(notification, dict):
            continue
        text = str(notification.get("text") or "")
        if not text:
            continue
        if notification.get("dry_run") or notification.get("direct"):
            continue
        kind = str(notification.get("kind") or "").strip().lower()
        target = notification.get("target")
        target_name = str(target or "").strip().lstrip("#").lower()
        is_dev = kind == "dev" or (not kind and target_name == "dev")
        if is_dev:
            # Never fall through to stdout: that would route #dev to #logs.
            if not send_dev(target, text):
                dev_failed = True
        else:
            print(text)

forwarder = data.get("forwarder")
if isinstance(forwarder, dict):
    line = forwarder.get("line")
    if line:
        print(str(line).strip())

if cli_rc != 0 and not had_error:
    print("gh-sync reconcile error: command failed (rc=%s)" % cli_rc)
    had_error = True

failed = cli_rc != 0 or dev_failed or (had_error and processed <= 0)
sys.exit(2 if failed else 0)
PY
exit $?
