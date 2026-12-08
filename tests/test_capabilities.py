from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from gh_kanban_sync.capabilities import (
    Capabilities,
    detect,
    note_missing,
    probe_kanban_verbs,
    router_env,
)
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from tests.fakes import RecorderRunner


def _usage(verbs: str) -> str:
    return (
        "usage: hermes kanban [-h] [--board <slug>]\n"
        "                     {%s} ...\n"
        "\n"
        "Durable SQLite-backed task board shared across Hermes profiles.\n"
        % verbs
    )


REALISH_USAGE = _usage(
    "init,boards,create,swarm,list,ls,show,assign,set-model,reclaim,"
    "reassign,diagnostics,diag,link,unlink,link-ref,unlink-ref,claim,"
    "comment,complete,edit,block,schedule,unblock,request-review,"
    "request-changes,reopen-review,promote,reopen,archive,tail,dispatch"
)

STOCK_USAGE = _usage(
    "init,boards,create,swarm,list,ls,show,assign,link,unlink,claim,"
    "comment,complete,edit,block,schedule,unblock,reopen-review,"
    "promote,archive,tail,dispatch"
)


class CountingRunner:
    def __init__(self, response=(0, "", "")):
        self.response = response
        self.calls = []

    def __call__(self, argv, env, timeout=None):
        self.calls.append({"argv": list(argv), "env": dict(env)})
        if callable(self.response):
            return self.response(argv, env)
        rc, stdout, stderr = self.response
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def _adapter(tmp_path, runner):
    return SimpleNamespace(
        home=tmp_path / "home", env={}, runner=runner
    )


def test_probe_parses_the_wrapped_real_usage(tmp_path):
    runner = CountingRunner((0, REALISH_USAGE, ""))
    adapter = _adapter(tmp_path, runner)

    verbs = probe_kanban_verbs(adapter)
    assert {"create", "show", "reopen", "link-ref"} <= verbs
    assert runner.calls[0]["argv"] == ["hermes", "kanban", "--help"]
    assert runner.calls[0]["env"]["HERMES_HOME"] == str(tmp_path / "home")

    caps = detect(adapter)
    assert caps.reopen is True
    assert caps.link_ref is True
    assert caps.reclaim is True
    assert caps.source == "probe"
    assert caps.missing() == ()


def test_stock_hermes_without_the_primitives(tmp_path):
    runner = CountingRunner((0, STOCK_USAGE, ""))
    caps = detect(_adapter(tmp_path, runner))

    assert caps.reopen is False
    assert caps.link_ref is False
    assert caps.reclaim is False
    assert caps.missing() == ("reopen", "link-ref", "reclaim")


@pytest.mark.parametrize(
    "response",
    [
        (1, REALISH_USAGE, "boom"),
        (0, "this is not a usage block", ""),
    ],
)
def test_probe_failure_is_an_empty_fallback(tmp_path, response):
    caps = detect(_adapter(tmp_path, CountingRunner(response)))
    assert caps.reopen is False
    assert caps.link_ref is False


def test_probe_exception_is_swallowed(tmp_path):
    def boom(argv, env):
        raise RuntimeError("hermes exploded")

    caps = detect(_adapter(tmp_path, CountingRunner(boom)))
    assert caps.reopen is False
    assert caps.link_ref is False


def test_env_override_wins(tmp_path):
    runner = CountingRunner((0, REALISH_USAGE, ""))
    adapter = _adapter(tmp_path, runner)

    none = detect(adapter, env={"GH_SYNC_CAPABILITIES": "none"})
    assert none == Capabilities(reopen=False, link_ref=False, source="env")
    assert none.reclaim is False

    reopen = detect(adapter, env={"GH_SYNC_CAPABILITIES": "reopen"})
    assert reopen.reopen is True
    assert reopen.link_ref is False
    assert reopen.reclaim is False
    assert reopen.source == "env"

    link_ref = detect(adapter, env={"GH_SYNC_CAPABILITIES": "link-ref"})
    assert link_ref.reopen is False
    assert link_ref.link_ref is True
    assert link_ref.reclaim is False

    reclaim = detect(adapter, env={"GH_SYNC_CAPABILITIES": "reclaim"})
    assert reclaim.reopen is False
    assert reclaim.link_ref is False
    assert reclaim.reclaim is True

    both = detect(
        adapter, env={"GH_SYNC_CAPABILITIES": "reopen, link-ref, reclaim"}
    )
    assert both.reopen is True and both.link_ref is True
    assert both.reclaim is True
    assert runner.calls == []


def test_detect_reads_reclaim_off_the_help_output(tmp_path):
    real = detect(
        _adapter(tmp_path / "real", CountingRunner((0, REALISH_USAGE, "")))
    )
    stock = detect(
        _adapter(tmp_path / "stock", CountingRunner((0, STOCK_USAGE, "")))
    )

    assert real.reclaim is True
    assert stock.reclaim is False


def test_at_most_one_probe_per_home(tmp_path):
    runner = CountingRunner((0, REALISH_USAGE, ""))
    adapter = _adapter(tmp_path, runner)

    first = detect(adapter, env={})
    second = detect(adapter, env={})

    assert first == second
    assert len(runner.calls) == 1


def test_note_missing_is_one_time_and_records_a_discord_send(
    tmp_path, config_path
):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    ctx = build_context(config, runner=RecorderRunner())
    try:
        note_missing(ctx, "reopen", "a comment-only breadcrumb")
        note_missing(ctx, "reopen", "a comment-only breadcrumb")
    finally:
        ctx.close()

    records = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    sends = [row for row in records if row["op"] == "discord.send"]
    assert len(sends) == 1
    assert "reopen" in sends[0]["payload"]["text"]
    assert "a comment-only breadcrumb" in sends[0]["payload"]["text"]


def _discord_sends(state_dir):
    path = state_dir / "dry-run.jsonl"
    if not path.exists():
        return []
    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [row for row in records if row["op"] == "discord.send"]


def test_caps_notes_each_missing_primitive_once(tmp_path, config_path):
    cfg = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    runner = RecorderRunner({"--help": (0, STOCK_USAGE, "")})
    ctx = build_context(cfg, runner=runner)
    try:
        caps = ctx.caps()
        assert caps.source == "probe"
        assert caps.missing() == ("reopen", "link-ref", "reclaim")

        sends = _discord_sends(tmp_path / "state")
        assert len(sends) == 2
        texts = [row["payload"]["text"] for row in sends]
        assert len([text for text in texts if "reopen" in text]) == 1
        assert len([text for text in texts if "link-ref" in text]) == 1

        ctx.caps()
        assert len(_discord_sends(tmp_path / "state")) == 2
    finally:
        ctx.close()


def test_caps_sends_no_notes_when_the_probe_is_healthy(
    tmp_path, config_path
):
    cfg = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    runner = RecorderRunner({"--help": (0, REALISH_USAGE, "")})
    ctx = build_context(cfg, runner=runner)
    try:
        caps = ctx.caps()
        assert caps.source == "probe"
        assert caps.missing() == ()
        assert _discord_sends(tmp_path / "state") == []
    finally:
        ctx.close()


def test_failed_capability_probe_sends_no_notes(tmp_path, config_path):
    cfg = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )

    def boom(argv, env):
        raise RuntimeError("hermes exploded")

    runner = RecorderRunner({"--help": boom})
    ctx = build_context(cfg, runner=runner)
    try:
        caps = ctx.caps()
        assert caps.source == "assumed"
        assert _discord_sends(tmp_path / "state") == []
    finally:
        ctx.close()


def test_router_env_reads_both_and_rejects_blanks():
    assert router_env(
        {
            "HERMES_WEBHOOK_EVENT_TYPE": "issues",
            "HERMES_WEBHOOK_DELIVERY_ID": "d-literal",
        }
    ) == ("issues", "d-literal")

    assert router_env({}) == (None, None)
    assert router_env(
        {
            "HERMES_WEBHOOK_EVENT_TYPE": "  ",
            "HERMES_WEBHOOK_DELIVERY_ID": "",
        }
    ) == (None, None)

    assert router_env(
        {
            "HERMES_WEBHOOK_EVENT_TYPE": " pull_request ",
            "HERMES_WEBHOOK_DELIVERY_ID": " x ",
        }
    ) == ("pull_request", "x")
