#!/bin/bash
# gh-kanban-sync webhook forwarder launcher.
#
# A forwarder process that dies uncleanly leaves its org webhook behind
# (name "cli", url https://webhook-forwarder.github.com/hook). The next launch
# then fails with HTTP 422 "Hook already exists on this organization" and
# crash-loops. This wrapper removes only that stale hook before exec'ing the
# replacement forwarder, so the next launchd respawn self-heals.
#
# Why a plain bash script and not a `hermes gh-sync forward` subcommand: the
# plist already runs /bin/bash, this repo already ships a bash deploy wrapper
# with the same python-resolution pattern, and a plugin subcommand would force
# the plist to hardcode a plugin/interpreter path. Keep this dependency-free.
#
# launchd runs a single instance of this job (KeepAlive + ThrottleInterval), so
# two concurrent forwarders deleting each other's hook is out of scope. There
# is deliberately no locking here.
#
# Exit: 2 for a bad invocation / unreadable secret, 1 for a failed list or
# delete. On any failure the forwarder is never exec'd, so launchd retries on
# ThrottleInterval and the failure is visible in the log instead of a silent
# 422 loop.
#
# The secret is read into a shell variable and passed only as the --secret
# argument of the forwarder. It is never echoed, logged, or traced.
set -uo pipefail

PROG="gh-webhook-forward"
TARGET_URL="http://localhost:8644/webhooks/gh-kanban-sync"
FORWARDER_URL="https://webhook-forwarder.github.com/hook"
SECRET_FILE="${HOME}/.hermes/secrets/gh-kanban-sync-webhook.secret"

org=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --org=*)
            org="${1#--org=}"
            shift
            ;;
        --org)
            if [ "$#" -ge 2 ]; then
                org="$2"
                shift 2
            else
                shift
            fi
            ;;
        *)
            shift
            ;;
    esac
done

if [ -z "${org}" ]; then
    echo "${PROG}: --org=<org> is required" >&2
    exit 2
fi

# Resolve python the same way deploy/gh_kanban_sync_reconcile.sh does:
# GH_WEBHOOK_PYTHON override, then the Hermes venv, then python3 on PATH.
if [ -n "${GH_WEBHOOK_PYTHON:-}" ]; then
    PYTHON="${GH_WEBHOOK_PYTHON}"
elif [ -x "${HOME}/.hermes/hermes-agent/venv/bin/python" ]; then
    PYTHON="${HOME}/.hermes/hermes-agent/venv/bin/python"
else
    PYTHON="python3"
fi

# Read the secret before deleting anything: a missing secret is not a reason
# to touch org hooks. Never print the value.
if [ ! -r "${SECRET_FILE}" ]; then
    echo "${PROG}: cannot read webhook secret ${SECRET_FILE}" >&2
    exit 2
fi
if ! secret="$(cat "${SECRET_FILE}" 2>/dev/null)"; then
    echo "${PROG}: cannot read webhook secret ${SECRET_FILE}" >&2
    exit 2
fi

# --paginate --slurp keeps every page of /orgs/<org>/hooks; without it a stale
# hook beyond the first 30 entries would be invisible. --slurp yields an array
# of page arrays, which the selector below flattens.
if ! hooks_json="$(gh api --paginate --slurp "/orgs/${org}/hooks" 2>/dev/null)"; then
    echo "${PROG}: failed to list hooks for org ${org}" >&2
    exit 1
fi

# Selection lives here, not in `gh`: match BOTH fields so another hook named
# "cli" with a different url, or the forwarder url under another name, is left
# alone. Accept both a flat array and the --slurp page array.
if ! hook_ids="$(printf '%s' "${hooks_json}" | "${PYTHON}" -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(2)

if not isinstance(data, list):
    sys.exit(2)

forwarder_url = sys.argv[1]
hooks = []
for page in data:
    if isinstance(page, list):
        hooks.extend(page)
    else:
        hooks.append(page)

for hook in hooks:
    if not isinstance(hook, dict):
        continue
    if hook.get("name") != "cli":
        continue
    config = hook.get("config")
    if not isinstance(config, dict):
        continue
    if config.get("url") != forwarder_url:
        continue
    hook_id = hook.get("id")
    if hook_id is None:
        continue
    print(hook_id)
' "${FORWARDER_URL}")"; then
    echo "${PROG}: failed to parse hooks for org ${org}" >&2
    exit 1
fi

if [ -n "${hook_ids}" ]; then
    while IFS= read -r hook_id; do
        [ -z "${hook_id}" ] && continue
        if ! gh api -X DELETE "/orgs/${org}/hooks/${hook_id}" >/dev/null 2>&1; then
            echo "${PROG}: failed to delete stale forwarder hook ${hook_id} (org ${org})" >&2
            exit 1
        fi
        echo "${PROG}: deleted stale forwarder hook ${hook_id}"
    done <<< "${hook_ids}"
fi

# The secret is passed as --secret because the `gh webhook forward` extension
# (v0.2.0) has no environment-variable, file or stdin input for it. This makes
# the value visible in the process table (argv) to any local process that can
# read it. Do not patch the extension to "fix" this; revisit if upstream adds
# an env/file input.
#
# Real exec: the wrapper process is replaced, so ps keeps showing exactly
# `gh webhook forward ...` and the liveness matcher needs no change.
exec gh webhook forward \
    --org="${org}" \
    --events=issues,pull_request,issue_comment,repository \
    --url="${TARGET_URL}" \
    --secret "${secret}"
