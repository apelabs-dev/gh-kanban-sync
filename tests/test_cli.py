from __future__ import annotations

import json
from dataclasses import replace

from gh_kanban_sync import cli, router
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.gh import GitHub
from tests.fakes import (
    FakeAuth,
    FakeTransport,
    StatefulKanbanRunner,
    json_response,
)


def fixture_path(repo_root):
    return repo_root / "tests" / "fixtures" / "issues_event.json"


def test_status_works_without_credentials(tmp_path, config_path, capsys):
    state_dir = tmp_path / "state"
    rc = cli.main(
        ["--config", str(config_path), "--state-dir", str(state_dir), "status"]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "sur9e" in out
    assert "hermes-finance" in out
    assert "schema_version: 1" in out
    assert "dry_run:        true" in out


def test_status_json(tmp_path, config_path, capsys):
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
            "status",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["schema_version"] == 1
    assert payload["boards"]["sur9e"] == "sur9e"
    assert payload["org"] == "example-org"


def test_dry_run_summary_json_aggregates(tmp_path, config_path, capsys):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lines = [
        {"ts": "2026-11-03T10:00:00Z", "op": "kanban.create", "repo": "sur9e"},
        {"ts": "2026-11-03T10:01:00Z", "op": "kanban.create", "repo": "sur9e"},
        {"ts": "2026-11-03T10:02:00Z", "op": "kanban.comment", "repo": "sur9e"},
    ]
    (state_dir / "dry-run.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
    )

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
            "--json",
            "dry-run-summary",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["total"] == 3
    assert payload["first_ts"] == "2026-11-03T10:00:00Z"
    assert payload["last_ts"] == "2026-11-03T10:02:00Z"
    assert {
        (row["repo"], row["op"], row["count"]) for row in payload["by_repo_op"]
    } == {("sur9e", "kanban.create", 2), ("sur9e", "kanban.comment", 1)}


def test_handle_exit_code_two_when_handler_raises(
    tmp_path, config_path, repo_root
):
    def broken(ctx, payload):
        raise RuntimeError("boom")

    router.register("issues", broken)
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "handle",
            "--event",
            "issues",
            "--delivery",
            "d-broken",
            "--file",
            str(fixture_path(repo_root)),
        ]
    )
    assert rc == 2


def test_handle_malformed_json_exits_two(tmp_path, config_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "handle",
            "--event",
            "issues",
            "--delivery",
            "d-bad",
            "--file",
            str(bad),
        ]
    )
    assert rc == 2
    assert "invalid JSON" in capsys.readouterr().err


def test_dry_run_flag_overrides_config(tmp_path, config_path, repo_root, monkeypatch):
    observed = {}

    def capture(ctx, payload):
        observed["dry_run"] = ctx.dry_run

    router.register("issues", capture)
    monkeypatch.setenv("GH_SYNC_DRY_RUN", "0")

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--dry-run",
            "handle",
            "--event",
            "issues",
            "--delivery",
            "d-override",
            "--file",
            str(fixture_path(repo_root)),
        ]
    )
    assert rc == 0
    assert observed["dry_run"] is True


def test_no_dry_run_flag_overrides_config(tmp_path, config_path, repo_root):
    observed = {}

    def capture(ctx, payload):
        observed["dry_run"] = ctx.dry_run

    router.register("issues", capture)
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--no-dry-run",
            "handle",
            "--event",
            "issues",
            "--delivery",
            "d-live-override",
            "--file",
            str(fixture_path(repo_root)),
        ]
    )
    assert rc == 0
    assert observed["dry_run"] is False


def test_events_lists_handlers(tmp_path, config_path, capsys):
    router.register("issues", lambda ctx, payload: None)
    rc = cli.main(["--config", str(config_path), "events", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["issues"] == ["<lambda>"]


def test_status_json_reports_the_profile_kanban_home(
    tmp_path, config_path, monkeypatch, make_hermes_home, capsys
):
    home = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(home))

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
            "status",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["kanban"] == "kanban: profile=%s" % home
    assert payload["kanban_home"] == {"source": "profile", "path": str(home)}


def test_status_json_reports_the_shared_kanban_home(
    tmp_path, monkeypatch, make_hermes_home, capsys
):
    home = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(home))
    shared = tmp_path / "shared"
    config = tmp_path / "shared.yaml"
    config.write_text(
        "org: example-org\nkanban:\n  shared_home: %s\n" % shared,
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "--config",
            str(config),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
            "status",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["kanban"] == "kanban: shared=%s" % shared
    assert payload["kanban_home"] == {"source": "shared", "path": str(shared)}


def _retriage_ctx_factory(tmp_path, config_path, monkeypatch, *, issue_state="open"):
    runner = StatefulKanbanRunner()
    runner.seed(
        "t_issue_12", status="triage", title="[sur9e#12] Crash on sync"
    )

    def build(config):
        ctx = build_context(config, runner=runner)
        ctx.state.set_card(
            "sur9e", "issue", 12, "t_issue_12", "sur9e", status="open"
        )
        ctx.state.meta_set("triage_card:sur9e#12", "t_old_triager")
        gh_config = replace(
            config,
            github=replace(
                config.github, app_id=1, api_url="https://api.github.com"
            ),
        )
        transport = FakeTransport(
            [
                json_response(
                    200,
                    {
                        "number": 12,
                        "title": "Crash on sync",
                        "state": issue_state,
                        "labels": [],
                        "html_url": "https://github.com/example-org/sur9e/issues/12",
                    },
                )
            ]
        )
        gh = GitHub(
            gh_config, FakeAuth(), transport=transport, installation_id=42
        )
        gh.bind_context(ctx)
        ctx.gh = gh
        return ctx

    monkeypatch.setattr(cli, "build_context", build)
    return runner


def test_retriage_cli_json_reports_new_triager_card(
    tmp_path, config_path, monkeypatch, capsys
):
    runner = _retriage_ctx_factory(tmp_path, config_path, monkeypatch)

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--no-dry-run",
            "--json",
            "retriage",
            "sur9e",
            "12",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["repo"] == "sur9e"
    assert payload["number"] == 12
    assert payload["generation"] == 1
    assert payload["dry_run"] is False
    assert payload["triager_card"]
    assert payload["would_create"] is False
    assert len(
        [
            call
            for call in runner.calls
            if call["command"] == "create"
            and call["argv"][call["argv"].index("create") + 1].startswith(
                "triage "
            )
        ]
    ) == 1


def test_retriage_cli_refuses_closed_issue(
    tmp_path, config_path, monkeypatch, capsys
):
    runner = _retriage_ctx_factory(
        tmp_path, config_path, monkeypatch, issue_state="closed"
    )

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--no-dry-run",
            "--json",
            "retriage",
            "sur9e",
            "12",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert "gh-sync:" in captured.err
    assert "not open" in captured.err
    assert runner.calls == []


def test_retriage_cli_dry_run_reports_plan_without_writes(
    tmp_path, config_path, monkeypatch, capsys
):
    runner = _retriage_ctx_factory(tmp_path, config_path, monkeypatch)

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
            "retriage",
            "sur9e",
            "12",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["dry_run"] is True
    assert payload["triager_card"] is None
    assert payload["would_create"] is True
    assert runner.calls == []
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


def test_post_triage_is_registered():
    parser = cli.build_parser()
    args = parser.parse_args(
        ["post-triage", "sur9e", "12", "--body-file", "note.md"]
    )
    assert args.command == "post-triage"
    assert args.repo == "sur9e"
    assert args.number == 12
    assert args.body_file == "note.md"


def test_post_triage_cli_dry_run_makes_no_writes(
    tmp_path, config_path, monkeypatch, capsys
):
    from gh_kanban_sync import triage_comment

    config = with_overrides(
        load_config(config_path),
        dry_run=True,
        state_dir=tmp_path / "state",
    )
    ctx = build_context(config, runner=StatefulKanbanRunner())
    gh_config = replace(
        config,
        github=replace(
            config.github, app_id=1, api_url="https://api.github.com"
        ),
    )
    transport = FakeTransport(
        [
            json_response(
                200,
                {
                    "number": 12,
                    "title": "Crash on sync",
                    "state": "open",
                },
            ),
            json_response(200, []),
        ]
    )
    gh = GitHub(
        gh_config, FakeAuth(), transport=transport, installation_id=42
    )
    gh.bind_context(ctx)
    ctx.gh = gh
    monkeypatch.setattr(triage_comment, "build_context", lambda config: ctx)

    body_file = tmp_path / "triage-note.md"
    body_file.write_text(
        "Repro steps:\n1. Run it.\n\nLikely files: src/x.py:12\n\n"
        "Severity: low\n\nPossible duplicates: none found.\n",
        encoding="utf-8",
    )

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--dry-run",
            "post-triage",
            "sur9e",
            "12",
            "--body-file",
            str(body_file),
        ]
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "<!-- hermes-triage -->" in out
    assert "dry-run: would POST" in out
    assert [request.method for request in transport.requests] == [
        "GET",
        "GET",
    ]
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()
