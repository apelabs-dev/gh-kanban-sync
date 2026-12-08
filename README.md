# gh-kanban-sync

A Hermes plugin that mirrors GitHub issues and pull requests into Hermes Kanban
boards. It reacts to webhook deliveries and runs a periodic reconcile pass, so
the GitHub tracker and the Kanban board converge without anyone copying cards
by hand. Dry-run is the default: it records intended actions until you opt in.

## Install

The repository root *is* the plugin directory (`__init__.py` and `plugin.yaml`
sit side by side), so install the checkout itself:

```bash
hermes plugins install "file:///path/to/gh-kanban-sync"   # absolute path: file:// + /
hermes plugins enable gh-kanban-sync
hermes gh-sync status
```

The `file://` scheme matters: a bare path is parsed as a GitHub `owner/repo`
slug (`_resolve_git_url('/Volumes/x/gh-kanban-sync')` becomes
`https://github.com/Volumes/x.git`) and the install fails with
`Repository not found`. The absolute path after `file://` is used as-is.
`install` leaves the plugin disabled, so the `enable` step is required.

The plugin registers exactly one CLI command (`hermes gh-sync`), no model
tools, hooks or slash commands. `register()` and import are dependency-free, so
the gateway loads it without importing PyYAML or PyJWT. There is intentionally
no `[project.entry-points]` group: the directory plugin is loaded by path, and
a pip entry point would register it a second time.

## Configure

Copy the template into your Hermes home and edit it:

```bash
mkdir -p ~/.hermes/gh-kanban-sync
cp config.example.yaml ~/.hermes/gh-kanban-sync/config.yaml
$EDITOR ~/.hermes/gh-kanban-sync/config.yaml
```

Resolution order, highest precedence first:

1. `--config PATH`
2. `GH_SYNC_CONFIG`
3. `$HERMES_HOME/gh-kanban-sync/config.yaml` (`~/.hermes/...` when
   `HERMES_HOME` is unset)

The repo ships only `config.example.yaml`, with placeholder values, so no
organization, repository or credential path is baked into an install. State
(`state.db`, `dry-run.jsonl`, `sync.log`) defaults to
`$HERMES_HOME/gh-kanban-sync`, except that a worker profile
(`$HERMES_HOME=~/.hermes/profiles/<name>`) with no config of its own stores
state beside the root config it loaded (`~/.hermes/gh-kanban-sync`), so one
invocation never splits config and state. `kanban.shared_home` moves state to
`<shared_home>/gh-kanban-sync`. Override with `state.dir`, `--state-dir` or
`GH_SYNC_STATE_DIR`.

`dry_run: true` is the default. Flip it with `dry_run: false`,
`GH_SYNC_DRY_RUN=false` or `--no-dry-run` once the audit trail looks right.

`prwatch.author` sets the GitHub login whose outside-org PRs are watched.
`null` (or omitting the key) disables the outside-repo PR watch on this machine;
set a login there to enable it.

`repos.<name>.areas` lists the `area:` label values allowed for that repo. The
triager's label helper creates a missing `area:<value>` label only when the
value is in this list; `type:` and `priority:` labels use one fixed universal
set (`type:bug`, `type:feature`, `type:question`, `type:task`, `priority:p0`
through `priority:p3`) for every repo and are created on demand too. Omit
`areas` (or leave it empty) to create no new `area:` labels: an existing
`area:` label is still applied.

`label_helper_python` picks the interpreter for the triager's label helper.
The default (`""`) probes: the running interpreter is used when it imports
PyYAML, PyJWT and cryptography without `PYTHONPATH`; otherwise the Hermes agent
venv (`$HERMES_HOME/hermes-agent/venv/bin/python`); otherwise the running
interpreter, in which case `bin/gh-sync` exits with a one-line error naming the
missing module. Set it to an absolute interpreter path (a leading `~` is
expanded) when the helper must run on a specific Python.

`prs.skip_head_prefixes` (default `["release-please--"]`) and
`prs.skip_title_prefixes` (default `["chore(main): release", "chore: release"]`)
suppress review cards for release PRs, including ones authored by a User rather
than a bot. The head-branch prefix is the primary rule; title prefixes are a
fallback for release-please variants that use an ordinary branch name, and a
title prefix only counts when it is followed by a version number. Set either
key to an explicit empty list to skip nothing by that rule.

`kanban.shared_home` decides which Kanban root every Kanban subprocess sees.
Unset (`""`), the subprocess is pinned to the invoking `$HERMES_HOME`, so a
worker profile stays isolated from the live boards. Set it (for example
`~/.hermes`) when profiles must share one board root: it takes precedence over
the invoking home for board reads, the `--source-card` verdict comment and
channel-name resolution. The two silent failures it fixes are a missing verdict
comment on the source card and `hermes send` failing with `Could not resolve`.
Nothing else is relaxed: a stale `HERMES_KANBAN_DB` from outside the shared
root is still scrubbed.

## Review surface

Every review round publishes the `Hermes review` check run on the PR head
commit. The run is created `in_progress` when the round is dispatched and
completed with the round's verdict: `ship` and `ship with nits` -> `success`;
`changes requested`, `changes needed` and `blocked` -> `neutral`. The round also
keeps exactly one standby comment on the PR, carrying the hidden marker
`<!-- hermes-review:standby -->`: it is created on the first round and edited in
place afterwards, so the line reads queued -> `finished in Ns · <verdict> ·
<review url>` (or `failed`). Publishing is fail-open: an API or transport error
is logged as a warning, an existing run is concluded `neutral`, and the
delivery itself never fails.

Every review round also labels the PR itself through the same fenced helper the
triager uses (`hermes gh-sync label <repo> <number> <label>...`). The brief asks
for exactly one `type:` label, one `priority:` label and up to two `area:`
labels; `type:` and `priority:` values come from the universal set and `area:`
values from `repos.<name>.areas`. The helper creates a missing label only under
the same fence as triage, so a repo with no configured areas only gets existing
`area:` labels. Labels are additive — a round never removes, renames or edits
one and never writes `status:*` — and re-applying a label already on the PR is
a no-op. Merged and closed PRs are not labelled.

A push to the head starts a round. A burst of pushes collapses into one round
after `reviews.coalesce_seconds`. A push during a running round supersedes it:
the in-flight check is concluded `cancelled` ("Review cancelled") and exactly
one follow-up round is armed. The round number printed on the card, in the check
summary and in the standby comment is the same number.

Commands are whole-comment verbs on a PR comment, addressed to this install's
bot handle: the GitHub App's own bot login, listed in
`reviews.commands_mentions` (an install whose App is `acme-hermes` lists
`@acme-hermes`). Address commands to that handle. The built-in `@hermes-review`
is only a fallback for an install with no handle configured: it is still
accepted, but it is a real, unrelated GitHub user account, so mentioning it
pings a stranger. Hint replies name only the configured handles. The verbs,
shown for an App bot `@acme-hermes`, are:

- `@acme-hermes review` — dispatch a round now if this head is not queued or
  reviewed yet; otherwise answer that it is already queued or already reviewed.
- `@acme-hermes full review` — dispatch a round even when this head was
  already reviewed.
- `@acme-hermes pause` — suppress automatic rounds and hold the check
  `neutral`.
- `@acme-hermes resume` — clear the pause and arm one round.
- `@acme-hermes status` — edit the standby comment in place with the current
  check and verdict; it never dispatches a round.

The verb must be the whole comment; surrounding prose or a code fence means the
comment is not a command. When a trusted operator clearly attempts a command
that does not parse — a known handle followed by something that is not a verb,
or an unknown `@handle` that closely resembles one of this install's handles
(a typo or the same family) followed by exactly one known verb — gh-sync
replies once with a short hint naming the accepted handles and verbs. Handles
addressed to other bots or people are ignored. A hint is acknowledgement only:
it never reacts, never dispatches a round and never touches the standby
comment. Every other comment produces no write at all.

Command delivery is webhook-only. The forwarder's `--events` list **and** the
Hermes webhook route's `events` list must both include `issue_comment` (Hermes
rejects any event not listed on the route). The 15-minute reconcile pass never
reads PR comments, so it cannot recover a command the webhook did not deliver.

### Skipping review on a small PR

A trusted author can opt a small PR out of the automatic review by putting the
marker `[skip hermes-review]` anywhere in the PR **body** (case-insensitive).
The opt-out is honoured only when all of these hold:

- `reviews.skip.enabled` is `true` (the default);
- the PR author's association is `OWNER`, `MEMBER` or `COLLABORATOR`;
- the diff is within both caps: `additions + deletions <=
  reviews.skip.max_changed_lines` (default `100`) and `changed_files <=
  reviews.skip.max_changed_files` (default `10`). When the payload has no size
  (the open-PR listing omits it), the PR is read once; an unreadable size means
  the PR is reviewed.

An honoured opt-out creates no review card and arms no round for that head.
Instead it publishes one completed `Hermes review` run concluded `neutral`
("Review skipped — small PR, author opted out"), so a repo that requires the
check can still merge. The run is deduped per head. A refused opt-out (over a
cap, untrusted author, unknown size) is logged as `prs.skip_refused` and the PR
is reviewed as usual.

The marker is re-read on every push: a push whose body still carries it (and
still fits the caps) is skipped again, and a push after the marker is removed
is reviewed. A push that is skipped never cancels a round already running for
an older head; that round finishes and concludes its own head's check. Editing
the body alone does nothing until the next push. `@<your-bot> review` or
`full review` always dispatches a round, marker or not.

Turning pieces off:

- `reviews.standby_comment: false` — no PR comment is posted or edited.
- `reviews.commands: false` — issue-comment commands are ignored.
- `reviews.coalesce_seconds` — set the push-coalescing window (default `60`).
- `reviews.skip.enabled: false` — ignore the small-PR opt-out marker;
  `reviews.skip.marker`, `max_changed_lines` and `max_changed_files` tune it.
- `reviews.verdict_map` — override the verdict -> conclusion mapping.

### Fork PRs whose CI awaits approval

GitHub holds a fork PR's workflow runs at `action_required` until a maintainer
clicks "Approve and run workflows". With `prs.ci_hold.enabled: true`, such a head
gets **no** review until its CI is approved: no card, no round and no
`Hermes review` check run at all. Because `Hermes review` is a required check,
the missing check is what blocks the merge, so there is nothing to finish
afterwards.

A head is held only when all of these hold:

- the PR comes from a fork (head repo differs from base repo);
- its head commit has at least one Actions run;
- every run on it is `action_required`.

Same-repo PRs, release and bot PRs, repos without workflows and heads whose runs
have started are never held.

For a fork PR eligible for automatic review, the push and open webhooks leave
the decision to the per-minute due pass, which re-reads the live PR after
`reviews.coalesce_seconds` and classifies CI for that exact head. A push while
review is explicitly paused still posts a neutral `Review paused` check, as on
any PR, even when the new head's CI is held.

- **Held:** the row is marked `ci_held` and re-checked every
  `prs.ci_hold.recheck_seconds`. Each held head gets one `#dev` ping and a
  standby line, both naming the PR's "Approve and run workflows" link. The ping
  is recorded only after it was sent, so a failure is retried on the next pass.
  Every pass re-asserts the standby line: an unchanged line costs no write, and
  a line that `status` or `pause` replaced comes back.
- **Approved:** the next pass reviews the head as usual.
- **CI state unreadable or malformed:** never held. It is reviewed as usual and
  logged as `prs.ci_hold_check_failed`.
- **New push:** the new head is classified fresh, with its own ping.

Commands on a held head:

- `review` and `full review` force a round for the head they were issued
  against. The report shows `CI awaiting maintainer approval (not run)`.
- `pause` records the pause but posts no `Review paused` check: a neutral check
  would satisfy the required one. If the hold cannot be confirmed at that
  moment, `pause` posts the check as on any PR. `resume` returns to the hold
  without a second ping.
- Closing or merging the PR drops the hold.

The `prs.ci_hold` keys:

- `enabled`: default `false`. Turning it on is a deploy step.
- `ping`: default `true`. `false` keeps the standby line and skips the `#dev`
  ping.
- `recheck_seconds`: default `60`.

The check run is gated by the App's own permission: it is published only while
the App holds `checks: write`, and `gh-sync status` reports
`checks: enabled` or `checks: unavailable (<reason>)`. `reviews.check_run`
records the install's intent for it and is reported in the `reviews:` line.

The check is designed to be a **required** status check. A required context must
never be absent, so an outage must never block merges: the publisher is
fail-open and concludes `neutral` (never leaving a run missing) when it cannot
reach GitHub, and a paused round publishes a single neutral run per head.
Adding or removing the requirement itself is the operator's branch-protection
or ruleset job and is out of gh-sync's hands.

A reviewer-profile invocation must reach the shared surface explicitly:
`kanban.shared_home` points any `post-review` / `ping-review` subprocess at the
shared Kanban root, and `#dev` is resolved from the main home's
`channel_directory.json` (the invoking profile home is tried first, then the
shared root, then the main home). If no candidate has a channel directory the
send fails loudly with every path tried instead of a bare `Could not resolve`.

## CLI

Installed as a plugin:

```bash
hermes gh-sync status
hermes gh-sync events
hermes gh-sync reconcile --json
hermes gh-sync dry-run-summary
hermes gh-sync label <repo> <number> <label>...
hermes gh-sync retriage <repo> <number>
hermes gh-sync post-triage <repo> <number> --body-file <path>
hermes gh-sync post-review --help
hermes gh-sync approve-board <repo> [--board <slug>]
hermes gh-sync handle --event <name> --delivery <id> --file <payload.json>
```

The same engine runs standalone (air-gapped hosts, cron scripts before the
plugin is enabled) through `bin/gh-sync`:

```bash
~/.hermes/hermes-agent/venv/bin/python bin/gh-sync status
```

`bin/gh-sync` only puts the checkout on `sys.path` and calls
`gh_kanban_sync.cli.main`; it is a thin entry point, not a separate program.

`post-review --source-card <t_...>` exits `3` when the card cannot be found on
the resolved Kanban root. The review itself is still posted; the warning names
the repo, PR, card and kanban home. Pass `--allow-missing-source-card` to keep
the success exit code when the missing card is expected (the warning is still
logged).

`post-review` enforces one verdict per round with a fail-closed security guard.
The review card is resolved from `--card`, else `$HERMES_KANBAN_TASK` (a review
card's own run), else the round's persisted check-run record. When the record
names a valid canonical card, a `--card`/env id that disagrees is refused.
When no record exists, or the record has no canonical card id, a card from
`--card`/env must name the PR exactly as a whole token in its title or body
(`sur9e#44` or `example-org/sur9e#44`; `other-org/sur9e#44`, `repo#55` and
substrings do not count), else it is unverified. A check-run record is
malformed — never absent — when it is empty/whitespace, unparseable, not an
object, or when `round_no`, `sha` (full 40-hex) or `card_id` (`t_` + hex, or
null) has the wrong type or shape; a malformed record is always unverified.
The card and every parent are read strictly: a missing card, malformed record,
read failure, or missing `parents` list is *unverified*, never clearance (a
present but empty list is a verified empty state).

A parent counts as a security card when its assignee is `security`
(case-insensitive) **or** its title starts with "Security". The assignee alone
is mutable (a hand-off can reassign a running card), so the title is a second
marker. A parent whose `assignee` or `title` is missing or unreadable is
unverified, never skipped; so is a parent with a blank title and an assignee
other than `security` (it cannot be classified). `assignee: security` still
counts with a blank title, and a title starting with "Security" still counts
with any assignee.

The report itself is bound to the round before any write and on every path,
including the disclosed security override: it must carry a `head_sha` matching
the dispatched sha (ledger, then the check-run record; a 7+ character prefix
counts) and, when a round record exists, a `round` equal to its `round_no` (a
missing round is not defaulted; the CLI carries its raw presence through
validation). A stale head or round, or conflicting ledger/record shas, is
refused (exit `4`) with no review POST, no check PATCH and no ledger write. A
real (non-dry-run) post also verifies the live head, which must be a full
40-hex sha; an unreadable or short head is refused (exit `4`) before any write.
The review POST is pinned with `commit_id` set to that verified full head. With
no dispatched sha the live head must match the report's head.

Three outcomes, all before any GitHub call or check-run write:

- no pending `security` parent (done/archived or none): post.
- a pending parent: refuse (exit `4`). A still-running parent's message tells
  the reviewer to run `gh-sync wait-security <repo> <n>`, fold the findings in,
  and post once. A `blocked`/`failed`/`crashed` parent will not finish: the
  message tells the reviewer to stop waiting and post once with the disclosed
  override.
- an unverified card/parent state: refuse (exit `4`) naming exactly what could
  not be verified.

`--allow-pending-security "<reason>"` overrides a security/board-read refusal on
an independently bound card; the reason (and what was pending or unverified) is
rendered into the review's Review info. It never overrides a known-invalid card
identity (an unresolved card, a `--card` conflicting with the recorded round
card, or a readable explicit card that does not name the PR), and it changes only
that security disclosure: the round/head binding still runs and still refuses a
stale or unbound report. An `archived` security
parent releases the guard without an override, but the Review info says it was
archived rather than done. Nothing is posted and no check is concluded on a
refusal.

`gh-sync wait-security <repo> <number> [--card t_x] [--timeout SECONDS]
[--interval SECONDS]` polls the review card's `security` parents (default:
every 30 s, 45 min budget) while the reviewer stays running. It makes no GitHub
calls and writes no review state; it prints exactly one JSON line. Exit `0` =
every security parent finished/archived (or none); `3` = a parent
`blocked`/`failed`/`crashed`; `4` = timeout slice (the budget was spent before
a board read, or a board read hit its own timeout); `2` = the card, a parent, or
the round record cannot be verified (a genuine verification failure / invalid
dispatch identity). `--timeout` is one wall-clock budget for the whole call,
including startup and every board read: each read gets exactly the remaining
seconds (no floor), no read starts once the budget is spent, and a read that
hits its own timeout exits `4` (a timeout slice, the same as budget expiry),
never `2`. Run `--timeout 540` under the terminal tool's `timeout=600`. Retry
exit `4` only while slices remain, at most 5 slices in total (≈45 min), calling
`kanban_heartbeat` between slices, and never post between slices; a call killed
with no JSON counts as one timed-out slice (reduce the remaining budget by that
slice). On the final code: `0` → fold the security findings in and post exactly
once; `3` or `4` → post exactly once with
`--allow-pending-security "<what happened>"`, saying the security review did
not finish. Exit `2` = STOP and report; do not override and do not retry — it
is distinct from a security-unverifiable/override case. One verdict total per
round; never post twice. A security parent card must be filed with a title
starting `Security` (the durable classifier is the assignee **or** the title
prefix; a reassigned card keeps the title). Never block on the security card as
a dependency.

A second `post-review` on the same PR head supersedes the first: it re-concludes
the already completed `Hermes review` run with the new title/conclusion, because
GitHub's "Update a check run" endpoint accepts `status`/`conclusion`/`output` on
an existing run. The update is bound to the report's head `sha`, the reviewed
round and the check-run id, so a late report for an older head or round never
concludes a newer round's check on the same head.

`status` prints a `kanban:` line: `shared=<path>` when
`kanban.shared_home` is set, `profile=<path>` otherwise.

`retriage <repo> <number>` re-runs triage for an issue whose triager already
ran: it bumps the triage generation, creates a fresh triager card and leaves
the issue card untouched (status, assignee and archive state are not changed).
It refuses (exit `2`) when the repo is not mapped, the issue is not open on
GitHub, or there is no issue card in state. With `--dry-run` it reports the
planned generation and card without creating anything.

`post-triage <repo> <number> --body-file <path>` posts the triager's
four-section note to the GitHub issue, so the reporter sees it. Every triager
run now writes this comment (step 3 of the triager brief), and promotion posts
the triager card's note as a backstop when the triager did not. The comment
carries the hidden marker `<!-- hermes-triage -->` and is edited in place on a
later run instead of stacking a second comment. The rendered body is refused
(exit `2`, one stdout line) when it contains a per-box absolute path or a
Kanban card id; use repo-relative paths such as `src/pkg/file.py:12` in the
note. Refusals happen before any write. `--dry-run` reads the issue and the
comment page but performs no write, printing the body and the planned
`POST`/`PATCH`.

`reconcile` also backfills reviewer cards for already-open PRs that gh-sync has
no state for yet. Each pass lists the open PRs in every mapped repo and creates
a review card for each non-bot, non-draft PR it has not seen before. PRs that
are already tracked, including ones waiting on a debounce, are left untouched,
so repeated passes are idempotent. In dry-run the create is recorded in
`dry-run.jsonl` and no `kanban` subprocess runs.

## Requires

- **Hermes `>= 0.22`** (`requires_hermes` in `plugin.yaml`).
- **Webhook transport metadata** — `HERMES_WEBHOOK_EVENT_TYPE`,
  `HERMES_WEBHOOK_DELIVERY_ID` and `HERMES_WEBHOOK_DELIVERY_ID_SOURCE`.
  Without it the route script fails closed: rc 2, empty stdout, and the
  delivery is released for retry. It never falls back to hashing the body.
- **`hermes kanban` reopen (`done` → `ready`)** — when a review is requested
  again for a card that is already `done`. Without the primitive, the card
  gets a comment-only "operator must reopen" breadcrumb instead.
- **Cross-board `link-ref`** — when a PR review card belongs to another board.
  Without it, the review card is named in a plain comment instead of a real
  cross-board reference.

Capability detection is lazy: the first handler that needs a primitive runs one
memoised `hermes kanban --help` probe, and a failed probe is treated as
"cannot prove anything" (no fallback note). Set `GH_SYNC_CAPABILITIES` to
override detection explicitly — comma/space-separated names such as
`reopen,link-ref`, or `none`.

Optional, for the webhook transport only (not a Hermes primitive): the
`gh webhook forward` GitHub CLI extension and a token with the `admin:org_hook`
scope. The launchd job runs `deploy/gh_webhook_forward.sh`, which self-heals a
stale org webhook (name `cli` with the forwarder url) before exec'ing the
forwarder and leaves every other hook alone.

### Webhook forwarder secret

`deploy/gh_webhook_forward.sh` passes the secret as `--secret` because the
`gh webhook forward` extension (v0.2.0) offers no environment-variable, file or
stdin input for it. The value is therefore visible in the process table (argv)
to any local process that can read it. Do not patch the installed extension to
"fix" this; revisit the wrapper if upstream adds an env/file input.

## License

MIT. See `LICENSE`.
