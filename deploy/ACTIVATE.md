# Activation — gh-kanban-sync transport (C5)

> **NOT RUN BY THE WORKER.** The worker that produced this card never executed
> any command in this file. It never touched `~/.hermes`, launchd, cron, the
> gateway, webhook routes or GitHub. Every command below is for the activation
> operator. Run them in order from a shell on the Mac mini; each step has its
> own rollback.
>
> **Transport contract (H1).** Hermes runs the route script with the payload
> JSON on stdin and exports `HERMES_WEBHOOK_EVENT_TYPE` and
> `HERMES_WEBHOOK_DELIVERY_ID` (plus `HERMES_WEBHOOK_DELIVERY_ID_SOURCE`). It
> verifies `X-Hub-Signature-256` before invoking the script, and a route's
> empty stdout / `[SILENT]` is a deliberate veto (the drop signal this route
> uses). The script dedupes with the literal delivery id. On an older Hermes
> without those env vars the script fails closed (rc 2, empty stdout); that is
> the pre-existing body-only refusal. Steps 4–6 below are the real activation
> steps; steps 1–3 are covered by the fixture rehearsal test.

`<repo>` below means this checkout. Use its physical path, not a symlink.
`<logs-channel-id>` is a numeric Discord channel id.

Supported interpreter: `~/.hermes/hermes-agent/venv/bin/python` (the installed
reconcile wrapper prefers `$HOME/.hermes/hermes-agent/venv/bin/python`
automatically; override with `GH_SYNC_PYTHON`).

## 1. Preflight

```bash
gh extension list
```

If `webhook` is missing or its binary is missing (the local install is known
broken), repair it:

```bash
gh extension install cli/gh-webhook
# or, if already installed:
gh extension upgrade webhook
```

```bash
gh auth status            # must show the admin:org_hook scope
~/.hermes/hermes-agent/venv/bin/python -V
~/.hermes/hermes-agent/venv/bin/python -c "import yaml, jwt, cryptography; print('deps ok')"
plutil -lint "<repo>/deploy/com.hermes.gh-webhook-forward.plist"
```

Rollback: none (read-only checks; undoing an extension repair is
`gh extension remove webhook`).

## 2. Install the plugin (package **and** config)

The repository root is the plugin directory (`__init__.py`, `plugin.yaml` and
`pyproject.toml` sit together), so install the checkout itself:

```bash
hermes plugins install "file://<repo>"      # absolute path; a bare path is read as owner/repo
hermes plugins enable gh-kanban-sync
```

`install` copies the checkout into `~/.hermes/plugins/gh-kanban-sync` and leaves
it disabled; `enable` flips it on. Use the `file://` form — a bare path is
parsed as a GitHub `owner/repo` slug (`_resolve_git_url('<repo>')` →
`https://github.com/<first-segment>.git`) and the install fails with
`Repository not found`.

Create the per-user config from the shipped template (the repo has no runnable
`config.yaml`), then edit it:

```bash
mkdir -p ~/.hermes/gh-kanban-sync
cp "<repo>/config.example.yaml" ~/.hermes/gh-kanban-sync/config.yaml
chmod 600 ~/.hermes/gh-kanban-sync/config.yaml
$EDITOR ~/.hermes/gh-kanban-sync/config.yaml
```

Config precedence is `--config PATH` > `GH_SYNC_CONFIG` >
`$HERMES_HOME/gh-kanban-sync/config.yaml`. State defaults to the same
directory. The plugin registers `hermes gh-sync`, so no `bin/` copy is required
for the normal path; `bin/gh-sync` stays available as the standalone/air-gapped
entry point:

```bash
~/.hermes/hermes-agent/venv/bin/python "<repo>/bin/gh-sync" --help
```

Health check:

```bash
hermes gh-sync status
```

**Enable check — do not skip it.** `hermes plugins enable` can succeed and still
leave the plugin inert: if the dependency resolver installs a version above a
declared ceiling in `pyproject.toml`, Hermes warns

```
The package `gh-kanban-sync` requires `cryptography>=41,<X`, but `<version>` is installed
⚠ Disabled plugin 'gh-kanban-sync' … its dependencies could not be prepared, twice
```

and `hermes gh-sync` then answers `'gh-sync' is not a hermes command`. Confirm the
state before going further:

```bash
hermes plugins list | grep gh-kanban-sync     # must read "enabled", not "disabled"
```

If it reads `disabled`, raise the offending ceiling in `pyproject.toml` (the
ceiling must sit above the version the resolver installs), reinstall, and
re-check. `hermes plugins validate` cannot catch this — it only checks the
PEP 508 syntax, not what the resolver actually installs. The plugin's own test
suite pins this: `tests/test_plugin_packaging.py::test_dependency_bounds_admit_the_running_versions`.

A disposable-home smoke proves the whole wiring without touching this box:

```bash
T="$(mktemp -d)"
HERMES_HOME="$T" hermes plugins install "file://<repo>"
HERMES_HOME="$T" hermes plugins enable gh-kanban-sync
HERMES_HOME="$T" hermes plugins list | grep gh-kanban-sync    # must read "enabled"
HERMES_HOME="$T" hermes gh-sync status --config "<repo>/config.example.yaml" --state-dir "$T/state"
rm -rf "$T"
```

Rollback:

```bash
hermes plugins disable gh-kanban-sync
# or move the installed copy aside:
# mv ~/.hermes/plugins/gh-kanban-sync ~/.hermes/plugins/gh-kanban-sync.disabled.$(date +%s)
```

Your `~/.hermes/gh-kanban-sync/config.yaml` is user data; it is not part of the
plugin directory and is left in place.

## 3. Install the route script, reconcile/due-review wrappers and forwarder wrapper

```bash
mkdir -p ~/.hermes/scripts
install -m 755 "<repo>/deploy/gh_kanban_sync_webhook.py" ~/.hermes/scripts/gh_kanban_sync_webhook.py
install -m 755 "<repo>/deploy/gh_kanban_sync_reconcile.sh" ~/.hermes/scripts/gh_kanban_sync_reconcile.sh
install -m 755 "<repo>/deploy/gh_kanban_sync_due.sh" ~/.hermes/scripts/gh_kanban_sync_due.sh
install -m 755 "<repo>/deploy/gh_webhook_forward.sh" ~/.hermes/scripts/gh_webhook_forward.sh
```

The webhook wrapper resolves the plugin package from `$GH_SYNC_REPO`,
`~/.hermes/plugins/gh-kanban-sync`, then `~/projects/gh-kanban-sync`.

Rollback:

```bash
rm -f ~/.hermes/scripts/gh_kanban_sync_webhook.py
rm -f ~/.hermes/scripts/gh_kanban_sync_reconcile.sh
rm -f ~/.hermes/scripts/gh_kanban_sync_due.sh
rm -f ~/.hermes/scripts/gh_webhook_forward.sh
```

## 4. Subscribe the Hermes webhook route

The route secret is generated once, stored in a `600` file, and used by both
sides (Hermes verifies with it, `gh webhook forward` signs with it). It never
goes into the repo or into a plist. `--require-delivery-metadata` (a bare flag,
it stores `true`; the route config key is `require_delivery_metadata: true`)
makes Hermes demand both `X-GitHub-Event` and `X-GitHub-Delivery`; the script then
reads the authenticated event and delivery id from the route env and dedupes
on the literal id.

```bash
mkdir -p ~/.hermes/secrets && chmod 700 ~/.hermes/secrets
( umask 077; SECRET="$(openssl rand -hex 32)"; \
  printf '%s' "$SECRET" > ~/.hermes/secrets/gh-kanban-sync-webhook.secret; \
  chmod 600 ~/.hermes/secrets/gh-kanban-sync-webhook.secret; \
  hermes webhook subscribe gh-kanban-sync \
    --deliver-only --deliver discord --deliver-chat-id "<logs-channel-id>" \
    --events issues,pull_request,issue_comment,repository,installation_repositories \
    --require-delivery-metadata \
    --script gh_kanban_sync_webhook.py \
    --secret "$SECRET" \
    --description "GitHub -> Kanban sync (script handles the event, no agent turn)" )
```

Route URL: `http://localhost:8644/webhooks/gh-kanban-sync`.

Add `--require-delivery-metadata` to the `subscribe` command — a bare flag, no
value (or set `require_delivery_metadata: true` in the route config) — so Hermes
rejects deliveries that lack
`X-GitHub-Event` or `X-GitHub-Delivery`. On a Hermes build that does not export
`HERMES_WEBHOOK_EVENT_TYPE` / `HERMES_WEBHOOK_DELIVERY_ID`, the script detects
the missing metadata and exits 2 with empty stdout (delivery released for
retry) instead of treating a body hash as an authoritative delivery identity.

Rollback (verified subcommands: `subscribe/add`, `list/ls`, `remove/rm`, `test`):

```bash
hermes webhook remove gh-kanban-sync
rm -f ~/.hermes/secrets/gh-kanban-sync-webhook.secret
```

### Command delivery path

A PR comment command is seen **only** through the webhook. BOTH the forwarder's
`--events` list (step 5) and this route's `events` list must include
`issue_comment`; Hermes rejects any event that is not listed on the route, so a
forwarded `issue_comment` delivery is dropped there when the route omits it.
The 15-minute reconcile pass never reads PR comments, so it cannot recover a
command the webhook did not deliver.

Changing the events of an already-installed route is a deploy step, and a code
change alone does not change the installed route or the running forwarder. On
an existing install, redeploy in this order:

1. Re-install the forwarder wrapper from step 3
   (`install -m 755 "<repo>/deploy/gh_webhook_forward.sh" ~/.hermes/scripts/gh_webhook_forward.sh`).
   launchd runs that installed copy, not the repo one, and the installed copy
   still forwards only `issues,pull_request,repository`.
2. Remove the old route: `hermes webhook remove gh-kanban-sync`.
3. Re-run the step-4 `subscribe` block above (it rotates the secret and now
   carries `--require-delivery-metadata`, with `issue_comment` in `--events`).
4. Restart the forwarder through the approval-gated launchd path (step 5) so
   it reads the new secret and the new `--events`.

Steps 2-3 rotate the secret, so step 4 is mandatory: until the forwarder
restarts, every delivery is signed with the old secret and fails signature
verification.

## 5. Load the launchd forwarder — **via a Hermes service approval card only**

The plist is a portable template. Replace `__ORG__` with the GitHub
organization and `__HOME__` with the absolute home directory before copying it
into `~/Library/LaunchAgents`; there is deliberately no hardcoded `HOME`
environment entry. ProgramArguments runs `/bin/bash` on the wrapper installed
in step 3 (`__HOME__/.hermes/scripts/gh_webhook_forward.sh --org=__ORG__`); the
plist no longer expands the secret. The wrapper reads
`$HOME/.hermes/secrets/gh-kanban-sync-webhook.secret` itself, so the secret
file must exist first (step 4).

Before exec'ing the forwarder, the wrapper deletes only stale leftover org
webhooks whose name is `cli` **and** whose `config.url` is
`https://webhook-forwarder.github.com/hook`. It never touches any other hook —
not another hook named `cli` with a different url, not a different name with
the forwarder url. A list/delete failure or an unreadable secret prints one
clear line to stderr, exits non-zero, and does not run the forwarder, so the
log shows the real problem instead of an HTTP 422 crash loop.

Create the service approval card through Hermes and let the card's approval run
these commands (do not bootstrap it by hand outside that flow):

```bash
mkdir -p ~/Library/LaunchAgents ~/.hermes/logs
sed -e "s|__ORG__|<org>|g" -e "s|__HOME__|$HOME|g" \
  "<repo>/deploy/com.hermes.gh-webhook-forward.plist" \
  > ~/Library/LaunchAgents/com.hermes.gh-webhook-forward.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hermes.gh-webhook-forward.plist
```

The forwarder asks GitHub for `issues,pull_request,issue_comment,repository`
only. An org webhook rejects `installation_repositories` with HTTP 422 (it is an
App-level event); new repos still surface through `repository` events and the
15-minute reconcile. `gh` must be on the plist PATH (`__HOME__/.local/bin` is
included).

The wrapper passes the secret as `--secret "<value>"` when it execs
`gh webhook forward`; the wrapper process is replaced, so `ps` still shows
exactly `gh webhook forward ...` and liveness keeps working. **Caveat:** the
secret is in that `gh` process's argv, so it is visible in its `ps` output.
Never dump or log the forwarded process command line; the health probe reports
only PIDs. Confirm the flag against `gh webhook forward --help` once the
extension is repaired.

Rollback:

```bash
launchctl bootout gui/$(id -u)/com.hermes.gh-webhook-forward
rm -f ~/Library/LaunchAgents/com.hermes.gh-webhook-forward.plist
```

## 6. Cron reconcile job

```bash
hermes cron create "*/15 * * * *" --name gh-kanban-sync-reconcile --no-agent \
  --script gh_kanban_sync_reconcile.sh \
  --deliver discord:<logs-channel-id> --failure-deliver discord:<logs-channel-id>
```

Cron's delivery grammar is `platform:chat_id`, so `<logs-channel-id>` is the
numeric Discord channel id, not `#logs`. The wrapper prints only actionable
lines, so a clean run delivers nothing at all.

Each reconcile pass also backfills reviewer cards for already-open PRs that
gh-sync has no state for yet. It lists the open PRs in every mapped repo and
creates a review card for each non-bot, non-draft PR it has not seen before;
PRs already tracked (including ones waiting on a debounce) are left untouched,
so repeat passes are idempotent. In dry-run the create is recorded in
`dry-run.jsonl` and no `kanban` subprocess runs.

The wrapper resolves the installed plugin bin (`~/.hermes/plugins/gh-kanban-sync/bin/gh-sync`)
and prefers `$HOME/.hermes/hermes-agent/venv/bin/python`; it does not depend on
an operator-exported `GH_SYNC_PYTHON` or `GH_SYNC_BIN`. It routes
`notifications[]` by kind: `dev` pings are sent explicitly to Discord `#dev`,
logs/other entries print to cron stdout (the logs channel), and dry-run
notifications are silent.

Rollback:

```bash
hermes cron list                 # find the job id/name
hermes cron delete gh-kanban-sync-reconcile
```

### Every-minute due-review job (starts a pushed PR's review within ~2 minutes)

A `pull_request` `synchronize` only *arms* a review round: it publishes the
queued `Hermes review` check and the standby comment at once, then waits
`reviews.coalesce_seconds` (60 s) so a burst of pushes collapses to one round.
Nothing fires the round when that window ends except the next webhook event or
the 15-minute reconcile above. This job closes that gap: it runs ONLY the due
pass (`gh-sync due-reviews`), so a pushed head's round starts within the
coalesce window plus at most one cron tick (about 2 minutes worst case).

It is a no-agent job and costs one local SQLite query per minute when nothing
is due (no GitHub token, no kanban call, no network). A clean or nothing-due
run prints nothing, and a pass that finds another due pass already running
exits 0 quietly (a non-blocking `due-reviews.lock` in the state dir keeps the
minutely cron, the webhook tail and the reconcile from dispatching one round
twice).

The wrapper must be installed first (step 3 copies it). The owner creates the
job with the same delivery targets as the reconcile job (`hermes cron list`
shows them):

```bash
hermes cron create "* * * * *" --name gh-kanban-sync-due-reviews --no-agent \
  --script gh_kanban_sync_due.sh \
  --deliver discord:<logs-channel-id> --failure-deliver discord:<logs-channel-id>
```

The resulting job definition, field for field:

```json
{
  "name": "gh-kanban-sync-due-reviews",
  "script": "gh_kanban_sync_due.sh",
  "no_agent": true,
  "schedule": {"kind": "cron", "expr": "* * * * *"},
  "deliver": "discord:<logs-channel-id>",
  "failure_deliver": "discord:<logs-channel-id>"
}
```

A due row that keeps failing is retried every minute, but its error line is
delivered at most once an hour. Rollback:

```bash
hermes cron delete gh-kanban-sync-due-reviews
```

Without this job nothing breaks: due rounds still fire on the next webhook
event or reconcile, exactly as before.

## 7. Dry-run → live

The same three switches, highest precedence first:

1. `gh-sync --dry-run` / `--no-dry-run` (CLI flag, per invocation)
2. `GH_SYNC_DRY_RUN` env (`0`/`false`/`no`/`off` mean live; anything else dry)
3. `dry_run: true` in `~/.hermes/gh-kanban-sync/config.yaml` (default is `true`)

Start with `dry_run: true` in `~/.hermes/gh-kanban-sync/config.yaml` and inspect
the audit trail for 24 hours:

```bash
hermes gh-sync dry-run-summary
```

After 24 clean hours, flip live by editing the config:

```yaml
dry_run: false
```

Rollback: set `dry_run: true` again (or run with `--dry-run`, or export
`GH_SYNC_DRY_RUN=1`). A dry-run discovery ask records intent but never reserves
a pending approval, so it cannot suppress the later live ask.

## 8. Health checks

```bash
hermes gh-sync status
tail -n 50 ~/.hermes/logs/gh-webhook-forward.log
```

`gh-sync status` prints `forwarder: alive (pid …)`/`forwarder: dead` and the
last event age. Event age is informational: a quiet stream with a running
forwarder is normal. The 15-minute reconcile is the only thing that alerts, and
it does so on liveness edges only — one line when the forwarder is down, one
when it comes back. Liveness requires a real `gh webhook forward` for the
configured org and the local route URL; an old entity row and repository
`pushed_at`/`updated_at` stamps are not treated as activity. Rollback: none
(read-only).

## 9. Troubleshooting

**`[webhook] script ignored event=...` in the gateway log is benign.** The
gateway treats empty stdout from a route script as a deliberate veto and logs
that line (`gateway/platforms/webhook.py`, `webhook_filters.py`). The route
script `gh_kanban_sync_webhook.py` stays silent on success on purpose, so the
gateway does not spawn an agent turn for an event gh-sync already handled. The
line therefore means "handled, no agent needed". A real failure is logged as
`script execution failed path=... code=2` instead; that is the one to chase.

## Optional Hermes primitives

The engine works on a stock Hermes and degrades per missing primitive; nothing
below is required to start. Detection is lazy (one memoised
`hermes kanban --help` probe on first use), and `GH_SYNC_CAPABILITIES` overrides
it (`reopen,link-ref` to force them on, `none` to force them off).

- `hermes kanban` reopen (`done` → `ready`): without it a done review card gets
  a comment-only "operator must reopen" breadcrumb.
- Cross-board `link-ref`: without it the review card is named in a plain
  comment instead of a real cross-board reference.

Webhook script metadata (`HERMES_WEBHOOK_EVENT_TYPE` /
`HERMES_WEBHOOK_DELIVERY_ID`) is not optional when the route is active: without
it the route script fails closed (rc 2, empty stdout, delivery released for
retry). The `gh webhook forward` extension plus `admin:org_hook` is transport,
not a Hermes primitive.

## Appendix — webhook transport contract (H1)

The route consumes the verified-provenance envelope Hermes now supplies:

* `HERMES_WEBHOOK_EVENT_TYPE` — authenticated event name;
* `HERMES_WEBHOOK_DELIVERY_ID` — the literal delivery identity used for dedupe;
* `HERMES_WEBHOOK_DELIVERY_ID_SOURCE` — `header` or `generated`.

Hermes verifies `X-Hub-Signature-256` before the script, so the env metadata is
authoritative. Empty stdout / `[SILENT]` is the deliberate veto (drop) signal;
a JSON object would replace the payload (this route never prints one unless
invoked with `--json` for manual/debug use); a non-zero exit on a strict route
answers HTTP 500 and releases the delivery for retry.
