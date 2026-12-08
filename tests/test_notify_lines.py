from __future__ import annotations

import re

import pytest

from gh_kanban_sync import notify_lines, prs, review_post

REPO = "owner/repo"
PR_URL = "https://github.com/owner/repo/pull/12"
ISSUE_URL = "https://github.com/owner/repo/issues/7"


def test_review_ping_exact():
    text = notify_lines.review_ping(
        REPO,
        12,
        "Add a retry budget",
        "Changes needed",
        "env fallback works, but the ImportError catch is fail-open",
        url=PR_URL,
        card_id="t_abc123",
    )
    assert text == (
        "**owner/repo#12** · Add a retry budget\n"
        "⚠️ **Changes needed** — env fallback works, but the ImportError "
        "catch is fail-open\n"
        "- review: <https://github.com/owner/repo/pull/12>\n"
        "- card: t_abc123"
    )


def test_issue_ping_new_exact():
    text = notify_lines.issue_ping(
        REPO, 7, "E2E issue", "new", url=ISSUE_URL
    )
    assert text == (
        "**owner/repo#7** · E2E issue\n"
        "🆕 **New issue**\n"
        "<https://github.com/owner/repo/issues/7>"
    )


def test_issue_ping_triage_blocked_exact():
    text = notify_lines.issue_ping(
        REPO,
        7,
        None,
        "triage blocked",
        detail="triager t_triager_7",
        card_id="t_triager_7",
    )
    assert text == (
        "**owner/repo#7**\n"
        "🚫 **Triage blocked** — triager t_triager_7\n"
        "- card: t_triager_7"
    )


def test_issue_ping_triage_archived_exact():
    text = notify_lines.issue_ping(
        REPO,
        7,
        None,
        "triage archived",
        detail="triager t_triager_7",
        card_id="t_triager_7",
    )
    assert text == (
        "**owner/repo#7**\n"
        "🚫 **Triage archived** — triager t_triager_7\n"
        "- card: t_triager_7"
    )


def test_issue_ping_unknown_event_raises():
    with pytest.raises(ValueError):
        notify_lines.issue_ping(REPO, 7, "T", "exploded")


def test_reopen_ping_issue_exact():
    text = notify_lines.reopen_ping(REPO, 7, "E2E issue", url=ISSUE_URL)
    assert text == (
        "**owner/repo#7** · E2E issue\n"
        "👀 **Reopened**\n"
        "<https://github.com/owner/repo/issues/7>"
    )


def test_reopen_ping_pr_exact():
    text = notify_lines.reopen_ping(
        REPO,
        12,
        "Add a retry budget",
        kind="pr",
        url=PR_URL,
        card_id="t_abc123",
    )
    assert text == (
        "**owner/repo#12** · Add a retry budget\n"
        "👀 **Reopened** — review re-armed\n"
        "- card: t_abc123\n"
        "<https://github.com/owner/repo/pull/12>"
    )


def test_reopen_ping_unknown_kind_raises():
    with pytest.raises(ValueError):
        notify_lines.reopen_ping(REPO, 7, "T", kind="thread")


def test_prwatch_block_exact():
    text = notify_lines.prwatch_block(
        REPO, 12, "Add a retry budget", ["✅ merged."], PR_URL
    )
    assert text == (
        "**owner/repo#12** · Add a retry budget\n"
        "- ✅ merged.\n"
        "<https://github.com/owner/repo/pull/12>"
    )


def test_prwatch_ping_exact():
    block = notify_lines.prwatch_block(
        REPO, 12, "Add a retry budget", ["✅ merged."], PR_URL
    )
    text = notify_lines.prwatch_ping(
        {"merged": 1, "reply": 2}, [block]
    )
    assert text == (
        "🔔 **PR watch** — 1 merged, 2 new review/comment\n"
        "\n"
        "**owner/repo#12** · Add a retry budget\n"
        "- ✅ merged.\n"
        "<https://github.com/owner/repo/pull/12>"
    )


def test_prwatch_ping_status_change_when_nothing_counted():
    assert notify_lines.prwatch_ping({}, []) == (
        "🔔 **PR watch** — status change"
    )


def test_board_ask_exact():
    assert notify_lines.board_ask(REPO) == (
        "**owner/repo**\n"
        "📋 **Board ask** — new repo, no board yet"
    )


def test_board_created_exact():
    assert notify_lines.board_ask(REPO, board="default") == (
        "**owner/repo**\n"
        "📋 **Board created** — board `default`"
    )


def test_alert_exact():
    text = notify_lines.alert(
        "pr-watch check failed (streak 1)",
        ["search: gh: authentication failed"],
    )
    assert text == (
        "🔴 **pr-watch check failed (streak 1)**\n"
        "- search: gh: authentication failed"
    )


@pytest.mark.parametrize(
    "text,emoji",
    [
        (
            notify_lines.review_ping(
                REPO, 12, "T", "Ship", "ok", url=PR_URL
            ),
            "✅",
        ),
        (
            notify_lines.review_ping(
                REPO, 12, "T", "Ship with nits", "ok", url=PR_URL
            ),
            "🟡",
        ),
        (
            notify_lines.review_ping(
                REPO, 12, "T", "Blocked", "no", url=PR_URL
            ),
            "🚫",
        ),
        (notify_lines.issue_ping(REPO, 7, "T", "new", url=ISSUE_URL), "🆕"),
        (
            notify_lines.issue_ping(
                REPO, 7, None, "triage blocked", detail="triager t_1"
            ),
            "🚫",
        ),
        (notify_lines.reopen_ping(REPO, 7, "T", url=ISSUE_URL), "👀"),
        (
            notify_lines.reopen_ping(
                REPO, 12, "T", kind="pr", url=PR_URL
            ),
            "👀",
        ),
        (notify_lines.board_ask(REPO), "📋"),
        (notify_lines.board_ask(REPO, board="b"), "📋"),
        (
            notify_lines.alert("boom", "detail"),
            "🔴",
        ),
    ],
)
def test_every_renderer_stays_marker_free_and_header_free(text, emoji):
    assert emoji in text
    assert "[#" not in text
    for line in text.splitlines():
        assert not re.match(r"^\s*\|.*\|\s*$", line)
        assert not line.startswith("#")


def test_identity_lines_carry_full_repo():
    cases = [
        notify_lines.review_ping(
            REPO, 12, "T", "Ship", "ok", url=PR_URL
        ),
        notify_lines.issue_ping(REPO, 7, "T", "new", url=ISSUE_URL),
        notify_lines.issue_ping(
            REPO, 7, None, "triage blocked", detail="triager t_1"
        ),
        notify_lines.reopen_ping(REPO, 7, "T", url=ISSUE_URL),
        notify_lines.reopen_ping(
            REPO, 12, "T", kind="pr", url=PR_URL
        ),
    ]
    for text in cases:
        first = text.splitlines()[0]
        assert REPO in first
        assert re.search(r"#\d+", first)


def test_prwatch_ping_carries_full_repo_in_block():
    text = notify_lines.prwatch_ping(
        {"reply": 1},
        [notify_lines.prwatch_block(REPO, 12, "T", ["👀 x"], PR_URL)],
    )
    assert REPO in text
    assert "#12" in text


def test_guard_rejects_header_and_table_blocks():
    with pytest.raises(ValueError):
        notify_lines.prwatch_ping({}, ["ok\n## not allowed"])
    with pytest.raises(ValueError):
        notify_lines.prwatch_ping({}, ["| a | b |"])
    with pytest.raises(ValueError):
        notify_lines.prwatch_ping({}, ["[#dev] leak"])


def test_one_line_collapses_and_strips():
    assert notify_lines.one_line("a\nb\t c") == "a b c"
    assert notify_lines.one_line("[#dev] hello") == "hello"
    assert notify_lines.one_line("[#logs] - hello") == "hello"
    assert notify_lines.one_line("- hello") == "hello"
    assert notify_lines.one_line("• hello") == "hello"
    assert notify_lines.one_line("  [#anything]   hi  ") == "hi"


def test_one_line_caps_at_300_characters():
    assert len(notify_lines.one_line("x" * 400)) == 300


@pytest.mark.parametrize(
    "raw", ["changes needed", "CHANGES NEEDED", "  Changes needed "]
)
def test_verdict_normalisation_renders_canonical_label(raw):
    text = notify_lines.review_ping(REPO, 12, "T", raw, "x")
    assert text.splitlines()[1] == "⚠️ **Changes needed** — x"


def test_unknown_verdict_raises():
    with pytest.raises(ValueError):
        notify_lines.review_ping(REPO, 12, "T", "Looks fine", "x")


def test_verdict_tuple_matches_siblings():
    assert notify_lines.VERDICTS == prs.VERDICTS == review_post.VERDICTS
