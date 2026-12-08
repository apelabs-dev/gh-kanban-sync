from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

from gh_kanban_sync import reconcile
from gh_kanban_sync.gh import GitHub
from tests.fakes import FakeAuth, FakeTransport, json_response, load_fixture


def make_ctx(shipped_config, repos):
    config = replace(
        shipped_config,
        github=replace(
            shipped_config.github, app_id=1, api_url="https://api.github.com"
        ),
    )
    transport = FakeTransport([json_response(200, repos)])
    gh = GitHub(config, FakeAuth(), transport=transport, installation_id=42)
    return SimpleNamespace(
        gh=gh,
        config=config,
        logger=logging.getLogger("tests.reconcile"),
    )


def test_reconcilers_run_for_active_repos_only(shipped_config):
    repos = [load_fixture("repo_active.json"), load_fixture("repo_archived.json")]
    ctx = make_ctx(shipped_config, repos)
    called = []

    reconcile.register_reconciler("issue", lambda ctx, repo: called.append(("issue", repo)))
    reconcile.register_reconciler("pr", lambda ctx, repo: called.append(("pr", repo)))

    summary = reconcile.run_reconcile(ctx)

    assert summary["repos"] == 1
    assert summary["kinds"]["issue"] == {"calls": 1, "errors": 0}
    assert summary["kinds"]["pr"] == {"calls": 1, "errors": 0}
    assert summary["errors"] == []
    assert called == [
        ("issue", "example-org/sur9e"),
        ("pr", "example-org/sur9e"),
    ]


def test_one_bad_reconciler_does_not_stop_the_next(shipped_config):
    repos = [load_fixture("repo_active.json")]
    ctx = make_ctx(shipped_config, repos)
    called = []

    def broken(ctx, repo):
        raise RuntimeError("kaboom")

    def second(ctx, repo):
        called.append(repo)

    reconcile.register_reconciler("issue", broken)
    reconcile.register_reconciler("issue", second)

    summary = reconcile.run_reconcile(ctx)

    assert summary["kinds"]["issue"]["calls"] == 1
    assert summary["kinds"]["issue"]["errors"] == 1
    assert len(summary["errors"]) == 1
    assert "RuntimeError" in summary["errors"][0]
    assert called == ["example-org/sur9e"]


def test_partial_row_failures_become_warnings_not_errors(shipped_config):
    repos = [load_fixture("repo_active.json")]
    ctx = make_ctx(shipped_config, repos)

    reconcile.register_reconciler(
        "pr", lambda ctx, repo: {"errors": 2, "first_error": "boom"}
    )

    summary = reconcile.run_reconcile(ctx)

    assert summary["warnings"] == [
        "example-org/sur9e pr: 2 row(s) failed; first: boom"
    ]
    assert summary["errors"] == []
    assert summary["processed"] >= 1


def test_globals_reporting_error_lists_do_not_become_warnings(shipped_config):
    # pr-watch reports its failures as a LIST under "errors" and alerts on
    # them itself; the warning line is only for reconcilers that report a row
    # COUNT. A list must never reach the cron's warning printer.
    repos = [load_fixture("repo_active.json")]
    ctx = make_ctx(shipped_config, repos)

    reconcile.register_global_reconciler(
        lambda ctx: {"events": 0, "errors": ["gh: boom"], "error_count": 1}
    )

    summary = reconcile.run_reconcile(ctx)

    assert summary["warnings"] == []
    assert summary["processed"] >= 1


def test_one_bad_repo_does_not_lose_the_next_repos_work(shipped_config):
    repos = [
        {
            "id": 101,
            "name": "sur9e",
            "full_name": "example-org/sur9e",
            "archived": False,
            "disabled": False,
        },
        {
            "id": 103,
            "name": "hermes-finance",
            "full_name": "example-org/hermes-finance",
            "archived": False,
            "disabled": False,
        },
    ]
    ctx = make_ctx(shipped_config, repos)
    completed = []

    def reconciler(ctx, repo):
        if repo == "example-org/sur9e":
            raise RuntimeError("kaboom")
        completed.append(repo)
        return {"errors": 0, "first_error": None}

    reconcile.register_reconciler("pr", reconciler)

    summary = reconcile.run_reconcile(ctx)

    assert completed == ["example-org/hermes-finance"]
    assert summary["kinds"]["pr"]["calls"] >= 1
    assert summary["processed"] >= 1
    assert len(summary["errors"]) == 1


def test_zero_reconcilers_still_lists_repos(shipped_config):
    repos = [load_fixture("repo_active.json")]
    ctx = make_ctx(shipped_config, repos)

    summary = reconcile.run_reconcile(ctx)

    assert summary["repos"] == 1
    assert summary["kinds"] == {}
    assert summary["errors"] == []


def test_no_github_client_returns_error():
    ctx = SimpleNamespace(gh=None, config=None, logger=logging.getLogger("x"))
    summary = reconcile.run_reconcile(ctx)
    assert summary["repos"] == 0
    assert summary["errors"]


def test_register_reconciler_validates_kind():
    import pytest

    with pytest.raises(ValueError):
        reconcile.register_reconciler("commit", lambda ctx, repo: None)


def test_reconcile_promotion_survives_a_failing_triage_comment(
    tmp_path, shipped_config
):
    from gh_kanban_sync import issues
    from gh_kanban_sync.config import with_overrides
    from gh_kanban_sync.context import build_context
    from tests.fakes import StatefulKanbanRunner

    note = (
        "Repro steps:\n1. Run the sync.\n\n"
        "Likely files: src/x.py:12\n\n"
        "Severity: low — minor.\n\n"
        "Possible duplicates: none found."
    )
    runner = StatefulKanbanRunner()
    runner.seed("t_issue_12", status="triage", title="[sur9e#12] live")
    runner.seed(
        "t_triager_done", status="done", title="triage sur9e#12", body=""
    )
    runner.seed_comment("t_issue_12", note)

    config = with_overrides(
        replace(
            shipped_config,
            github=replace(
                shipped_config.github,
                app_id=1,
                api_url="https://api.github.com",
            ),
        ),
        dry_run=False,
        state_dir=tmp_path / "state",
    )
    ctx = build_context(config, runner=runner)
    ctx.state.set_card(
        "sur9e", "issue", 12, "t_issue_12", "sur9e", status="open"
    )
    ctx.state.meta_set("triage_card:sur9e#12", "t_triager_done")
    ctx.state.meta_set("labels:sur9e#12", '["type:bug"]')
    issue = {
        "number": 12,
        "title": "Crash on sync",
        "body": "Steps...",
        "state": "open",
        "updated_at": "2026-11-03T10:00:00Z",
        "user": {"login": "octocat"},
        "labels": [{"name": "type:bug"}],
        "html_url": "https://github.com/example-org/sur9e/issues/12",
    }
    transport = FakeTransport(
        [
            json_response(200, [load_fixture("repo_active.json")]),
            json_response(200, [issue]),
            json_response(200, issue),
            json_response(200, []),
            json_response(403, {}),
        ]
    )
    gh = GitHub(config, FakeAuth(), transport=transport, installation_id=42)
    gh.bind_context(ctx)
    ctx.gh = gh
    try:
        issues.register_handlers()
        summary = reconcile.run_reconcile(ctx)
        status = runner.tasks["t_issue_12"]["status"]
    finally:
        ctx.close()

    assert summary["errors"] == []
    assert summary["kinds"]["issue"] == {"calls": 1, "errors": 0}
    assert status == "ready"
