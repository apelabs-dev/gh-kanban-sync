"""C4 — outside-repo pr-watch reconciler (ported from ~/.hermes/scripts/pr_watch.py).

Every emit/silent case is exercised against recorded ``gh`` JSON in
``tests/fixtures/prwatch`` through :class:`FakeGh`; nothing here shells out to a
real ``gh`` or touches the live ``~/.hermes/watcher-state/pr-watch.json`` except
the one read-only baseline test, which asserts the source file is unchanged.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from gh_kanban_sync import plugins, prwatch, reconcile
from gh_kanban_sync.config import PrwatchConfig, load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.state import State

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "prwatch"
TEST_CONFIG = REPO_ROOT / "tests" / "fixtures" / "config.test.yaml"
LIVE_LEGACY_STATE = Path.home() / ".hermes" / "watcher-state" / "pr-watch.json"

TEST_AUTHOR = "octocat"
"""The non-personal login the enabled-path tests configure."""

PRWATCH_ORG = "acme"
"""The org the pr-watch tests configure; the exclusion must come from config, so
the tests never run with the shipped placeholder org."""

REPO = "NousResearch/hermes-agent"
NUMBER = 147742


# --------------------------------------------------------------------------
# harness
# --------------------------------------------------------------------------
def fx(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def proc(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def canonical_search(args, author=TEST_AUTHOR, excluded_org: str | None = PRWATCH_ORG):
    """True only for the split-qualifier search argv the transport must build.

    With *excluded_org* falsy the canonical shape has no ``-org:`` qualifier and
    no trailing ``--``.
    """
    if any(" " in arg for arg in args):
        return False
    for qualifier in ("is:pr", "is:open", "author:%s" % author):
        if qualifier not in args:
            return False
    if excluded_org:
        if "--" not in args:
            return False
        separator = args.index("--")
        if args[separator + 1 : separator + 2] != ["-org:%s" % excluded_org]:
            return False
    else:
        if "--" in args or any(arg.startswith("-org:") for arg in args):
            return False
    before = args[: args.index("--")] if "--" in args else args
    tail = ["--limit", "100", "--json", "repository,number"]
    return any(
        before[index : index + len(tail)] == tail
        for index in range(len(before) - len(tail) + 1)
    )


class FakeGh(prwatch.GhCli):
    """Recorded-response stand-in for the ``gh`` binary (read-only verbs only).

    It is a real :class:`prwatch.GhCli` with the subprocess replaced by
    :meth:`_respond`, so the argv the reconciler builds and the JSON parsing are
    exercised too — only the process launch is faked.
    """

    def __init__(self, search=None, prs=None, inline=None, fail=None, author=None):
        self.search = fx("search_open.json") if search is None else list(search)
        self.prs = dict(prs or {})
        self.inline = dict(inline or {})
        self.fail = dict(fail or {})
        self.author = author
        self.calls: list[list[str]] = []
        super().__init__(binary="gh", runner=self._respond)

    @property
    def args(self) -> list[list[str]]:
        return [call[1:] for call in self.calls]

    def fail_matching(self, fragment: str, message: str) -> None:
        self.fail[fragment] = message

    def _respond(self, argv):
        self.calls.append(list(argv))
        args = list(argv[1:])
        joined = " ".join(args)
        for fragment, message in self.fail.items():
            if fragment in joined:
                return proc(argv, 1, "", message)
        if args[:2] == ["search", "prs"]:
            expected_author = self.author or TEST_AUTHOR
            if not canonical_search(args, author=expected_author) and not canonical_search(
                args, author=expected_author, excluded_org=None
            ):
                return proc(
                    argv, 1, "", "unexpected gh search argv: %s" % joined
                )
            return proc(argv, 0, json.dumps(self.search))
        if args[:2] == ["pr", "view"]:
            number = int(args[2])
            repo = args[args.index("-R") + 1]
            data = self.prs.get((repo, number))
            if data is None:
                return proc(argv, 1, "", "could not resolve to a PullRequest")
            return proc(argv, 0, json.dumps(data))
        if args[:1] == ["api"]:
            path = args[1].split("?")[0].split("/")
            repo = "%s/%s" % (path[1], path[2])
            number = int(path[4])
            return proc(argv, 0, json.dumps(self.inline.get((repo, number), [])))
        return proc(argv, 128, "", "unexpected argv: %s" % joined)


def one_pr(
    fixture="pr_open_green.json", inline="inline_comments.json", number=NUMBER, author=None
):
    """A FakeGh whose search returns exactly one outside PR."""
    return FakeGh(
        search=[{"repository": {"nameWithOwner": REPO}, "number": number}],
        prs={(REPO, number): fx(fixture)},
        inline={(REPO, number): fx(inline) if inline else []},
        author=author,
    )


@pytest.fixture
def make_ctx(tmp_path):
    built = []

    def _make(dry_run=True, org=PRWATCH_ORG):
        # The org lives in config only; the fixture config carries the shipped
        # placeholder, so every pr-watch test swaps in a non-placeholder org.
        config = replace(
            with_overrides(
                load_config(TEST_CONFIG),
                dry_run=dry_run,
                state_dir=tmp_path / "state",
            ),
            org=org,
            prwatch=PrwatchConfig(author=TEST_AUTHOR),
        )
        ctx = build_context(config)
        built.append(ctx)
        return ctx

    yield _make
    for ctx in built:
        ctx.close()


@pytest.fixture
def legacy_missing(tmp_path):
    """A legacy state path that does not exist (no implicit live-state import)."""
    return tmp_path / "no-such-legacy" / "pr-watch.json"


def run_pass(ctx, gh, legacy_path, **kwargs):
    return prwatch.run(ctx, gh=gh, legacy_path=legacy_path, **kwargs)


def read_state(ctx) -> dict:
    path = Path(ctx.config.state_dir) / prwatch.STATE_FILENAME
    return json.loads(path.read_text(encoding="utf-8"))


def dry_run_records(ctx) -> list[dict]:
    path = Path(ctx.config.state_dir) / "dry-run.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def swap(gh, fixture, inline=None):
    """Replace the tracked PR's recorded view (simulates the next poll)."""
    gh.prs[(REPO, NUMBER)] = fx(fixture)
    if inline is not None:
        gh.inline[(REPO, NUMBER)] = fx(inline) if inline else []


def baseline(ctx, gh, legacy_path):
    out = run_pass(ctx, gh, legacy_path)
    assert out["events"] == 0, out
    return out


# --------------------------------------------------------------------------
# unit: classification helpers
# --------------------------------------------------------------------------
def test_ci_state_classification():
    assert prwatch.ci_state(None) == "none"
    assert prwatch.ci_state([]) == "none"
    assert prwatch.ci_state([{"conclusion": "SUCCESS"}]) == "green"
    assert prwatch.ci_state([{"conclusion": "FAILURE"}]) == "red"
    assert prwatch.ci_state([{"conclusion": "TIMED_OUT"}]) == "red"
    assert prwatch.ci_state([{"state": "queued"}]) == "pending"
    assert prwatch.ci_state([{"status": "IN_PROGRESS"}]) == "pending"
    # "ignore action_required + cancelled": never a red alert.
    assert prwatch.ci_state([{"conclusion": "ACTION_REQUIRED"}]) != "red"
    assert prwatch.ci_state([{"conclusion": "CANCELLED"}]) != "red"
    assert prwatch.ci_state([{"conclusion": "ACTION_REQUIRED"}, {"conclusion": "QUEUED"}]) == "pending"


def test_is_bot_uses_config_and_fallbacks(shipped_config):
    assert prwatch.is_bot("coderabbitai[bot]", shipped_config)
    assert prwatch.is_bot("dependabot[bot]")
    assert prwatch.is_bot("github-actions")
    assert not prwatch.is_bot("alice", shipped_config)
    assert not prwatch.is_bot("")


def test_snippet_collapses_whitespace_and_truncates():
    assert prwatch.snippet("  a \n b  ") == "a b"
    long = "x" * 400
    assert prwatch.snippet(long).endswith("…")
    assert len(prwatch.snippet(long)) == prwatch.SNIPPET_LEN


def test_summarise_drops_his_activity_and_bot_noise():
    view = fx("pr_self_activity.json")
    recorded_author = view["reviews"][0]["author"]["login"]
    cur = prwatch.summarise(
        REPO,
        NUMBER,
        view,
        fx("inline_comments.json"),
        author=recorded_author,
        config=load_config(TEST_CONFIG),
    )
    # the recorded author's review/comment gone; bob's inline kept; the bot
    # inline dropped.
    assert [review["login"] for review in cur["reviews"]] == []
    assert [comment["login"] for comment in cur["comments"]] == ["bob"]
    assert cur["comments"][0]["kind"] == "inline"
    assert cur["comments"][0]["path"] == "src/transport.py"


def test_search_open_prs_sends_separate_qualifiers(make_ctx, legacy_missing):
    """Regression: the whole query must not be one quoted argv element."""
    recorded = fx("search_open_real.json")
    seen: list[list[str]] = []

    def recorder(argv):
        seen.append(list(argv))
        return proc(argv, 0, json.dumps(recorded))

    client = prwatch.GhCli(binary="gh", runner=recorder)
    found = client.search_open_prs(TEST_AUTHOR, excluded_org=PRWATCH_ORG)

    expected = [
        "gh",
        "search",
        "prs",
        "is:pr",
        "is:open",
        "author:%s" % TEST_AUTHOR,
        "--limit",
        "100",
        "--json",
        "repository,number",
        "--",
        "-org:acme",
    ]
    assert seen == [expected]
    assert not any(" " in arg for arg in seen[0])
    assert found == recorded

    # The same real-shaped payload also baselines both PRs through run().
    ctx = make_ctx(dry_run=False)
    gh = FakeGh(
        search=recorded,
        prs={
            (REPO, 147742): fx("pr_open_green.json"),
            (REPO, 145384): fx("pr_open_green.json"),
        },
        inline={},
    )
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert out["discovered"] == 2
    assert out["tracked"] == 2
    assert sorted(read_state(ctx)["prs"]) == [
        "NousResearch/hermes-agent#145384",
        "NousResearch/hermes-agent#147742",
    ]


# --------------------------------------------------------------------------
# silent cases
# --------------------------------------------------------------------------
def test_first_sighting_baselines_silently(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert out["pings"] == 0
    assert out["tracked"] == 1
    assert capsys.readouterr().out == ""
    entry = read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]
    assert entry["review_ids"] == ["PRR_kwDO1"]
    assert entry["comment_ids"] == ["IC_kwDO1", "inline-301"]
    assert entry["ci"] == "green"
    assert entry["mergeable"] == "MERGEABLE"
    assert entry["ci_alerted"] is False


def test_no_change_is_silent(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert capsys.readouterr().out == ""


def test_his_own_activity_is_silent(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_self_activity.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert capsys.readouterr().out == ""


def test_bot_only_noise_is_silent(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_bot_noise.json", inline="inline_comments.json")
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert capsys.readouterr().out == ""


def test_mergeable_unknown_is_not_a_conflict(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_mergeable_unknown.json", inline="")
    assert run_pass(ctx, gh, legacy_missing)["events"] == 0
    assert capsys.readouterr().out == ""
    # UNKNOWN never overwrites the last known value ...
    assert read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]["mergeable"] == "MERGEABLE"
    # ... so a real flip to CONFLICTING afterwards still alerts.
    swap(gh, "pr_conflict.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    assert out["events"] == 1
    assert "merge conflict" in capsys.readouterr().out


def test_org_prs_are_never_tracked(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=False)
    gh = FakeGh(
        search=fx("search_open.json"),
        prs={(REPO, NUMBER): fx("pr_open_green.json"), ("python-poetry/poetry", 9912): fx("pr_open_green.json")},
        inline={},
    )
    out = run_pass(ctx, gh, legacy_missing)

    assert out["excluded_org_skipped"] == 1
    assert out["tracked"] == 2
    assert not any("acme/sur9e" in " ".join(args) for args in gh.args)
    assert sorted(read_state(ctx)["prs"]) == [
        "NousResearch/hermes-agent#147742",
        "python-poetry/poetry#9912",
    ]


def test_configured_org_drives_the_search_exclusion(make_ctx, legacy_missing):
    """(a) The org exclusion comes from config.org, not a module constant."""
    ctx = make_ctx(dry_run=False, org="acme")
    gh = one_pr()
    run_pass(ctx, gh, legacy_missing)

    search = [args for args in gh.args if args[:2] == ["search", "prs"]]
    assert search, gh.args
    assert search[0][-2:] == ["--", "-org:acme"]


def test_configured_prwatch_author_drives_the_search(tmp_path, legacy_missing):
    """(a) A configured author replaces the hardcoded default in the gh argv."""
    text = TEST_CONFIG.read_text(encoding="utf-8").replace(
        "org: example-org", "org: %s" % PRWATCH_ORG, 1
    )
    text += "\nprwatch:\n  author: %s\n" % TEST_AUTHOR
    path = tmp_path / "config.prwatch.yaml"
    path.write_text(text, encoding="utf-8")

    config = with_overrides(
        load_config(path), dry_run=False, state_dir=tmp_path / "state"
    )
    ctx = build_context(config)
    try:
        gh = one_pr(author=TEST_AUTHOR)
        out = run_pass(ctx, gh, legacy_missing)

        search = [args for args in gh.args if args[:2] == ["search", "prs"]]
        assert search, gh.args
        qualifiers = [arg for arg in search[0] if arg.startswith("author:")]
        assert qualifiers == ["author:%s" % TEST_AUTHOR]
        assert out["error_count"] == 0, out["errors"]
    finally:
        ctx.close()


def test_unset_prwatch_author_disables_the_watch(tmp_path, legacy_missing):
    """(b) With no configured author the pass is skipped before any gh call."""
    config = replace(
        with_overrides(
            load_config(TEST_CONFIG),
            dry_run=False,
            state_dir=tmp_path / "state",
        ),
        org=PRWATCH_ORG,
        prwatch=PrwatchConfig(author=None),
    )
    ctx = build_context(config)
    try:
        gh = one_pr()
        out = run_pass(ctx, gh, legacy_missing)

        assert gh.calls == []
        assert out == {
            "disabled": True,
            "skipped": True,
            "reason": "prwatch.author is unset",
            "author": None,
            "tracked": 0,
            "discovered": 0,
            "excluded_org_skipped": 0,
            "events": 0,
            "pings": 0,
            "error_count": 0,
            "errors": [],
            "fail_streak": 0,
            "alerted": False,
            "notified": [],
            "mirrored": 0,
            "legacy_import": None,
            "state_path": None,
        }
    finally:
        ctx.close()


def test_disabled_run_has_no_side_effects_and_logs_once(tmp_path):
    """(e) Disabled is fully side-effect free and warns once per run, not per repo."""
    config = replace(
        with_overrides(
            load_config(TEST_CONFIG),
            dry_run=False,
            state_dir=tmp_path / "state",
        ),
        org=PRWATCH_ORG,
        prwatch=PrwatchConfig(author=None),
    )
    ctx = build_context(config)
    notifications: list[tuple] = []
    warnings: list[str] = []

    class RecordingLogger:
        def warning(self, message, *args, **kwargs):
            warnings.append(message)

        def debug(self, message, *args, **kwargs):
            pass

        def info(self, message, *args, **kwargs):
            pass

    ctx.logger = RecordingLogger()
    ctx.notify_fn = lambda *args, **kwargs: notifications.append((args, kwargs))
    try:
        gh = FakeGh(
            search=[
                {"repository": {"nameWithOwner": REPO}, "number": NUMBER},
                {"repository": {"nameWithOwner": "python-poetry/poetry"}, "number": 9912},
            ],
            prs={(REPO, NUMBER): fx("pr_open_green.json")},
            inline={},
        )
        legacy = FIXTURES / "legacy_pr_watch_state.json"
        first = run_pass(ctx, gh, legacy)
        second = run_pass(ctx, gh, legacy)

        assert first["disabled"] is True and second["disabled"] is True
        assert gh.calls == []
        assert notifications == []
        assert warnings == [prwatch.PRWATCH_DISABLED_WARNING] * 2
        state_dir = Path(ctx.config.state_dir)
        assert not (state_dir / prwatch.STATE_FILENAME).exists()
        assert not (state_dir / prwatch.LEGACY_SNAPSHOT_FILENAME).exists()
        assert ctx.state.outside_prs() == []
    finally:
        ctx.close()


def test_explicit_author_beats_the_configured_author(make_ctx, legacy_missing):
    """(d) An explicit run(author=...) wins over config.prwatch.author."""
    ctx = make_ctx(dry_run=False)
    gh = one_pr(author="mona")
    run_pass(ctx, gh, legacy_missing, author="mona")

    search = [args for args in gh.args if args[:2] == ["search", "prs"]]
    assert search, gh.args
    qualifiers = [arg for arg in search[0] if arg.startswith("author:")]
    assert qualifiers == ["author:mona"]


def test_search_open_prs_requires_an_explicit_author():
    """(c) The helper has no fallback login: the author is a required argument."""
    seen: list[list[str]] = []

    def recorder(argv):
        seen.append(list(argv))
        return proc(argv, 0, json.dumps([]))

    client = prwatch.GhCli(binary="gh", runner=recorder)
    client.search_open_prs(TEST_AUTHOR, excluded_org=PRWATCH_ORG)
    assert "author:%s" % TEST_AUTHOR in seen[0]

    with pytest.raises(TypeError):
        client.search_open_prs()


def test_no_prwatch_argv_carries_a_placeholder_org(make_ctx, legacy_missing):
    """(b) After de-hardcoding no default can emit a placeholder org."""
    assert not hasattr(prwatch, "EXCLUDED_ORG")
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    run_pass(ctx, gh, legacy_missing)

    joined = " ".join(" ".join(args) for args in gh.args)
    assert "example-org" not in joined
    assert "-org:%s" % PRWATCH_ORG in joined


def test_empty_org_adds_no_qualifier_and_warns_once(make_ctx, legacy_missing):
    """(c) An install with no org configured excludes nothing and says so."""
    ctx = make_ctx(dry_run=False, org="")
    warnings: list[str] = []

    class RecordingLogger:
        def warning(self, message, *args, **kwargs):
            warnings.append(message)

        def debug(self, message, *args, **kwargs):
            pass

        def info(self, message, *args, **kwargs):
            pass

    ctx.logger = RecordingLogger()
    gh = one_pr()
    out = run_pass(ctx, gh, legacy_missing)

    search = [args for args in gh.args if args[:2] == ["search", "prs"]]
    assert search, gh.args
    assert not any(arg.startswith("-org:") for arg in search[0])
    assert "--" not in search[0]
    assert out["tracked"] == 1
    assert warnings == [prwatch.ORG_UNSET_WARNING]


# --------------------------------------------------------------------------
# emit cases
# --------------------------------------------------------------------------
def test_new_review_by_someone_else_emits(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_review_approved.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert out["events"] == 1
    assert out["pings"] == 1
    assert out["notified"] == ["dev"]
    assert printed.startswith(
        "[#dev] 🔔 **PR watch** — 1 new review/comment"
    )
    assert "👀 carol approved" in printed
    assert "**%s#%d** · Add a retry budget" % (REPO, NUMBER) in printed
    assert "https://github.com/NousResearch/hermes-agent/pull/147742" in printed


def test_changes_requested_review_emits(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_review_changes_requested.json", inline="")
    run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert "👀 dave requested changes" in printed
    assert "backoff caps at 4s" in printed
    assert "1 new review/comment" in printed


def test_bot_review_requesting_changes_emits(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_bot_changes_requested.json", inline="")
    run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert "👀 copilot-pull-request-reviewer requested changes" in printed


def test_new_conversation_comment_emits(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    view = copy.deepcopy(fx("pr_open_green.json"))
    view["comments"].append(
        {"id": "IC_kwDO9", "author": {"login": "erin"}, "body": "rebased the base, please retry"}
    )
    gh.prs[(REPO, NUMBER)] = view
    run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert "💬 erin commented" in printed
    assert "rebased the base" in printed


def test_new_inline_comment_emits_with_path(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr(inline=None)
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    gh.inline[(REPO, NUMBER)] = fx("inline_comments.json")
    run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert "💬 bob commented on src/transport.py" in printed
    assert "O(n^2)" in printed
    # the bot inline comment in the same payload stays out
    assert "nit: rename" not in printed


def test_ci_red_alerts_once_then_goes_quiet(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_ci_red.json", inline="")
    first = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out
    assert first["events"] == 1
    assert "🔴 CI is failing." in printed
    assert "1 CI red" in printed
    assert read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]["ci_alerted"] is True

    second = run_pass(ctx, gh, legacy_missing)
    assert second["events"] == 0
    assert capsys.readouterr().out == ""


def test_action_required_is_not_a_red_alert(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_ci_action_required.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert capsys.readouterr().out == ""


def test_ci_green_again_after_red(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    swap(gh, "pr_ci_red.json", inline="")
    run_pass(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_open_green.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert out["events"] == 1
    assert "🟢 CI is green again." in printed
    assert read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]["ci_alerted"] is False


def test_merge_conflict_alert(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_conflict.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert out["events"] == 1
    assert "⚠️ merge conflict with the base branch" in printed
    assert "1 conflict" in printed


def test_merged_emits_and_stops_tracking(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_merged.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert out["events"] == 1
    assert "✅ merged by maintainer. Clean up the local clone + fork branch." in printed
    assert "1 merged" in printed
    assert read_state(ctx)["prs"] == {}

    # Gone from search *and* from tracking: no further fetches, no output.
    gh.search = []
    before = len(gh.calls)
    again = run_pass(ctx, gh, legacy_missing)
    assert again["events"] == 0
    assert again["tracked"] == 0
    assert len(gh.calls) == before + 1  # only the search call
    assert capsys.readouterr().out == ""


def test_closed_unmerged_emits_and_stops_tracking(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = one_pr()
    baseline(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_closed.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out

    assert out["events"] == 1
    assert "❌ closed without merging. Check the thread for why." in printed
    assert "1 closed" in printed
    assert read_state(ctx)["prs"] == {}


def test_first_sighting_of_missing_pr_is_never_tracked(make_ctx, legacy_missing, capsys):
    """A PR that is already closed when first discovered produces no ping."""
    ctx = make_ctx(dry_run=False)
    gh = one_pr("pr_closed.json", inline="")
    gh.prs[(REPO, NUMBER)]["state"] = "OPEN"
    run_pass(ctx, gh, legacy_missing)
    capsys.readouterr()

    gh.search = [{"repository": {"nameWithOwner": "fresh/repo"}, "number": 7}]
    gh.prs[("fresh/repo", 7)] = fx("pr_closed.json")
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 0
    assert "fresh/repo#7" not in read_state(ctx)["prs"]
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------
# dry-run
# --------------------------------------------------------------------------
def test_dry_run_intercepts_pings(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=True)
    gh = one_pr()
    run_pass(ctx, gh, legacy_missing)
    capsys.readouterr()

    swap(gh, "pr_merged.json", inline="")
    out = run_pass(ctx, gh, legacy_missing)

    assert out["events"] == 1
    assert out["pings"] == 1
    assert capsys.readouterr().out == ""

    records = [record for record in dry_run_records(ctx) if record["op"] == "discord.send"]
    assert len(records) == 1
    payload = records[0]["payload"]
    assert payload["target"] == "discord:#dev"
    assert payload["mode"] == "stdout"
    assert "merged" in payload["text"]


def test_dry_run_still_baselines_state(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=True)
    gh = one_pr()
    out = run_pass(ctx, gh, legacy_missing)

    assert out["tracked"] == 1
    assert read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]["ci"] == "green"


# --------------------------------------------------------------------------
# failure streak
# --------------------------------------------------------------------------
def test_failure_streak_alerts_first_then_every_fourth(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = FakeGh(search=[])
    gh.fail_matching("search prs", "gh: authentication failed")

    first = run_pass(ctx, gh, legacy_missing)
    printed = capsys.readouterr().out
    assert first["fail_streak"] == 1
    assert first["alerted"] is True
    assert first["notified"] == ["logs"]
    assert "[#logs] 🔴 **pr-watch check failed (streak 1)**" in printed
    assert "authentication failed" in printed

    streaks = {}
    for _ in range(3):
        out = run_pass(ctx, gh, legacy_missing)
        streaks[out["fail_streak"]] = (out["alerted"], capsys.readouterr().out)

    assert streaks[2] == (False, "")
    assert streaks[3] == (False, "")
    assert streaks[4][0] is True
    assert "streak 4" in streaks[4][1]

    # 5th consecutive failure is silent again
    fifth = run_pass(ctx, gh, legacy_missing)
    assert fifth["fail_streak"] == 5
    assert fifth["alerted"] is False
    assert capsys.readouterr().out == ""

    # a good pass resets the streak
    healthy = FakeGh(search=[])
    healthy.prs = gh.prs
    reset = run_pass(ctx, healthy, legacy_missing)
    assert reset["fail_streak"] == 0
    assert reset["alerted"] is False


def test_one_bad_pr_does_not_stop_the_others(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    other = ("python-poetry/poetry", 9912)
    gh = FakeGh(
        search=[
            {"repository": {"nameWithOwner": REPO}, "number": NUMBER},
            {"repository": {"nameWithOwner": other[0]}, "number": other[1]},
        ],
        prs={(REPO, NUMBER): fx("pr_open_green.json")},
        inline={},
    )
    baseline(ctx, gh, legacy_missing)
    assert read_state(ctx)["prs"] == {"%s#%d" % (REPO, NUMBER): read_state(ctx)["prs"]["%s#%d" % (REPO, NUMBER)]}
    assert gh.prs.get(other) is None
    # The missing PR shows up as an error, the healthy one is still tracked.
    out = run_pass(ctx, gh, legacy_missing)
    assert out["error_count"] >= 1
    assert any("python-poetry/poetry#9912" in error for error in out["errors"])
    assert "%s#%d" % (REPO, NUMBER) in read_state(ctx)["prs"]


# --------------------------------------------------------------------------
# state / baseline import
# --------------------------------------------------------------------------
def test_baseline_import_from_copied_state_file(make_ctx, tmp_path, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    copied = tmp_path / "copied-pr-watch.json"
    shutil.copy2(FIXTURES / "legacy_pr_watch_state.json", copied)
    before = hashlib.sha256(copied.read_bytes()).hexdigest()

    gh = FakeGh(
        search=[
            {"repository": {"nameWithOwner": REPO}, "number": NUMBER},
            {"repository": {"nameWithOwner": "python-poetry/poetry"}, "number": 9912},
        ],
        prs={
            (REPO, NUMBER): fx("pr_open_green.json"),
            ("python-poetry/poetry", 9912): fx("pr_ci_red.json"),
        },
        inline={},
    )
    out = run_pass(ctx, gh, copied, now="2026-11-03T18:00:00Z")

    # Imported exactly the outside-repo keys, dropped the two org ones.
    assert out["legacy_import"]["imported"] == 2
    assert out["legacy_import"]["dropped_org"] == 2
    # Everything matches the baseline, so nothing is emitted on the first pass.
    assert out["events"] == 0
    assert capsys.readouterr().out == ""
    assert sorted(read_state(ctx)["prs"]) == [
        "NousResearch/hermes-agent#147742",
        "python-poetry/poetry#9912",
    ]
    # The imported failure streak is carried into the file, and a clean pass
    # resets it (pr_watch.py semantics).
    second_state = tmp_path / "second-state" / prwatch.STATE_FILENAME
    seeded = prwatch.import_legacy(
        second_state, copied, excluded_org=ctx.config.org
    )
    assert seeded["imported"] == 2
    assert json.loads(second_state.read_text(encoding="utf-8"))["fail_streak"] == 2
    assert read_state(ctx)["fail_streak"] == 0
    assert read_state(ctx)["legacy_imported_at"] == "2026-11-03T18:00:00Z"

    # The copied source file is untouched, byte for byte.
    assert hashlib.sha256(copied.read_bytes()).hexdigest() == before

    # And a verbatim snapshot of the copied bytes lives next to the new state.
    snapshot = Path(ctx.config.state_dir) / prwatch.LEGACY_SNAPSHOT_FILENAME
    assert snapshot.read_bytes() == (FIXTURES / "legacy_pr_watch_state.json").read_bytes()


def test_legacy_import_is_once_only(make_ctx, tmp_path, legacy_missing):
    ctx = make_ctx(dry_run=False)
    gh = one_pr(inline="")
    run_pass(ctx, gh, legacy_missing)  # creates the state file

    copied = tmp_path / "copied.json"
    shutil.copy2(FIXTURES / "legacy_pr_watch_state.json", copied)
    import_result = prwatch.import_legacy(
        Path(ctx.config.state_dir) / prwatch.STATE_FILENAME, copied
    )

    assert import_result["skipped"] is True
    assert import_result["imported"] == 0


def test_legacy_import_tolerates_missing_or_broken_source(tmp_path):
    state_path = tmp_path / "state" / "prwatch.json"
    missing = prwatch.import_legacy(state_path, tmp_path / "nope.json")
    assert missing == {"imported": 0, "dropped_org": 0, "skipped": False, "source": str(tmp_path / "nope.json")}
    assert not state_path.exists()

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert prwatch.import_legacy(state_path, broken)["imported"] == 0
    assert not state_path.exists()


@pytest.mark.skipif(not LIVE_LEGACY_STATE.exists(), reason="live pr-watch state absent")
def test_live_pr_watch_state_is_imported_read_only(make_ctx, tmp_path):
    """The real state file is copied into the new state, never written."""
    ctx = make_ctx(dry_run=False)
    before_bytes = LIVE_LEGACY_STATE.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()

    copied = tmp_path / "live-copy.json"
    shutil.copy2(LIVE_LEGACY_STATE, copied)  # we test the copy, not the original
    raw = json.loads(before_bytes.decode("utf-8"))
    # Nothing in the live file belongs to the configured test org, so every key
    # is imported; the drop path has its own deterministic fixture test below.
    org_keys = [key for key in raw["prs"] if key.split("/")[0] == PRWATCH_ORG]

    gh = FakeGh(search=[], prs={}, inline={})
    out = prwatch.import_legacy(
        Path(ctx.config.state_dir) / prwatch.STATE_FILENAME,
        copied,
        excluded_org=ctx.config.org,
    )

    assert out["imported"] == len(raw["prs"]) - len(org_keys)
    assert out["dropped_org"] == len(org_keys) == 0
    assert hashlib.sha256(LIVE_LEGACY_STATE.read_bytes()).hexdigest() == before_hash
    imported = read_state(ctx)["prs"]
    assert not any(key.split("/")[0] == PRWATCH_ORG for key in imported)
    assert set(imported) | set(org_keys) == set(raw["prs"])
    assert gh.calls == []


def test_legacy_import_drops_the_configured_org(tmp_path):
    """Legacy keys inside the configured org are dropped (C3 owns those PRs)."""
    state_path = tmp_path / "state" / prwatch.STATE_FILENAME
    state_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = FIXTURES / "legacy_pr_watch_state.json"
    raw = json.loads(legacy.read_text(encoding="utf-8"))
    org_keys = [key for key in raw["prs"] if key.split("/")[0] == PRWATCH_ORG]
    assert org_keys, "fixture must contain keys inside the configured org"

    out = prwatch.import_legacy(state_path, legacy, excluded_org=PRWATCH_ORG)

    assert out["dropped_org"] == len(org_keys)
    assert out["imported"] == len(raw["prs"]) - len(org_keys)
    imported = json.loads(state_path.read_text(encoding="utf-8"))["prs"]
    assert not any(key.split("/")[0] == PRWATCH_ORG for key in imported)


def test_state_writes_leave_no_temp_files(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=False)
    run_pass(ctx, one_pr(), legacy_missing)
    run_pass(ctx, one_pr(), legacy_missing)

    state_dir = Path(ctx.config.state_dir)
    assert not list(state_dir.glob(".prwatch-*"))
    assert (state_dir / prwatch.STATE_FILENAME).exists()


def test_state_mirrors_into_state_db(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=False)
    run_pass(ctx, one_pr(), legacy_missing)

    rows = ctx.state.outside_prs()
    assert len(rows) == 1
    row = rows[0]
    assert (row["repo"], row["number"]) == (REPO, NUMBER)
    assert row["author"] == TEST_AUTHOR
    assert row["last_state"] == "OPEN"
    assert row["last_ci_state"] == "green"
    assert row["last_review_key"]
    assert row["last_checked_at"]


# --------------------------------------------------------------------------
# reconcile hook + feature module
# --------------------------------------------------------------------------
class FakeApi:
    def __init__(self, repos=None):
        self.repos = repos or []

    def get_all(self, path, params=None):
        return self.repos


def test_global_reconciler_runs_once_per_pass():
    from types import SimpleNamespace

    calls = []
    reconcile.register_reconciler("pr", lambda ctx, repo: calls.append(repo))
    reconcile.register_global_reconciler(lambda ctx: calls.append("global"))
    reconcile.register_global_reconciler(lambda ctx: calls.append("global"))  # idempotent by name

    state = State(":memory:")
    state.migrate()
    ctx = SimpleNamespace(
        gh=FakeApi([{"full_name": "example-org/sur9e", "archived": False}]),
        config=SimpleNamespace(org="example-org", state_dir=str(Path("."))),
        logger=None,
    )
    summary = reconcile.run_reconcile(ctx)

    assert calls.count("global") == 1
    assert summary["kinds"]["pr"] == {"calls": 1, "errors": 0}
    assert summary["globals"][0]["ok"] is True
    assert len(summary["globals"]) == 1


def test_c1_summary_shape_unchanged_without_globals():
    from types import SimpleNamespace

    ctx = SimpleNamespace(
        gh=FakeApi([]),
        config=SimpleNamespace(org="example-org", state_dir=str(Path("."))),
        logger=None,
    )
    summary = reconcile.run_reconcile(ctx)
    assert "globals" not in summary
    assert summary["kinds"] == {}


def test_global_reconciler_runs_without_app_client():
    from types import SimpleNamespace

    seen = []
    reconcile.register_global_reconciler(lambda ctx: seen.append(True))
    ctx = SimpleNamespace(gh=None, config=None, logger=None)

    summary = reconcile.run_reconcile(ctx)

    assert seen == [True]
    assert "no GitHub client configured" in summary["errors"]


def test_global_reconciler_failure_is_reported_not_raised():
    from types import SimpleNamespace

    def boom(ctx):
        raise RuntimeError("kaboom")

    reconcile.register_global_reconciler(boom)
    ctx = SimpleNamespace(
        gh=FakeApi([]),
        config=SimpleNamespace(org="example-org", state_dir=str(Path("."))),
        logger=None,
    )

    summary = reconcile.run_reconcile(ctx)

    assert summary["globals"][0]["ok"] is False
    assert "kaboom" in summary["globals"][0]["error"]
    assert any("global" in error for error in summary["errors"])


def test_feature_module_registers_the_reconciler():
    reconcile.reset_reconcilers()
    plugins._LOADED = None
    plugins.load_all()

    registered = reconcile.registered_reconcilers()
    assert "gh_kanban_sync.features.prwatch" in plugins._LOADED
    assert registered["global"] == [prwatch.run]


# --------------------------------------------------------------------------
# read-only guarantee
# --------------------------------------------------------------------------
FAKE_GH_SCRIPT = '''#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
def canonical(a):
    if any(" " in item for item in a):
        return False
    if "--" not in a or "-org:__ORG__" not in a:
        return False
    return "is:pr" in a and "is:open" in a and any(item.startswith("author:") for item in a)
if args[:2] == ["search", "prs"]:
    if not canonical(args):
        sys.stderr.write("unexpected gh search argv: " + repr(args) + "\\n")
        sys.exit(1)
    print(json.dumps([{"repository": {"nameWithOwner": "outside/contrib"}, "number": 7}]))
elif args[:2] == ["pr", "view"]:
    print(json.dumps(%r))
elif args[:1] == ["api"]:
    print("[]")
else:
    sys.exit(128)
'''

@pytest.fixture
def prwatch_config_path(tmp_path):
    """config.test.yaml with a non-placeholder org (the org lives in config)."""
    text = TEST_CONFIG.read_text(encoding="utf-8").replace(
        "org: example-org", "org: %s" % PRWATCH_ORG, 1
    )
    text += "\nprwatch:\n  author: %s\n" % TEST_AUTHOR
    path = tmp_path / "config.prwatch.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_cli_reconcile_runs_the_prwatch_pass(tmp_path, prwatch_config_path):
    """The shipped entrypoint wires the feature module: `gh-sync reconcile`."""
    import os
    import sys

    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        (FAKE_GH_SCRIPT % fx("pr_open_green.json")).replace("__ORG__", PRWATCH_ORG),
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    state_dir = tmp_path / "state"
    env = dict(os.environ)
    env.update(
        {
            "GH_SYNC_STATE_DIR": str(state_dir),
            "GH_SYNC_DRY_RUN": "1",
            "GH_SYNC_CONFIG": str(prwatch_config_path),
            "PRWATCH_GH": str(fake_gh),
            "HERMES_HOME": str(tmp_path / "home"),
        }
    )
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "bin" / "gh-sync"), "reconcile", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.stdout.strip(), result.stderr
    summary = json.loads(result.stdout)
    prwatch_result = [
        entry for entry in summary.get("globals", []) if entry["name"].endswith("prwatch.run")
    ]
    assert prwatch_result, summary
    assert prwatch_result[0]["ok"] is True
    assert prwatch_result[0]["result"]["tracked"] == 1
    assert (state_dir / prwatch.STATE_FILENAME).exists()
    # ctx.gh is None in the shipped config (app_id: null); C1 reports that, and
    # the pr-watch pass still ran because it uses the user's gh login.
    assert "no GitHub client configured" in summary["errors"]


def test_only_read_only_gh_verbs_are_used(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=True)
    gh = one_pr()
    run_pass(ctx, gh, legacy_missing)
    swap(gh, "pr_merged.json", inline="")
    run_pass(ctx, gh, legacy_missing)

    assert gh.args
    for args in gh.args:
        assert args[0] in ("search", "pr", "api"), args
        assert "-X" not in args and "--method" not in args
        assert not any(token in ("merge", "close", "comment", "review", "label", "edit") for token in args)
        if args[0] == "search":
            assert args[1] == "prs"
        if args[0] == "pr":
            assert args[1] == "view"
        if args[0] == "api":
            assert "GET" not in args
            assert args[1].startswith("repos/")
            assert "/pulls/" in args[1]


# --------------------------------------------------------------------------
# transport retries
# --------------------------------------------------------------------------
# 2026-11-06 06:16: one `gh pr view` died with a TLS handshake timeout and the
# pass alerted #logs on streak 1 even though the next tick was clean. A
# transport-class failure is retried once before it counts as a real failure;
# auth/404 answers are not retried because a second call cannot fix them.
TLS_BLIP = 'Post "https://api.github.com/graphql": net/http: TLS handshake timeout'


def scripted_client(results, **kwargs):
    """A GhCli whose runner replays *results* (a CompletedProcess or Exception)."""
    seen: list[list[str]] = []
    sleeps: list[float] = []

    def runner(argv):
        seen.append(list(argv))
        item = results[len(seen) - 1]
        if isinstance(item, BaseException):
            raise item
        return item

    client = prwatch.GhCli(binary="gh", runner=runner, sleep=sleeps.append, **kwargs)
    return client, seen, sleeps


def test_transient_transport_failure_is_retried_once_then_succeeds():
    payload = {"state": "OPEN"}
    client, seen, sleeps = scripted_client(
        [proc(["gh"], 1, "", TLS_BLIP), proc(["gh"], 0, json.dumps(payload), "")],
        retry_delay=2.0,
    )

    assert client.pr_view(REPO, NUMBER) == payload
    assert len(seen) == 2
    assert sleeps == [2.0]
    # the retry must re-issue the identical read-only call
    assert seen[0] == seen[1]
    assert seen[1][1:3] == ["pr", "view"]


def test_two_transport_failures_raise_only_after_the_second_attempt():
    client, seen, sleeps = scripted_client([proc(["gh"], 1, "", TLS_BLIP)] * 2)

    with pytest.raises(prwatch.GhCliError) as excinfo:
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 2
    assert sleeps == [prwatch.RETRY_DELAY_SECONDS]
    assert "TLS handshake timeout" in str(excinfo.value)


def test_auth_failure_is_not_retried():
    client, seen, _ = scripted_client([proc(["gh"], 1, "", "gh: authentication failed")])

    with pytest.raises(prwatch.GhCliError):
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 1


AUTH_BLIP = (
    "HTTP 401: Requires authentication (https://api.github.com/graphql) "
    "Try authenticating with: gh auth login -h github.com"
)


def test_keyring_auth_blip_is_retried_once_with_token_fallback(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "tok-from-env")
    payload = {"state": "OPEN"}
    client, seen, sleeps = scripted_client(
        [proc(["gh"], 1, "", AUTH_BLIP), proc(["gh"], 0, json.dumps(payload), "")]
    )

    assert client.pr_view(REPO, NUMBER) == payload
    assert len(seen) == 2
    assert sleeps == [prwatch.AUTH_RETRY_DELAY_SECONDS]
    assert client._token_env["GH_TOKEN"] == "tok-from-env"


def test_revoked_token_still_raises_after_one_retry(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "tok")
    client, seen, _ = scripted_client([proc(["gh"], 1, "", AUTH_BLIP)] * 2)

    with pytest.raises(prwatch.GhCliError) as excinfo:
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 2
    assert "Requires authentication" in str(excinfo.value)


def test_fallback_token_reads_env_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text("FOO=1\nGITHUB_TOKEN=abc123\n")
    assert prwatch.fallback_gh_token(env={}, env_file=f) == "abc123"
    assert prwatch.fallback_gh_token(env={"GH_TOKEN": "x"}, env_file=f) == "x"


def test_not_found_is_not_retried():
    client, seen, _ = scripted_client(
        [proc(["gh"], 1, "", "could not resolve to a PullRequest")]
    )

    with pytest.raises(prwatch.GhCliError):
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 1


def test_a_subprocess_timeout_is_retried_once():
    payload = {"state": "OPEN"}
    client, seen, sleeps = scripted_client(
        [
            subprocess.TimeoutExpired(["gh"], 60),
            proc(["gh"], 0, json.dumps(payload), ""),
        ]
    )

    assert client.pr_view(REPO, NUMBER) == payload
    assert len(seen) == 2
    assert sleeps == [prwatch.RETRY_DELAY_SECONDS]


def test_repeated_timeouts_raise_a_gh_cli_error():
    client, seen, _ = scripted_client([subprocess.TimeoutExpired(["gh"], 60)] * 2)

    with pytest.raises(prwatch.GhCliError) as excinfo:
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 2
    assert "timed out" in str(excinfo.value).lower()


def test_attempts_of_one_disables_the_retry():
    client, seen, _ = scripted_client([proc(["gh"], 1, "", TLS_BLIP)], attempts=1)

    with pytest.raises(prwatch.GhCliError):
        client.pr_view(REPO, NUMBER)

    assert len(seen) == 1


def test_transient_markers_are_transport_class_only():
    for text in (
        TLS_BLIP,
        "dial tcp 140.82.113.6:443: i/o timeout",
        "read tcp: connection reset by peer",
        "unexpected EOF",
        "dial tcp: lookup api.github.com: no such host",
        "HTTP 503: Service Unavailable",
    ):
        assert prwatch.is_transient_gh_failure(text), text
    for text in (
        "gh: authentication failed",
        "HTTP 401: Bad credentials",
        "could not resolve to a PullRequest",
        "API rate limit exceeded for user ID 1",
        "",
    ):
        assert not prwatch.is_transient_gh_failure(text), text


class BlipOnceGh(FakeGh):
    """FakeGh whose first `pr view` fails the way the 06:16 run did."""

    def __init__(self, **kwargs):
        self.blip_seen = False
        super().__init__(**kwargs)

    def _respond(self, argv):
        if argv[1:3] == ["pr", "view"] and not self.blip_seen:
            self.blip_seen = True
            self.calls.append(list(argv))
            return proc(argv, 1, "", TLS_BLIP)
        return super()._respond(argv)


def test_a_transport_blip_does_not_page_logs(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = BlipOnceGh(
        search=[{"repository": {"nameWithOwner": REPO}, "number": NUMBER}],
        prs={(REPO, NUMBER): fx("pr_open_green.json")},
        inline={(REPO, NUMBER): fx("inline_comments.json")},
    )

    out = run_pass(ctx, gh, legacy_missing)

    assert gh.blip_seen is True
    assert out["error_count"] == 0
    assert out["errors"] == []
    assert out["fail_streak"] == 0
    assert out["alerted"] is False
    assert capsys.readouterr().out == ""


def test_missing_gh_binary_is_reported_not_raised(make_ctx, legacy_missing, monkeypatch):
    """A host without gh must surface a named check failure, not a crash."""
    ctx = make_ctx(dry_run=False)

    def _boom(*_a, **_kw):
        raise prwatch.GhNotFound("gh CLI not found (PATH, ~/.local/bin)")

    monkeypatch.setattr(prwatch, "GhCli", _boom)
    out = prwatch.run(ctx, gh=None, legacy_path=legacy_missing)

    assert out["error_count"] == 1
    assert out["errors"][0].startswith("gh: ")
    assert "gh CLI not found" in out["errors"][0]
    assert out["fail_streak"] == 1
    assert out["alerted"] is True
    assert out["notified"] == ["logs"]
    assert read_state(ctx)["fail_streak"] == 1


# --------------------------------------------------------------------------
# transport-only failures wait one more pass before paging
# --------------------------------------------------------------------------
# 2026-11-08 02:31: a TLS handshake timeout outlasted the in-call retry (two
# attempts 2s apart, ~22s of dead wire) and paged #logs on streak 1; the 02:46
# pass was clean. A pass whose every error is transport-class now pages only
# once the streak reaches 2 (~30 min of sustained failure). Auth, 404, rate
# limit and a missing binary still page on the first failure.
def _quiet(gh):
    gh._sleep = lambda _s: None
    return gh


def _tls_down_gh():
    gh = _quiet(FakeGh(search=[]))
    gh.fail_matching("search prs", TLS_BLIP)
    return gh


def test_transport_only_failure_waits_for_streak_two(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = _tls_down_gh()

    seen = {}
    for _ in range(5):
        out = run_pass(ctx, gh, legacy_missing)
        seen[out["fail_streak"]] = (out["alerted"], capsys.readouterr().out)

    assert seen[1] == (False, "")
    assert seen[2][0] is True
    assert "streak 2" in seen[2][1]
    assert "TLS handshake timeout" in seen[2][1]
    assert seen[3] == (False, "")
    assert seen[4][0] is True
    assert seen[5] == (False, "")


def test_single_transport_blip_past_retry_never_pages(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    first = run_pass(ctx, _tls_down_gh(), legacy_missing)
    assert first["error_count"] == 1
    assert first["fail_streak"] == 1
    assert first["alerted"] is False

    healthy = _quiet(FakeGh(search=[]))
    second = run_pass(ctx, healthy, legacy_missing)
    assert second["fail_streak"] == 0
    assert second["alerted"] is False
    assert capsys.readouterr().out == ""
    assert read_state(ctx)["streak_alerted"] is False


def test_subprocess_timeout_counts_as_transport(make_ctx, legacy_missing):
    ctx = make_ctx(dry_run=False)
    gh = _quiet(FakeGh(search=[]))

    def _hang(argv):
        raise subprocess.TimeoutExpired(argv, 60)

    gh._runner = _hang
    out = run_pass(ctx, gh, legacy_missing)
    assert out["error_count"] == 1
    assert "timed out" in out["errors"][0]
    assert out["alerted"] is False


def test_real_error_mixed_with_transport_pages_on_streak_one(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    gh = _quiet(
        FakeGh(
            search=[{"repository": {"nameWithOwner": REPO}, "number": NUMBER}],
            prs={(REPO, NUMBER): fx("pr_open_green.json")},
            inline={(REPO, NUMBER): fx("inline_comments.json")},
        )
    )
    baseline = run_pass(ctx, gh, legacy_missing)  # tracks the PR, streak 0
    assert baseline["tracked"] == 1 and baseline["fail_streak"] == 0

    gh.fail_matching("search prs", TLS_BLIP)
    gh.fail_matching("pr view", "HTTP 401: Bad credentials")

    out = run_pass(ctx, gh, legacy_missing)
    assert out["error_count"] == 2
    assert out["fail_streak"] == 1
    assert out["alerted"] is True
    assert "Bad credentials" in capsys.readouterr().out


def test_transport_streak_turning_into_auth_pages_once(make_ctx, legacy_missing, capsys):
    ctx = make_ctx(dry_run=False)
    first = run_pass(ctx, _tls_down_gh(), legacy_missing)
    assert first["alerted"] is False

    broken = _quiet(FakeGh(search=[]))
    broken.fail_matching("search prs", "gh: authentication failed")
    second = run_pass(ctx, broken, legacy_missing)
    assert second["fail_streak"] == 2
    assert second["alerted"] is True
    capsys.readouterr()

    third = run_pass(ctx, broken, legacy_missing)
    assert third["fail_streak"] == 3
    assert third["alerted"] is False


def test_streak_alerted_flag_defaults_from_legacy_state(make_ctx, legacy_missing):
    """A streak already running under the old rule was paged at streak 1."""
    ctx = make_ctx(dry_run=False)
    run_pass(ctx, _tls_down_gh(), legacy_missing)
    state = read_state(ctx)
    state.pop("streak_alerted", None)
    state["fail_streak"] = 1
    prwatch.save_state(Path(ctx.config.state_dir) / prwatch.STATE_FILENAME, state)

    out = run_pass(ctx, _tls_down_gh(), legacy_missing)
    assert out["fail_streak"] == 2
    assert out["alerted"] is False
