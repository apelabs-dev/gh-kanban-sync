"""``gh-sync wait-security`` polls the security parent in-run (Fix 2).

The reviewer keeps running while it waits: the command reads the review card's
``security`` parents every interval and stops on finished, failed, or timeout.
It is read-only: no GitHub call, no state write, one JSON line on stdout.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from pathlib import Path

from gh_kanban_sync import cli, review_post
from gh_kanban_sync.state import State
from tests.fakes import FakeTransport, StatefulKanbanRunner
from tests.test_prs import make_ctx

REVIEW_CARD = "t_review"
SECURITY_CARD = "t_security"


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _ctx(
    tmp_path,
    shipped_config,
    *,
    security_status="running",
    review_parents=(SECURITY_CARD,),
    review_status="running",
    review_title="Review sur9e#44",
    security_assignee="security",
    security_title="Security diff review",
    record=None,
    show_responses=None,
):
    runner = StatefulKanbanRunner(show_responses=show_responses)
    runner.seed(
        REVIEW_CARD,
        status=review_status,
        assignee="reviewer",
        title=review_title,
        parents=review_parents,
    )
    if security_status is not None:
        runner.seed(
            SECURITY_CARD,
            status=security_status,
            assignee=security_assignee,
            title=security_title,
        )
    transport = FakeTransport([])
    ctx = make_ctx(tmp_path, shipped_config, runner, transport=transport)
    if record is not None:
        ctx.state.meta_set("check_run:sur9e#44", record)
    return ctx, runner, transport


def _wait(ctx, clock, **overrides):
    values = {
        "card": REVIEW_CARD,
        "timeout": 90,
        "interval": 30,
        "clock": clock,
        "sleep": clock.sleep,
    }
    values.update(overrides)
    return review_post.wait_security(ctx, "sur9e", 44, **values)


def _assert_no_writes(ctx, transport):
    assert transport.call_count == 0
    assert ctx.state.meta_items("check_run:") == []
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


def _assert_no_writes_after_close(ctx, transport):
    assert transport.call_count == 0
    store = State(Path(ctx.config.state_dir) / "state.db")
    try:
        assert store.meta_items("check_run:") == []
        assert store.meta_get("pr_verdict_sha:sur9e!44") is None
    finally:
        store.close()


def test_a_finished_security_parent_returns_immediately(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="done"
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "done"
    assert result["polls"] == 1
    assert result["waited_seconds"] == 0
    assert result["card"] == REVIEW_CARD
    assert result["security_card"] == SECURITY_CARD
    assert result["security_status"] == "done"
    assert clock.sleeps == []
    _assert_no_writes(ctx, transport)


def test_a_security_parent_that_finishes_during_the_wait_returns_done(
    tmp_path, shipped_config
):
    ctx, runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()

    def sleep(seconds):
        clock.sleep(seconds)
        runner.tasks[SECURITY_CARD]["status"] = "done"

    result = _wait(ctx, clock, sleep=sleep)

    assert result["state"] == "done"
    assert result["polls"] == 2
    assert result["waited_seconds"] == 30
    assert result["security_status"] == "done"
    _assert_no_writes(ctx, transport)


def test_a_security_parent_that_blocks_during_the_wait_exits_blocked(
    tmp_path, shipped_config
):
    ctx, runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()

    def sleep(seconds):
        clock.sleep(seconds)
        runner.tasks[SECURITY_CARD]["status"] = "blocked"

    result = _wait(ctx, clock, sleep=sleep)

    assert result["state"] == "blocked"
    assert result["polls"] == 2
    assert result["security_card"] == SECURITY_CARD
    assert result["security_status"] == "blocked"
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 3
    _assert_no_writes(ctx, transport)


def test_a_security_parent_that_never_finishes_hits_the_timeout(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "timeout"
    assert result["polls"] == 3
    assert result["waited_seconds"] == 90
    assert result["security_card"] == SECURITY_CARD
    assert result["security_status"] == "running"
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 4
    _assert_no_writes(ctx, transport)


def test_the_wait_never_sleeps_past_the_timeout_and_counts_poll_time(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()
    real_show = ctx.kanban.show

    def show(*args, **kwargs):
        clock.now += 2
        return real_show(*args, **kwargs)

    ctx.kanban.show = show
    sleeps = []

    def sleep(seconds):
        sleeps.append((clock.now, seconds))
        clock.sleep(seconds)

    result = _wait(
        ctx, clock, timeout=12, interval=30, sleep=sleep
    )

    assert result["state"] == "timeout"
    assert result["polls"] == 1
    assert result["waited_seconds"] == 12
    assert result["security_card"] == SECURITY_CARD
    assert sleeps == [(4, 8)]
    assert all(seconds <= 12 - before for before, seconds in sleeps)
    assert all(before + seconds <= 12 for before, seconds in sleeps)
    assert clock.now == 12
    _assert_no_writes(ctx, transport)


def test_an_instant_poll_wait_returns_at_the_timeout_without_extra_polls(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()

    result = _wait(ctx, clock, timeout=10, interval=5)

    assert result["state"] == "timeout"
    assert result["polls"] == 2
    assert result["waited_seconds"] <= 10
    assert clock.sleeps == [5, 5]
    _assert_no_writes(ctx, transport)


def test_an_unbound_card_without_a_record_is_unverified_in_the_wait(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        review_title="Clean up the docs",
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "unverified"
    assert result["polls"] == 0
    assert "sur9e#44" in result["detail"]
    assert clock.sleeps == []
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 2
    _assert_no_writes(ctx, transport)


def test_a_malformed_record_is_unverified_in_the_wait(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        record="{not json",
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "unverified"
    assert result["polls"] == 0
    assert "record" in result["detail"]
    assert clock.sleeps == []
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 2
    assert transport.call_count == 0


BOUND_SHA = "a1" * 20


def _null_card_record():
    return json.dumps(
        {
            "check_id": 4242,
            "sha": BOUND_SHA,
            "round_no": 1,
            "card_id": None,
            "completed": False,
        },
        sort_keys=True,
    )


def test_a_record_without_a_card_id_requires_the_card_to_name_the_pr(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        review_title="Clean up the docs",
        record=_null_card_record(),
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "unverified"
    assert result["polls"] == 0
    assert "sur9e#44" in result["detail"]
    assert clock.sleeps == []
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 2
    assert transport.call_count == 0
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None


def test_a_record_without_a_card_id_accepts_a_card_that_names_the_pr(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        review_title="Review sur9e#44",
        record=_null_card_record(),
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "done"
    assert result["polls"] == 1
    assert transport.call_count == 0
    assert ctx.state.meta_get("pr_verdict_sha:sur9e!44") is None
    assert json.loads(ctx.state.meta_get("check_run:sur9e#44")) == (
        json.loads(_null_card_record())
    )


# -- one shared deadline bounds every board read in a poll -----------------
def test_slow_parent_reads_share_one_deadline(tmp_path, shipped_config):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()
    real_show = ctx.kanban.show
    read_timeouts = []

    def show(card_id, *, board, timeout=None):
        read_timeouts.append(timeout)
        clock.now += min(200, timeout if timeout is not None else 200)
        return real_show(card_id, board=board)

    ctx.kanban.show = show

    result = _wait(ctx, clock, timeout=540, interval=30)

    assert result["state"] == "timeout"
    assert clock.now <= 545
    assert result["polls"] >= 1
    assert read_timeouts
    assert all(timeout is not None for timeout in read_timeouts)
    assert all(timeout > 0 for timeout in read_timeouts)
    assert max(read_timeouts) <= 540
    _assert_no_writes(ctx, transport)


def test_slow_multiple_parent_reads_share_one_deadline(
    tmp_path, shipped_config
):
    ctx, runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="running",
        review_parents=(SECURITY_CARD, "t_security2"),
    )
    runner.seed(
        "t_security2",
        status="running",
        assignee="security",
        title="Security second review",
    )
    clock = FakeClock()
    real_show = ctx.kanban.show
    read_timeouts = []

    def show(card_id, *, board, timeout=None):
        read_timeouts.append(timeout)
        clock.now += min(200, timeout if timeout is not None else 200)
        return real_show(card_id, board=board)

    ctx.kanban.show = show

    result = _wait(ctx, clock, timeout=540, interval=30)

    assert result["state"] == "timeout"
    assert clock.now <= 545
    assert len(read_timeouts) > 2
    assert all(timeout is not None for timeout in read_timeouts)
    assert all(timeout > 0 for timeout in read_timeouts)
    assert max(read_timeouts) <= 540
    _assert_no_writes(ctx, transport)


def test_the_cap_expires_mid_poll_without_an_extra_read(
    tmp_path, shipped_config
):
    ctx, runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="running",
        review_parents=(SECURITY_CARD, "t_security2"),
    )
    runner.seed(
        "t_security2",
        status="running",
        assignee="security",
        title="Security second review",
    )
    clock = FakeClock()
    real_show = ctx.kanban.show
    read_timeouts = []

    def show(card_id, *, board, timeout=None):
        read_timeouts.append(timeout)
        clock.now += min(60, timeout if timeout is not None else 60)
        return real_show(card_id, board=board)

    ctx.kanban.show = show

    result = _wait(ctx, clock, timeout=100, interval=30)

    assert result["state"] == "timeout"
    assert result["polls"] == 0
    assert clock.now <= 100
    assert result["waited_seconds"] <= 100
    assert read_timeouts == [100, 40]
    _assert_no_writes(ctx, transport)


def test_the_wait_clock_starts_before_setup(
    tmp_path, shipped_config, monkeypatch
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()
    real_meta_get = ctx.state.meta_get

    def meta_get(key, default=None):
        if str(key).startswith("check_run:"):
            clock.now += 5
        return real_meta_get(key, default)

    monkeypatch.setattr(ctx.state, "meta_get", meta_get)

    result = _wait(ctx, clock, timeout=10, interval=5)

    assert result["state"] == "timeout"
    assert result["polls"] == 0
    assert result["waited_seconds"] == 10
    assert result["waited_seconds"] <= 10
    assert clock.now <= 10
    assert clock.sleeps == []
    assert transport.call_count == 0


def test_a_single_read_that_uses_the_whole_budget_starts_no_further_read(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )
    clock = FakeClock()
    real_show = ctx.kanban.show
    read_timeouts = []

    def show(card_id, *, board, timeout=None):
        read_timeouts.append(timeout)
        clock.now += timeout if timeout is not None else 0
        return real_show(card_id, board=board)

    ctx.kanban.show = show

    result = _wait(ctx, clock, timeout=540, interval=30)

    assert result["state"] == "timeout"
    assert result["polls"] == 0
    assert read_timeouts == [540]
    assert clock.now == 540
    assert clock.now <= 545
    _assert_no_writes(ctx, transport)


def test_slow_initial_read_and_23_slow_parents_stay_inside_the_budget(
    tmp_path, shipped_config
):
    parent_ids = [SECURITY_CARD] + [
        "t_security_%02d" % index for index in range(2, 24)
    ]
    ctx, runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="running",
        review_parents=tuple(parent_ids),
    )
    for parent_id in parent_ids[1:]:
        runner.seed(
            parent_id,
            status="running",
            assignee="security",
            title="Security review %s" % parent_id,
        )
    clock = FakeClock()
    real_show = ctx.kanban.show
    read_starts = []
    read_timeouts = []

    def show(card_id, *, board, timeout=None):
        read_starts.append(clock.now)
        read_timeouts.append(timeout)
        clock.now += min(200, timeout if timeout is not None else 200)
        return real_show(card_id, board=board)

    ctx.kanban.show = show

    result = _wait(ctx, clock, timeout=540, interval=30)

    assert result["state"] == "timeout"
    assert result["polls"] == 0
    assert clock.now <= 545
    assert read_starts
    assert all(start < 540 for start in read_starts)
    assert all(timeout is not None and timeout > 0 for timeout in read_timeouts)
    assert len(read_timeouts) == 3
    _assert_no_writes(ctx, transport)


def test_a_wrong_owner_record_is_unverified_in_the_wait(
    tmp_path, shipped_config
):
    record = json.dumps(
        {
            "check_id": 4242,
            "sha": BOUND_SHA,
            "round_no": 1,
            "card_id": None,
            "repo": "example-org/sur9e",
            "completed": False,
        },
        sort_keys=True,
    )
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="done",
        record=record,
    )

    wrong = review_post.wait_security(
        ctx,
        "other-org/sur9e",
        44,
        card=REVIEW_CARD,
        timeout=90,
        interval=30,
        clock=FakeClock(),
        sleep=lambda seconds: None,
    )

    assert wrong["state"] == "unverified"
    assert wrong["polls"] == 0
    assert "record" in wrong["detail"]
    assert review_post.WAIT_EXIT_CODES[wrong["state"]] == 2

    clock = FakeClock()
    same = review_post.wait_security(
        ctx,
        "example-org/sur9e",
        44,
        card=REVIEW_CARD,
        timeout=90,
        interval=30,
        clock=clock,
        sleep=clock.sleep,
    )

    assert same["state"] == "done", same
    assert same["polls"] == 1
    assert transport.call_count == 0


def test_a_reassigned_security_parent_is_not_done_in_the_wait(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="running",
        security_assignee="coder",
        security_title="Security diff review of sur9e#44",
    )
    clock = FakeClock()

    result = _wait(ctx, clock, timeout=10, interval=5)

    assert result["state"] == "timeout"
    assert result["state"] != "done"
    assert result["security_card"] == SECURITY_CARD
    assert clock.sleeps == [5, 5]
    _assert_no_writes(ctx, transport)


def test_a_reassigned_security_parent_with_a_blank_title_is_unverified(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        security_status="running",
        security_assignee="coder",
        security_title="",
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "unverified"
    assert result["polls"] == 0
    assert SECURITY_CARD in result["detail"]
    assert "no title" in result["detail"]
    assert clock.sleeps == []
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 2
    _assert_no_writes(ctx, transport)


def test_no_security_parent_finishes_immediately(tmp_path, shipped_config):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status=None, review_parents=()
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "done"
    assert result["polls"] == 1
    assert result["security_card"] is None
    assert result["security_status"] is None
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 0
    _assert_no_writes(ctx, transport)


def test_an_unreadable_review_card_is_unverified_without_polling(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        show_responses={REVIEW_CARD: (1, "", "no such task t_review")},
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "unverified"
    assert result["polls"] == 0
    assert result["card"] == REVIEW_CARD
    assert "could not be read" in result["detail"]
    assert clock.sleeps == []
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 2
    _assert_no_writes(ctx, transport)


def test_an_archived_security_parent_finishes_the_wait(
    tmp_path, shipped_config
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="archived"
    )
    clock = FakeClock()

    result = _wait(ctx, clock)

    assert result["state"] == "done"
    assert result["polls"] == 1
    assert result["security_status"] == "archived"
    assert review_post.WAIT_EXIT_CODES[result["state"]] == 0
    _assert_no_writes(ctx, transport)


def _cli_wait(tmp_path, monkeypatch, config_path, ctx, *extra):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(review_post, "build_context", lambda config: ctx)
    return cli.main(
        [
            "--config",
            str(config_path),
            "wait-security",
            "sur9e",
            "44",
            "--card",
            REVIEW_CARD,
            *extra,
        ]
    )


def _single_json_line(capsys):
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert captured.err == ""
    assert len(lines) == 1
    return json.loads(lines[0])


def test_cli_prints_one_json_line_and_exits_zero_when_done(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="done"
    )

    rc = _cli_wait(tmp_path, monkeypatch, config_path, ctx)

    payload = _single_json_line(capsys)
    assert rc == 0
    assert payload["state"] == "done"
    assert payload["polls"] == 1
    _assert_no_writes_after_close(ctx, transport)


def test_cli_exits_two_with_one_json_line_for_an_unreadable_card(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx, _runner, transport = _ctx(
        tmp_path,
        shipped_config,
        show_responses={REVIEW_CARD: (1, "", "no such task t_review")},
    )

    rc = _cli_wait(tmp_path, monkeypatch, config_path, ctx)

    payload = _single_json_line(capsys)
    assert rc == 2
    assert payload["state"] == "unverified"
    assert payload["polls"] == 0
    _assert_no_writes_after_close(ctx, transport)


def test_cli_maps_a_board_read_timeout_to_exit_four(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )

    def show(*args, **kwargs):
        raise subprocess.TimeoutExpired("hermes", 1)

    ctx.kanban.show = show

    rc = _cli_wait(tmp_path, monkeypatch, config_path, ctx)

    payload = _single_json_line(capsys)
    assert rc == 4
    assert payload["state"] == "timeout"
    assert payload["polls"] == 0
    assert payload["card"] == REVIEW_CARD
    _assert_no_writes_after_close(ctx, transport)


def test_cli_keeps_a_genuine_verification_error_at_exit_two(
    tmp_path, shipped_config, config_path, monkeypatch, capsys
):
    ctx, _runner, transport = _ctx(
        tmp_path, shipped_config, security_status="running"
    )

    def show(*args, **kwargs):
        raise RuntimeError("board exploded")

    ctx.kanban.show = show

    rc = _cli_wait(tmp_path, monkeypatch, config_path, ctx)

    payload = _single_json_line(capsys)
    assert rc == 2
    assert payload["state"] == "unverified"
    assert "board exploded" in payload["detail"]
    _assert_no_writes_after_close(ctx, transport)


@pytest.mark.parametrize(
    "state, expected_rc",
    [("done", 0), ("blocked", 3), ("timeout", 4), ("unverified", 2)],
)
def test_cli_maps_every_wait_state_to_its_exit_code(
    tmp_path,
    shipped_config,
    config_path,
    monkeypatch,
    capsys,
    state,
    expected_rc,
):
    ctx, _runner, transport = _ctx(tmp_path, shipped_config, security_status="done")
    result = {
        "state": state,
        "card": REVIEW_CARD,
        "security_card": SECURITY_CARD,
        "security_status": "done",
        "polls": 1,
        "waited_seconds": 0,
    }
    monkeypatch.setattr(
        review_post, "wait_security", lambda *args, **kwargs: result
    )

    rc = _cli_wait(tmp_path, monkeypatch, config_path, ctx)

    payload = _single_json_line(capsys)
    assert rc == expected_rc
    assert payload == result
    assert transport.call_count == 0
