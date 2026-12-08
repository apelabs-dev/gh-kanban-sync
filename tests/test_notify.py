from __future__ import annotations

import json
import subprocess

import pytest

import gh_kanban_sync.notify as notify_module
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.notify import NotifyError, notify


def make_ctx(tmp_path, config_path, *, dry_run):
    config = with_overrides(
        load_config(config_path), dry_run=dry_run, state_dir=tmp_path / "state"
    )
    return build_context(config)


def test_stdout_path_prints_and_returns_line(tmp_path, config_path, capsys):
    ctx = make_ctx(tmp_path, config_path, dry_run=False)
    try:
        result = notify(ctx, "dev", "hello world")
    finally:
        ctx.close()

    out = capsys.readouterr().out
    assert out.strip() == "[#dev] hello world"
    assert result == "[#dev] hello world"
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


def test_stdout_path_dry_run_records_and_prints_nothing(
    tmp_path, config_path, capsys
):
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        result = notify(ctx, "dev", "dry ping", repo="sur9e")
    finally:
        ctx.close()

    assert capsys.readouterr().out == ""
    assert result == "[#dev] dry ping"

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["op"] == "discord.send"
    assert lines[0]["payload"]["mode"] == "stdout"
    assert lines[0]["payload"]["target"] == "discord:#dev"
    assert lines[0]["payload"]["text"] == "dry ping"
    assert lines[0]["repo"] == "sur9e"


@pytest.mark.parametrize("dry_run", [True, False])
def test_empty_text_prints_nothing(tmp_path, config_path, capsys, dry_run):
    ctx = make_ctx(tmp_path, config_path, dry_run=dry_run)
    try:
        result = notify(ctx, "dev", "")
    finally:
        ctx.close()
    assert result is None
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "state" / "dry-run.jsonl").exists()
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


def test_direct_dry_run_logs_and_does_not_send(
    tmp_path, config_path, monkeypatch
):
    def boom(*args, **kwargs):
        raise AssertionError("subprocess in dry-run")

    monkeypatch.setattr(notify_module.subprocess, "run", boom)
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        notify(ctx, "dev", "direct ping", direct=True)
    finally:
        ctx.close()

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["op"] == "discord.send"
    assert lines[0]["payload"]["target"] == "discord:#dev"


def test_direct_live_uses_hermes_send_argv(tmp_path, config_path, monkeypatch):
    recorded = {}

    def fake_run(argv, **kwargs):
        recorded["argv"] = argv
        recorded["input"] = kwargs.get("input")
        recorded["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(notify_module.subprocess, "run", fake_run)
    home = tmp_path / "profile-home"
    home.mkdir()
    (home / "channel_directory.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    ctx = make_ctx(tmp_path, config_path, dry_run=False)
    try:
        notify(ctx, "dev", "direct ping", direct=True)
    finally:
        ctx.close()

    assert recorded["argv"] == [
        "hermes",
        "send",
        "-t",
        "discord:#dev",
        "-f",
        "-",
    ]
    assert recorded["input"] == "direct ping"
    assert recorded["env"]["HERMES_HOME"] == str(home)
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in recorded["env"]
    actions = (tmp_path / "state" / "sync-actions.jsonl").read_text().splitlines()
    assert len(actions) == 1
    assert json.loads(actions[0])["executed"] is True


def test_unknown_kind_raises(tmp_path, config_path):
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        with pytest.raises(NotifyError):
            notify(ctx, "nope", "x")
    finally:
        ctx.close()


def test_stdout_marker_is_stripped_before_the_single_prefix(
    tmp_path, config_path, capsys
):
    ctx = make_ctx(tmp_path, config_path, dry_run=False)
    try:
        notify(ctx, "dev", "[#dev] hello world")
    finally:
        ctx.close()

    out = capsys.readouterr().out
    assert out == "[#dev] hello world\n"
    assert out.count("[#dev]") == 1


def test_direct_marker_is_stripped_from_the_recorded_payload(
    tmp_path, config_path
):
    ctx = make_ctx(tmp_path, config_path, dry_run=True)
    try:
        notify(ctx, "dev", "[#dev] line one\nline two" + "x" * 400, direct=True)
    finally:
        ctx.close()

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["payload"]["text"] == "line one\nline two" + "x" * 400


def _profile_ctx(tmp_path, config_path, monkeypatch, *, dry_run=False):
    main = tmp_path / "main"
    profile = main / "profiles" / "reviewer"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    return make_ctx(tmp_path, config_path, dry_run=dry_run), main, profile


def _warning_events(state_dir):
    from pathlib import Path

    path = Path(state_dir) / "sync.log"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_direct_falls_back_to_the_main_home_channel_directory(
    tmp_path, config_path, monkeypatch
):
    ctx, main, profile = _profile_ctx(tmp_path, config_path, monkeypatch)
    (main / "channel_directory.json").write_text("{}", encoding="utf-8")
    recorded = []

    def fake_run(argv, **kwargs):
        recorded.append({"argv": argv, "env": kwargs.get("env")})
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(notify_module.subprocess, "run", fake_run)
    try:
        notify(ctx, "dev", "fallback ping", direct=True)
        notify(ctx, "dev", "fallback ping again", direct=True)
    finally:
        ctx.close()

    assert len(recorded) == 2
    for call in recorded:
        assert call["env"]["HERMES_HOME"] == str(main)
        assert call["env"]["HERMES_KANBAN_HOME"] == str(main)

    fallback = [
        event
        for event in _warning_events(tmp_path / "state")
        if event.get("event") == "notify.channel_directory_fallback"
    ]
    assert len(fallback) == 1
    assert str(profile) in fallback[0]["msg"]
    assert str(main) in fallback[0]["msg"]


def test_direct_without_any_channel_directory_names_every_path(
    tmp_path, config_path, monkeypatch
):
    ctx, main, profile = _profile_ctx(tmp_path, config_path, monkeypatch)

    def boom(*args, **kwargs):
        raise AssertionError("subprocess must not run")

    monkeypatch.setattr(notify_module.subprocess, "run", boom)
    try:
        with pytest.raises(NotifyError) as excinfo:
            notify(ctx, "dev", "nowhere ping", direct=True)
    finally:
        ctx.close()

    message = str(excinfo.value)
    assert "channel_directory.json" in message
    assert "Could not resolve" not in message
    for candidate in notify_module.channel_directory_homes(ctx.config):
        assert str(candidate / "channel_directory.json") in message
    assert str(profile) in message
    assert str(main) in message


def test_direct_keeps_the_profile_home_when_it_has_a_channel_directory(
    tmp_path, config_path, monkeypatch
):
    ctx, main, profile = _profile_ctx(tmp_path, config_path, monkeypatch)
    (profile / "channel_directory.json").write_text("{}", encoding="utf-8")
    recorded = {}

    def fake_run(argv, **kwargs):
        recorded["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(notify_module.subprocess, "run", fake_run)
    try:
        notify(ctx, "dev", "local ping", direct=True)
    finally:
        ctx.close()

    assert recorded["env"]["HERMES_HOME"] == str(profile)
    assert [
        event
        for event in _warning_events(tmp_path / "state")
        if event.get("event") == "notify.channel_directory_fallback"
    ] == []


def test_ping_review_reports_a_notify_failure_as_json(
    tmp_path, config_path, monkeypatch, capsys
):
    from gh_kanban_sync import prs
    from tests.fakes import RecorderRunner
    from tests.test_prs import _ping_args, make_ctx as make_prs_ctx

    def notify_fn(ctx, kind, text, *, direct=False, repo=None):
        raise NotifyError(
            "cannot resolve the Discord channel directory: "
            "channel_directory.json not found"
        )

    ctx = make_prs_ctx(
        tmp_path,
        load_config(config_path),
        RecorderRunner(),
        notify_fn=notify_fn,
    )
    monkeypatch.setattr(prs, "build_context", lambda config: ctx)

    rc = prs.run_ping_review(
        _ping_args(
            config=str(config_path),
            title="Add sync engine",
            url="https://example.test/example-org/sur9e/pull/44",
            json=True,
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert rc == 3
    assert payload["delivered"] is False
    assert payload["target"] == "#dev"
    assert "channel_directory.json" in payload["error"]
