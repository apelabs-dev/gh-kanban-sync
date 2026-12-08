from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

from gh_kanban_sync import cli, forwarder
from gh_kanban_sync.state import State

PS_OUTPUT = """
  111 /usr/local/bin/gh webhook forward --org=example-org --url=http://localhost:8644/webhooks/gh-kanban-sync --secret x
  222 /usr/bin/something-else
  333 gh webhook forward --org=wrong-org --url=http://localhost:8644/webhooks/gh-kanban-sync
  444 /bin/bash -c echo gh webhook forward --org=example-org --url=http://localhost:8644/webhooks/gh-kanban-sync
  555 /bin/bash -lc gh webhook forward --org=example-org --url=http://localhost:8644/webhooks/gh-kanban-sync
  666 /usr/local/bin/gh webhook forward --org=example-org --url=http://localhost:8644/webhooks/wrong
"""


def _iso_ago(seconds: int) -> str:
    stamp = datetime.now(timezone.utc).timestamp() - seconds
    return (
        datetime.fromtimestamp(stamp, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def make_ctx(tmp_path, *, gh=None):
    state = State(tmp_path / "state.db")
    state.migrate()
    return SimpleNamespace(
        state=state,
        gh=gh,
        config=SimpleNamespace(org="example-org"),
        logger=logging.getLogger("tests.forwarder"),
    )


def _seed_delivery(state, age_seconds: int) -> None:
    state.mark_delivery("d1", "issues")
    state.finish_delivery("d1", "handled")
    state.conn.execute(
        "UPDATE deliveries SET received_at=? WHERE delivery_id='d1'",
        (_iso_ago(age_seconds),),
    )


def test_forwarder_pids_matches_only_genuine_org_and_url():
    pids = forwarder.forwarder_pids(
        ps_output=PS_OUTPUT, org="example-org", url=forwarder.TARGET_URL
    )
    assert pids == [111, 555]

    # Without an org/url filter every real invocation shape still counts, but
    # the ``bash -c echo ...`` lookalike never does.
    assert forwarder.forwarder_pids(ps_output=PS_OUTPUT) == [111, 333, 555, 666]
    assert forwarder.forwarder_pids(pattern="nothing-here", ps_output=PS_OUTPUT) == []


def test_wrapper_exec_argv_shape_still_matches_liveness():
    """The launch wrapper execs gh, so ps keeps the plain forwarder shape."""
    ps_output = "\n".join(
        [
            "777 /opt/homebrew/bin/gh webhook forward "
            "--org=example-org --events=issues,pull_request,repository "
            "--url=http://localhost:8644/webhooks/gh-kanban-sync --secret x",
            "888 /bin/bash /opt/homebrew/bin/gh_webhook_forward.sh --org=example-org",
        ]
    )
    pids = forwarder.forwarder_pids(
        ps_output=ps_output, org="example-org", url=forwarder.TARGET_URL
    )
    assert pids == [777]


def test_health_read_only_dead_has_no_alert_line(tmp_path):
    ctx = make_ctx(tmp_path)
    try:
        result = forwarder.health(ctx, now=1_000_000.0, ps_output="")
        stored = ctx.state.meta_get(forwarder.STATE_KEY)
    finally:
        ctx.state.close()

    assert result["alive"] is False
    assert result["pids"] == []
    assert result["last_event_at"] is None
    assert result["last_event_age_seconds"] is None
    assert result["stale"] is True
    assert result["line"] is None
    assert "repos_active" not in result
    # Read-only mode never writes the edge state.
    assert stored is None


def test_health_alive_and_fresh(tmp_path):
    ctx = make_ctx(tmp_path)
    now = datetime.now(timezone.utc).timestamp()
    try:
        ctx.state.mark_delivery("d1", "issues")
        ctx.state.finish_delivery("d1", "handled")
        result = forwarder.health(ctx, now=now, ps_output=PS_OUTPUT)
    finally:
        ctx.state.close()

    assert result["alive"] is True
    assert result["pids"] == [111, 555]
    assert result["stale"] is False
    assert result["line"] is None
    assert result["last_event_age_seconds"] < 5


def test_wrong_org_or_url_is_not_alive(tmp_path):
    ctx = make_ctx(tmp_path)
    wrong = "\n".join(
        line
        for line in PS_OUTPUT.splitlines()
        if line.strip().startswith(("333", "444", "666"))
    )
    try:
        result = forwarder.health(ctx, now=1_000_000.0, ps_output=wrong)
    finally:
        ctx.state.close()
    assert result["alive"] is False
    assert result["pids"] == []


def test_health_stale_age_is_informational_only(tmp_path):
    ctx = make_ctx(tmp_path)
    now = datetime.now(timezone.utc).timestamp()
    try:
        _seed_delivery(ctx.state, 47 * 60)
        result = forwarder.health(ctx, now=now, ps_output=PS_OUTPUT)
    finally:
        ctx.state.close()

    assert result["stale"] is True
    assert 47 * 60 <= result["last_event_age_seconds"] <= 47 * 60 + 5
    # A stale event age alone must never produce a cron line.
    assert result["line"] is None


def _reconcile_once(tmp_path, ps_output, now=1_000_000.0):
    """One cron observation on a freshly reopened State (mirrors the wrapper)."""
    state = State(tmp_path / "state.db")
    state.migrate()
    ctx = SimpleNamespace(
        state=state,
        gh=None,
        config=SimpleNamespace(org="example-org"),
        logger=logging.getLogger("tests.forwarder"),
    )
    try:
        result = forwarder.health(
            ctx, now=now, ps_output=ps_output, record_state=True
        )
        return result, state.meta_get(forwarder.STATE_KEY)
    finally:
        state.close()


def test_alive_then_down_alerts_once(tmp_path):
    """Ordinary operation (alive, state primed ``up``) must still alert on a down edge.

    This is the path the earlier transition test never took: it started already
    dead against an unset meta key, so an implementation that only alerts when
    no state was ever stored could pass every other test while silently
    swallowing every real outage after the first healthy run.
    """
    primed, stored_up = _reconcile_once(tmp_path, PS_OUTPUT)
    down, stored_down = _reconcile_once(tmp_path, "")
    still_down, _ = _reconcile_once(tmp_path, "")

    assert primed["alive"] is True
    assert primed["line"] is None
    assert stored_up == forwarder.STATE_UP

    assert down["alive"] is False
    assert down["line"], "the first dead run after a healthy run must alert"
    assert down["line"].startswith("gh-sync:")
    assert forwarder.LAUNCHD_LABEL in down["line"]
    assert stored_down == forwarder.STATE_DOWN

    assert still_down["alive"] is False
    assert still_down["line"] is None


def test_down_transition_is_edge_triggered(tmp_path):
    ctx = make_ctx(tmp_path)
    try:
        first = forwarder.health(ctx, now=1_000_000.0, ps_output="", record_state=True)
        second = forwarder.health(ctx, now=1_000_000.0, ps_output="", record_state=True)
        alive = forwarder.health(
            ctx, now=1_000_000.0, ps_output=PS_OUTPUT, record_state=True
        )
        after = forwarder.health(
            ctx, now=1_000_000.0, ps_output=PS_OUTPUT, record_state=True
        )
        stored = ctx.state.meta_get(forwarder.STATE_KEY)
    finally:
        ctx.state.close()

    assert first["line"]
    assert first["line"].startswith("gh-sync:")
    assert forwarder.LAUNCHD_LABEL in first["line"]
    assert second["line"] is None

    assert alive["line"]
    assert alive["line"].startswith("gh-sync:")
    assert "running again" in alive["line"]
    assert "111" in alive["line"] or "555" in alive["line"]
    assert after["line"] is None
    assert stored == forwarder.STATE_UP


def test_first_run_alive_is_silent_and_persists_up(tmp_path):
    ctx = make_ctx(tmp_path)
    try:
        result = forwarder.health(
            ctx, now=1_000_000.0, ps_output=PS_OUTPUT, record_state=True
        )
        stored = ctx.state.meta_get(forwarder.STATE_KEY)
    finally:
        ctx.state.close()

    assert result["line"] is None
    assert stored == forwarder.STATE_UP


def test_first_run_dead_alerts(tmp_path):
    ctx = make_ctx(tmp_path)
    try:
        result = forwarder.health(ctx, now=1_000_000.0, ps_output="", record_state=True)
        stored = ctx.state.meta_get(forwarder.STATE_KEY)
    finally:
        ctx.state.close()

    assert result["line"]
    assert forwarder.LAUNCHD_LABEL in result["line"]
    assert stored == forwarder.STATE_DOWN


class FakeGh:
    def __init__(self, repos):
        self.repos = repos
        self.calls = []

    def get_all(self, path, params=None):
        self.calls.append((path, params))
        return self.repos


def test_health_makes_no_github_api_calls(tmp_path):
    now = datetime.now(timezone.utc).timestamp()

    class ExplodingGh:
        calls = []

        def get_all(self, path, params=None):
            self.calls.append((path, params))
            raise AssertionError("health() must not call the GitHub API")

    gh = ExplodingGh()
    ctx = make_ctx(tmp_path, gh=gh)
    try:
        _seed_delivery(ctx.state, 60)
        result = forwarder.health(
            ctx, now=now, ps_output=PS_OUTPUT, record_state=True
        )
    finally:
        ctx.state.close()

    assert gh.calls == []
    assert result["line"] is None
    assert result["alive"] is True


def test_health_never_raises_when_meta_is_broken():
    class BrokenState:
        def last_delivery(self):
            return None

        def meta_get(self, key, default=None):
            raise RuntimeError("meta unavailable")

        def meta_set(self, key, value):
            raise RuntimeError("meta unavailable")

    ctx = SimpleNamespace(
        state=BrokenState(),
        gh=None,
        config=SimpleNamespace(org="example-org"),
        logger=logging.getLogger("tests.forwarder"),
    )
    result = forwarder.health(ctx, now=1_000_000.0, ps_output="", record_state=True)
    assert result["line"] is None
    assert result["alive"] is False


def test_health_stays_silent_when_state_write_fails():
    class UnwritableState:
        def last_delivery(self):
            return None

        def meta_get(self, key, default=None):
            return None

        def meta_set(self, key, value):
            raise RuntimeError("meta unavailable")

    ctx = SimpleNamespace(
        state=UnwritableState(),
        gh=None,
        config=SimpleNamespace(org="example-org"),
        logger=logging.getLogger("tests.forwarder"),
    )
    result = forwarder.health(ctx, now=1_000_000.0, ps_output="", record_state=True)
    assert result["alive"] is False
    assert result["line"] is None


def test_report_lines_three_lines(tmp_path):
    ctx = make_ctx(tmp_path)
    try:
        result = forwarder.health(ctx, now=1_000_000.0, ps_output="")
    finally:
        ctx.state.close()

    lines = forwarder.report_lines(result)
    assert len(lines) == 3
    assert lines[0] == "forwarder: dead"
    assert lines[1] == "last event: none"
    assert lines[2] == "webhook: no events yet"


def test_status_json_has_forwarder(tmp_path, config_path, capsys):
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
    assert "forwarder" in payload
    for key in (
        "alive",
        "pids",
        "last_event_at",
        "last_event_age_seconds",
        "stale",
        "line",
    ):
        assert key in payload["forwarder"]
    assert "repos_active" not in payload["forwarder"]


def test_status_text_has_forwarder_line(tmp_path, config_path, capsys):
    rc = cli.main(
        ["--config", str(config_path), "--state-dir", str(tmp_path / "state"), "status"]
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "forwarder: dead" in out or "forwarder: alive" in out


def test_status_shows_event_age_and_does_not_consume_edge(
    tmp_path, config_path, capsys, monkeypatch
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state = State(state_dir / "state.db")
    state.migrate()
    _seed_delivery(state, 47 * 60)
    state.close()

    # Force the human status view to see a dead forwarder, read-only.
    monkeypatch.setattr(forwarder, "forwarder_pids", lambda *a, **k: [])

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
            "status",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "forwarder: dead" in out
    assert "47m" in out

    # status must not have written the edge state.
    state = State(state_dir / "state.db")
    state.migrate()
    try:
        assert state.meta_get(forwarder.STATE_KEY) is None
    finally:
        state.close()

    # The next reconcile, still dead, must still print the down line.
    state = State(state_dir / "state.db")
    state.migrate()
    ctx = SimpleNamespace(
        state=state,
        gh=None,
        config=SimpleNamespace(org="example-org"),
        logger=logging.getLogger("tests.forwarder"),
    )
    try:
        result = forwarder.health(
            ctx, now=1_000_000.0, ps_output="", record_state=True
        )
    finally:
        ctx.state.close()
    assert result["line"]
    assert forwarder.LAUNCHD_LABEL in result["line"]


def test_reconcile_json_carries_forwarder_health(tmp_path, config_path, capsys):
    """The cron wrapper reads forwarder.line from `reconcile --json`."""
    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--json",
            "reconcile",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 2  # no GitHub App configured in the shipped config
    assert "forwarder" in payload
    assert set(payload["forwarder"]) >= {
        "alive",
        "pids",
        "stale",
        "line",
    }
    assert "repos_active" not in payload["forwarder"]
    assert isinstance(payload.get("notifications"), list)
