"""The registered ``hermes gh-sync`` handler dispatches into the CLI."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from gh_kanban_sync import cli, plugin


class RecordingCtx:
    def __init__(self) -> None:
        self.cli_commands = []

    def register_cli_command(self, name, help=None, setup_fn=None, handler_fn=None,
                             description=""):
        self.cli_commands.append(
            {"name": name, "setup_fn": setup_fn, "handler_fn": handler_fn}
        )


def registered_handlers():
    ctx = RecordingCtx()
    plugin.register(ctx)
    entry = ctx.cli_commands[0]
    return entry["setup_fn"], entry["handler_fn"]


def parse_remainder(setup_fn, argv):
    parser = argparse.ArgumentParser(prog="gh-sync")
    setup_fn(parser)
    return parser.parse_args(argv)


def test_setup_fn_collects_every_argument_verbatim():
    setup_fn, _ = registered_handlers()
    args = parse_remainder(setup_fn, ["status", "--json", "--config", "x.yaml"])
    assert args.args == ["status", "--json", "--config", "x.yaml"]


def test_handler_dispatches_argv_and_returns_cli_rc(monkeypatch):
    _, handler_fn = registered_handlers()
    seen = []

    def fake_main(argv):
        seen.append(argv)
        return 7

    monkeypatch.setattr(cli, "main", fake_main)

    rc = handler_fn(SimpleNamespace(args=["events"]))

    assert rc == 7
    assert seen == [["events"]]


def test_handler_real_status_json_run(tmp_path, config_path, capsys):
    _, handler_fn = registered_handlers()

    rc = handler_fn(
        SimpleNamespace(
            args=[
                "status",
                "--json",
                "--config",
                str(config_path),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["org"] == "example-org"
    assert payload["boards"]["sur9e"] == "sur9e"
    assert payload["dry_run"] is True
    assert payload["reviews"] == (
        "reviews: check_run=on standby=off coalesce=600s commands=on"
    )
    assert payload["checks"] == (
        "checks: unavailable (no GitHub App configured)"
    )
    assert payload["kanban"].startswith("kanban: profile=")
    assert payload["kanban_home"] == {
        "source": "profile",
        "path": payload["kanban"].split("=", 1)[1],
    }


def test_handler_real_status_plain_prints_reviews_before_checks(
    tmp_path, config_path, capsys
):
    _, handler_fn = registered_handlers()

    rc = handler_fn(
        SimpleNamespace(
            args=[
                "status",
                "--config",
                str(config_path),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )
    )
    out = capsys.readouterr().out
    lines = out.splitlines()

    assert rc == 0
    reviews_line = "reviews: check_run=on standby=off coalesce=600s commands=on"
    checks_line = "checks: unavailable (no GitHub App configured)"
    assert reviews_line in lines
    assert checks_line in lines
    assert lines.index(reviews_line) == lines.index(checks_line) - 1
    kanban_lines = [line for line in lines if line.startswith("kanban: ")]
    assert len(kanban_lines) == 1
    assert lines.index(kanban_lines[0]) == lines.index(reviews_line) - 1


def test_handler_status_line_is_generated_from_config(tmp_path, capsys):
    path = tmp_path / "reviews-off.yaml"
    path.write_text(
        "org: example-org\n"
        "reviews:\n"
        "  check_run: false\n"
        "  standby_comment: true\n"
        "  commands: false\n"
        "  coalesce_seconds: 15\n",
        encoding="utf-8",
    )
    _, handler_fn = registered_handlers()

    rc = handler_fn(
        SimpleNamespace(
            args=[
                "status",
                "--config",
                str(path),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert (
        "reviews: check_run=off standby=on coalesce=15s commands=off"
        in out.splitlines()
    )


def test_handler_status_plain_prints_the_shared_kanban_line(
    tmp_path, monkeypatch, make_hermes_home, capsys
):
    home = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(home))
    shared = tmp_path / "shared"
    path = tmp_path / "shared.yaml"
    path.write_text(
        "org: example-org\nkanban:\n  shared_home: %s\n" % shared,
        encoding="utf-8",
    )
    _, handler_fn = registered_handlers()

    rc = handler_fn(
        SimpleNamespace(
            args=[
                "status",
                "--config",
                str(path),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )
    )
    lines = capsys.readouterr().out.splitlines()

    assert rc == 0
    assert "kanban: shared=%s" % shared in lines


def test_handler_real_events_run(capsys):
    _, handler_fn = registered_handlers()

    rc = handler_fn(SimpleNamespace(args=["events"]))

    assert rc == 0
    # No feature module may print an error; the command either lists handlers
    # or reports that none are registered.
    out = capsys.readouterr().out
    assert out.strip()


def test_empty_argv_prints_usage_and_returns_two(capsys):
    _, handler_fn = registered_handlers()

    rc = handler_fn(SimpleNamespace(args=[]))
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out == ""
    assert "usage: hermes gh-sync" in captured.err


def test_handler_never_raises_on_bad_subcommand(capsys):
    _, handler_fn = registered_handlers()

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["definitely-not-a-command"])
    assert excinfo.value.code == 2

    rc = handler_fn(SimpleNamespace(args=["definitely-not-a-command"]))
    assert rc == 2


def test_handler_turns_help_systemexit_into_rc(capsys):
    _, handler_fn = registered_handlers()

    rc = handler_fn(SimpleNamespace(args=["--help"]))

    assert rc == 0
    assert "usage: gh-sync" in capsys.readouterr().out


def test_handler_answers_the_help_and_version_words(capsys):
    """`hermes` eats a bare --help/--version, so the words must work too."""
    from gh_kanban_sync import __version__

    _, handler_fn = registered_handlers()

    assert handler_fn(SimpleNamespace(args=["version"])) == 0
    assert capsys.readouterr().out.strip() == __version__

    assert handler_fn(SimpleNamespace(args=["help"])) == 0
    assert "usage: gh-sync" in capsys.readouterr().out

