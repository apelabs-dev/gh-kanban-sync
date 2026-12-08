#!/bin/bash
# gh-kanban-sync due-reviews wrapper for the every-minute Hermes cron job.
#
# Runs `gh-sync due-reviews --json`, which dispatches only the review rounds
# whose coalesce window has ended (one local SQLite query when nothing is due;
# no GitHub token, no kanban call, no network), then prints ONLY actionable
# lines:
#   * one line per errors[] entry (a due row that failed; the CLI repeats the
#     same error at most once an hour, so a stuck row does not flood the
#     failure channel every minute)
#   * notifications[] routed like the reconcile wrapper: dev pings go to
#     Discord dev explicitly, other notifications print to cron stdout.
# A clean or nothing-due run prints nothing at all, and so does a run that
# found another due pass already running (the CLI exits 0 quietly).
#
# The installed copy lives in ~/.hermes/scripts and resolves the installed
# plugin at ~/.hermes/plugins/gh-kanban-sync (bindir and package), falling back
# to this checkout when run from the repo. It prefers the Hermes venv
# interpreter; set GH_SYNC_PYTHON/GH_SYNC_BIN to override (same resolution as
# gh_kanban_sync_reconcile.sh).
#
# Exit codes: 0 clean (including row errors, which are printed as lines),
# 2 CLI failure / invalid output / failed dev notification.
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
WORK_DIR="$(mktemp -d "${TMP_ROOT%/}/gh-kanban-sync-due.XXXXXX")" || exit 2
cleanup() {
    rm -rf "${WORK_DIR}"
}
trap cleanup EXIT INT TERM

OUT_FILE="${WORK_DIR}/out.json"
ERR_FILE="${WORK_DIR}/err.txt"

"${PYTHON}" "${GH_SYNC_BIN}" due-reviews --json >"${OUT_FILE}" 2>"${ERR_FILE}"
RC=$?

if [ "${RC}" -ne 0 ] && [ ! -s "${OUT_FILE}" ]; then
    FIRST_ERR=""
    if [ -s "${ERR_FILE}" ]; then
        FIRST_ERR="$(head -n 1 "${ERR_FILE}")"
    fi
    case "${FIRST_ERR}" in
        gh-sync:*) echo "${FIRST_ERR}" ;;
        *) echo "gh-sync due-reviews error: command failed (rc=${RC})" ;;
    esac
    exit 2
fi

# Fast path for the common minute: the CLI prints sorted-key JSON, so a pass
# with no reportable error and no notification contains exactly these two
# fragments. Anything else (or any mismatch) goes through the full parser.
if [ "${RC}" -eq 0 ] \
    && grep -q '"errors": \[\]' "${OUT_FILE}" \
    && grep -q '"notifications": \[\]' "${OUT_FILE}"; then
    exit 0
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
    print("gh-sync due-reviews error: invalid JSON output")
    sys.exit(2)

if not isinstance(data, dict):
    print("gh-sync due-reviews error: invalid JSON output")
    sys.exit(2)

for item in data.get("errors") or []:
    text = str(item).strip()
    if not text:
        continue
    if text.startswith("gh-sync due-reviews error:"):
        print(text)
    else:
        print("gh-sync due-reviews error: %s" % text)


def send_dev(target, text):
    # Same contract as the reconcile wrapper: keep the configured target
    # exactly; never fall through to stdout (that would route #dev to #logs).
    channel = str(target) if target is not None else ""
    if not channel.strip():
        print("gh-sync due-reviews notification error: dev delivery failed: empty target")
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
        print("gh-sync due-reviews notification error: dev delivery failed: %s" % exc)
        return False
    if proc.returncode != 0:
        print(
            "gh-sync due-reviews notification error: dev delivery failed (rc=%s)"
            % proc.returncode
        )
        return False
    return True


dev_failed = False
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
            if not send_dev(target, text):
                dev_failed = True
        else:
            print(text)

if cli_rc != 0:
    print("gh-sync due-reviews error: command failed (rc=%s)" % cli_rc)

sys.exit(2 if (cli_rc != 0 or dev_failed) else 0)
PY
exit $?
