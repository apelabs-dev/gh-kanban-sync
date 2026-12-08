from __future__ import annotations

import json
import logging

import pytest

from gh_kanban_sync import checkruns, prs
from gh_kanban_sync.transport import TransportError
from tests.fakes import FakeTransport, RecorderRunner, json_response
from tests.test_prs import (_argvs, _commands, make_ctx, pr_event)

TS = "2026-11-06T20:58:30Z"
KEY = "check_run:sur9e#44"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    checkruns.reset_warnings()
    yield
    checkruns.reset_warnings()


def _ctx(tmp_path, shipped_config, transport=None, *, dry_run=False):
    return make_ctx(
        tmp_path,
        shipped_config,
        RecorderRunner(),
        transport=transport,
        dry_run=dry_run,
    )


def _record(**overrides):
    record = {
        "check_id": 111,
        "sha": "shaA",
        "round_no": 2,
        "card_id": "t_card",
        "completed": False,
    }
    record.update(overrides)
    return record


# -- 1 --------------------------------------------------------------------
def test_start_posts_exact_body_and_persists_record(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(checkruns, "utcnow_iso", lambda: TS)
    transport = FakeTransport([json_response(201, {"id": 128163802816})])
    ctx = _ctx(tmp_path, shipped_config, transport)

    check_id = checkruns.start(
        ctx, "sur9e", 44, "abc123def456", 2, card_id="t_card"
    )

    assert check_id == 128163802816
    assert transport.call_count == 1
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url == (
        "https://api.github.com/repos/example-org/sur9e/check-runs"
    )
    assert json.loads(request.body.decode("utf-8")) == {
        "name": "Hermes review",
        "head_sha": "abc123def456",
        "status": "in_progress",
        "started_at": TS,
        "details_url": "https://github.com/example-org/sur9e/pull/44",
        "output": {
            "title": "Review queued · round 2",
            "summary": "Hermes review — card t_card · round 2 · "
            "head abc123def456",
        },
    }
    assert json.loads(ctx.state.meta_get(KEY)) == {
        "check_id": 128163802816,
        "sha": "abc123def456",
        "round_no": 2,
        "card_id": "t_card",
        "repo": "example-org/sur9e",
        "completed": False,
    }


# -- 2 --------------------------------------------------------------------
def test_finish_patches_exact_id_with_complete_body(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(checkruns, "utcnow_iso", lambda: TS)
    transport = FakeTransport([json_response(200, {"id": 128163})])
    ctx = _ctx(tmp_path, shipped_config, transport)

    result = checkruns.finish(
        ctx,
        "sur9e",
        128163,
        conclusion="success",
        title="Finished · ship",
        summary="Hermes review — card t_card · round 2 · verdict ship",
    )

    assert result == 128163
    assert transport.call_count == 1
    request = transport.requests[0]
    assert request.method == "PATCH"
    assert request.url == (
        "https://api.github.com/repos/example-org/sur9e/check-runs/128163"
    )
    assert json.loads(request.body.decode("utf-8")) == {
        "status": "completed",
        "conclusion": "success",
        "completed_at": TS,
        "output": {
            "title": "Finished · ship",
            "summary": "Hermes review — card t_card · round 2 · verdict ship",
        },
    }


def test_finish_is_single_owner_when_a_record_exists(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(200, {"id": 111})])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(KEY, json.dumps(_record(), sort_keys=True))

    first = checkruns.finish(
        ctx, "sur9e", 111, conclusion="success", title="t", summary="s"
    )
    second = checkruns.finish(
        ctx, "sur9e", 111, conclusion="success", title="t", summary="s"
    )

    assert first == 111
    assert second is None
    assert transport.call_count == 1
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is True


# -- 3 --------------------------------------------------------------------
@pytest.mark.parametrize(
    "verdict,expected",
    [
        ("ship", ("success", "Finished · ship")),
        ("Ship with nits", ("success", "Finished · ship with nits")),
        ("changes requested", ("neutral", "Finished · changes needed")),
        ("changes needed", ("neutral", "Finished · changes needed")),
        ("  BLOCKED  ", ("neutral", "Finished · changes needed")),
    ],
)
def test_verdict_table(verdict, expected):
    conclusion = checkruns.verdict_conclusion(verdict)
    assert (conclusion.conclusion, conclusion.title) == expected


def test_unknown_verdict_is_a_programming_error():
    with pytest.raises(ValueError):
        checkruns.verdict_conclusion("lgtm")


# -- 4 --------------------------------------------------------------------
def test_403_logs_exactly_one_warning_for_two_calls(
    tmp_path, shipped_config, caplog
):
    transport = FakeTransport(
        [json_response(403, {"message": "no"}), json_response(403, {})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    caplog.set_level(logging.DEBUG)

    assert checkruns.start(ctx, "sur9e", 44, "shaA", 1) is None
    assert checkruns.start(ctx, "sur9e", 44, "shaB", 1) is None

    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "checkruns.unavailable"
    ]
    assert len(records) == 1
    assert ctx.state.meta_get(KEY) is None


# -- 5 --------------------------------------------------------------------
def test_403_through_the_pr_flow_keeps_the_card_work(
    tmp_path, shipped_config
):
    def respond(method, url, headers=None, body=None):
        if method == "POST" and url.endswith("/check-runs"):
            return json_response(
                403, {"message": "Resource not accessible by integration"}
            )
        if "check-runs" in url:
            return json_response(200, {"check_runs": []})
        if url.endswith("/status"):
            return json_response(
                200, {"statuses": [], "state": "success"}
            )
        raise AssertionError("unexpected %s %s" % (method, url))

    transport = FakeTransport([respond] * 20)
    ctx = _ctx(tmp_path, shipped_config, transport)

    prs.handle_pull_request(ctx, pr_event("opened"))

    assert _commands(ctx.kanban.runner).count("create") == 1
    create = _argvs(ctx.kanban.runner, "create")[0]
    assert create[create.index("--assignee") + 1] == "reviewer"
    entity = ctx.state.get_entity("sur9e", "pr", 44)
    assert entity.card_id == "t_created"
    assert entity.status == "review_requested"
    assert any(
        request.method == "POST" and request.url.endswith("/check-runs")
        for request in transport.requests
    )


# -- 6 --------------------------------------------------------------------
def test_finish_targets_the_id_it_is_given_not_the_newest_run(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(201, {"id": 111}),
            json_response(201, {"id": 222}),
            json_response(200, {"id": 111}),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert checkruns.start(ctx, "sur9e", 44, "shaA", 1) == 111
    assert checkruns.start(ctx, "sur9e", 44, "shaB", 2) == 222
    assert (
        checkruns.finish(
            ctx, "sur9e", 111, conclusion="success", title="t", summary="s"
        )
        == 111
    )

    assert [request.method for request in transport.requests] == [
        "POST",
        "POST",
        "PATCH",
    ]
    assert transport.requests[2].url.endswith("/check-runs/111")
    assert not any(
        request.url.endswith("/check-runs/222")
        for request in transport.requests
    )
    record = json.loads(ctx.state.meta_get(KEY))
    assert record["check_id"] == 222
    assert record["completed"] is False


# -- 7 --------------------------------------------------------------------
def test_conclude_verdict_drops_a_stale_expected_sha(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(KEY, json.dumps(_record(sha="shaA"), sort_keys=True))

    result = checkruns.conclude_verdict(
        ctx, "sur9e", 44, "ship", expected_sha="shaB"
    )

    assert result is None
    assert transport.call_count == 0
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is False


# -- 8 --------------------------------------------------------------------
def test_conclude_verdict_drops_a_mismatched_round(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(
        KEY,
        json.dumps(
            _record(round_no=2, check_id=111), sort_keys=True
        ),
    )

    result = checkruns.conclude_verdict(
        ctx, "sur9e", 44, "ship", expected_round=1
    )

    assert result is None
    assert transport.call_count == 0
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is False


def test_conclude_verdict_drops_a_mismatched_check_id(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(
        KEY,
        json.dumps(
            _record(round_no=2, check_id=111), sort_keys=True
        ),
    )

    result = checkruns.conclude_verdict(
        ctx, "sur9e", 44, "ship", expected_check_id=222
    )

    assert result is None
    assert transport.call_count == 0
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is False


def test_conclude_verdict_concludes_the_bound_round_and_check(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(200, {"id": 111})])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(
        KEY,
        json.dumps(
            _record(round_no=2, check_id=111), sort_keys=True
        ),
    )

    result = checkruns.conclude_verdict(
        ctx,
        "sur9e",
        44,
        "ship",
        expected_round=2,
        expected_check_id=111,
    )

    assert result == 111
    assert [request.method for request in transport.requests] == ["PATCH"]
    assert transport.requests[0].url.endswith("/check-runs/111")


def test_round_record_reads_the_persisted_target_record(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config, FakeTransport([]))
    ctx.state.meta_set(
        KEY,
        json.dumps(
            _record(round_no=4, check_id=999), sort_keys=True
        ),
    )

    assert checkruns.round_record(ctx, "sur9e", 44) == _record(
        round_no=4, check_id=999
    )
    assert checkruns.round_record(ctx, "sur9e", 45) is None


# -- read_round_record: malformed is never absent; fields are validated ----
BOUND_SHA = "a1" * 20


def _bound_record(**overrides):
    record = {
        "check_id": 4242,
        "sha": BOUND_SHA,
        "round_no": 2,
        "card_id": "t_0abc1234",
        "completed": False,
    }
    record.update(overrides)
    return record


def test_read_round_record_absent_only_when_the_value_is_unset(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config)

    assert checkruns.read_round_record(ctx, "sur9e", 44) == ("absent", None)

    ctx.state.meta_set(KEY, "")
    assert checkruns.read_round_record(ctx, "sur9e", 44) == ("malformed", None)

    ctx.state.meta_set(KEY, "   \n")
    assert checkruns.read_round_record(ctx, "sur9e", 44) == ("malformed", None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"round_no": "2"},
        {"round_no": True},
        {"round_no": 2.0},
        {"round_no": None},
        {"sha": "abc123def456"},
        {"sha": BOUND_SHA[:-1]},
        {"sha": None},
        {"card_id": "t_review"},
        {"card_id": 123},
        {"card_id": ""},
    ],
    ids=[
        "string-round",
        "bool-round",
        "float-round",
        "null-round",
        "short-sha",
        "39-hex-sha",
        "null-sha",
        "non-hex-card",
        "int-card",
        "empty-card",
    ],
)
def test_read_round_record_rejects_bad_binding_fields(
    tmp_path, shipped_config, overrides
):
    ctx = _ctx(tmp_path, shipped_config)
    ctx.state.meta_set(
        KEY, json.dumps(_bound_record(**overrides), sort_keys=True)
    )

    assert checkruns.read_round_record(ctx, "sur9e", 44) == ("malformed", None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sha": BOUND_SHA.upper()},
        {"card_id": None},
        {"card_id": "t_abcdef"},
    ],
    ids=["uppercase-sha", "null-card", "hex-card"],
)
def test_read_round_record_accepts_valid_binding_fields(
    tmp_path, shipped_config, overrides
):
    ctx = _ctx(tmp_path, shipped_config)
    record = _bound_record(**overrides)
    ctx.state.meta_set(KEY, json.dumps(record, sort_keys=True))

    assert checkruns.read_round_record(ctx, "sur9e", 44) == ("ok", record)


def test_a_record_for_another_repo_owner_is_malformed(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config)
    record = _bound_record(repo="example-org/sur9e")
    ctx.state.meta_set(KEY, json.dumps(record, sort_keys=True))

    assert checkruns.read_round_record(
        ctx, "other-org/sur9e", 44
    ) == ("malformed", None)
    assert checkruns.round_record(ctx, "other-org/sur9e", 44) is None

    assert checkruns.read_round_record(
        ctx, "example-org/sur9e", 44
    ) == ("ok", record)
    assert checkruns.round_record(
        ctx, "example-org/sur9e", 44
    ) == record


def test_a_legacy_record_without_a_repo_field_is_still_accepted(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config)
    record = _bound_record()
    assert "repo" not in record
    ctx.state.meta_set(KEY, json.dumps(record, sort_keys=True))

    assert checkruns.read_round_record(
        ctx, "other-org/sur9e", 44
    ) == ("ok", record)


def test_a_non_string_repo_field_is_malformed(tmp_path, shipped_config):
    ctx = _ctx(tmp_path, shipped_config)
    ctx.state.meta_set(
        KEY, json.dumps(_bound_record(repo=123), sort_keys=True)
    )

    assert checkruns.read_round_record(ctx, "sur9e", 44) == (
        "malformed",
        None,
    )


# -- 9 --------------------------------------------------------------------
def test_second_conclusion_is_a_noop(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [json_response(201, {"id": 777}), json_response(200, {"id": 777})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert checkruns.start(ctx, "sur9e", 44, "shaA", 3, card_id="t_card") == 777
    first = checkruns.conclude_verdict(ctx, "sur9e", 44, "ship")
    second = checkruns.conclude_verdict(ctx, "sur9e", 44, "ship")

    assert first == 777
    assert second is None
    assert transport.call_count == 2
    assert [request.method for request in transport.requests] == [
        "POST",
        "PATCH",
    ]
    body = json.loads(transport.requests[1].body.decode("utf-8"))
    assert body["conclusion"] == "success"
    assert "t_card" in body["output"]["summary"]
    assert "round 3" in body["output"]["summary"]


# -- 9 --------------------------------------------------------------------
def test_unavailable_without_a_record_publishes_a_neutral_run(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(checkruns, "utcnow_iso", lambda: TS)
    transport = FakeTransport([json_response(201, {"id": 55})])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, last_head_sha="sha-current"
    )

    result = checkruns.conclude_unavailable(
        ctx, "sur9e", 44, "github is down"
    )

    assert result == 55
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url.endswith(
        "/repos/example-org/sur9e/check-runs"
    )
    body = json.loads(request.body.decode("utf-8"))
    assert body["status"] == "completed"
    assert body["conclusion"] == "neutral"
    assert body["head_sha"] == "sha-current"
    assert body["completed_at"] == TS
    assert body["output"]["title"] == "Review unavailable"
    assert "github is down" in body["output"]["summary"]


# -- 10 -------------------------------------------------------------------
def test_status_line_enabled(tmp_path, shipped_config):
    transport = FakeTransport(
        [json_response(200, {"permissions": {"checks": "write"}})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert checkruns.status_line(ctx) == "checks: enabled"


def test_status_line_lacks_checks_write(tmp_path, shipped_config):
    transport = FakeTransport(
        [json_response(200, {"permissions": {"checks": "read"}})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert checkruns.status_line(ctx) == (
        "checks: unavailable (app lacks checks:write)"
    )


def test_status_line_when_app_permissions_cannot_be_read(
    tmp_path, shipped_config
):
    def boom(method, url, headers=None, body=None):
        raise TransportError("network down")

    transport = FakeTransport([boom, boom, boom])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.gh.sleep = lambda _s: None  # transport errors retried; don't sit out backoff

    assert checkruns.status_line(ctx) == (
        "checks: unavailable (cannot read app permissions (network down))"
    )


# -- 11 -------------------------------------------------------------------
def test_dry_run_makes_no_request_and_persists_nothing(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport, dry_run=True)
    ctx.state.upsert_entity(
        "sur9e", "pr", 44, last_head_sha="shaA"
    )

    assert checkruns.start(ctx, "sur9e", 44, "shaA", 1, card_id="t") is None
    assert (
        checkruns.finish(
            ctx, "sur9e", 111, conclusion="success", title="t", summary="s"
        )
        is None
    )
    assert checkruns.conclude_verdict(ctx, "sur9e", 44, "ship") is None
    assert (
        checkruns.conclude_unavailable(ctx, "sur9e", 44, "boom") is None
    )

    assert transport.call_count == 0
    assert ctx.state.meta_get(KEY) is None
    assert not (ctx.config.state_dir / "dry-run.jsonl").exists()


# -- non-verdict conclusions (A3 owns their callers) ----------------------
@pytest.mark.parametrize(
    "helper,conclusion,title,fragment",
    [
        (
            checkruns.conclude_crashed,
            "failure",
            "Review failed",
            "review crashed",
        ),
        (
            checkruns.conclude_cancelled,
            "cancelled",
            "Review cancelled",
            "review cancelled",
        ),
    ],
)
def test_non_verdict_conclusions_are_unit_tested(
    tmp_path, shipped_config, helper, conclusion, title, fragment
):
    transport = FakeTransport(
        [json_response(201, {"id": 321}), json_response(200, {"id": 321})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    assert (
        checkruns.start(ctx, "sur9e", 44, "shaA", 4, card_id="t_card")
        == 321
    )

    assert helper(ctx, "sur9e", 44, "boom") == 321

    body = json.loads(transport.requests[1].body.decode("utf-8"))
    assert body["conclusion"] == conclusion
    assert body["output"]["title"] == title
    assert fragment in body["output"]["summary"]
    assert "t_card" in body["output"]["summary"]
    assert "round 4" in body["output"]["summary"]


# -- A5: paused surface ----------------------------------------------------
PAUSED_KEY = "check_run_paused:sur9e#44"


def test_conclude_paused_patches_an_in_flight_record(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(200, {"id": 111})])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(KEY, json.dumps(_record(), sort_keys=True))

    result = checkruns.conclude_paused(
        ctx, "sur9e", 44, expected_sha="shaA"
    )

    assert result == 111
    assert transport.call_count == 1
    request = transport.requests[0]
    assert request.method == "PATCH"
    assert request.url.endswith("/check-runs/111")
    body = json.loads(request.body.decode("utf-8"))
    assert body["status"] == "completed"
    assert body["conclusion"] == "neutral"
    assert body["output"]["title"] == "Review paused"
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is True


def test_conclude_paused_never_downgrades_a_completed_record(
    tmp_path, shipped_config
):
    transport = FakeTransport([])
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(
        KEY, json.dumps(_record(completed=True), sort_keys=True)
    )

    assert (
        checkruns.conclude_paused(ctx, "sur9e", 44, expected_sha="shaA")
        is None
    )
    assert transport.call_count == 0
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is True


def test_conclude_paused_without_a_record_publishes_a_neutral_run(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(201, {"id": 55})])
    ctx = _ctx(tmp_path, shipped_config, transport)

    result = checkruns.conclude_paused(
        ctx, "sur9e", 44, expected_sha="shaP"
    )

    assert result == 55
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url.endswith("/repos/example-org/sur9e/check-runs")
    body = json.loads(request.body.decode("utf-8"))
    assert body["name"] == "Hermes review"
    assert body["head_sha"] == "shaP"
    assert body["status"] == "completed"
    assert body["conclusion"] == "neutral"
    assert body["output"]["title"] == "Review paused"
    assert ctx.state.meta_get(KEY) is None
    assert json.loads(ctx.state.meta_get(PAUSED_KEY)) == {
        "sha": "shaP",
        "check_id": 55,
    }


def test_publish_paused_dedupes_per_sha_and_leaves_the_round_record(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [json_response(201, {"id": 55}), json_response(201, {"id": 56})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    round_record = json.dumps(_record(), sort_keys=True)
    ctx.state.meta_set(KEY, round_record)

    first = checkruns.publish_paused(ctx, "sur9e", 44, "shaP")
    second = checkruns.publish_paused(ctx, "sur9e", 44, "shaP")

    assert first == 55
    assert second == 55
    posts = [
        request
        for request in transport.requests
        if request.method == "POST"
    ]
    assert len(posts) == 1
    assert ctx.state.meta_get(KEY) == round_record

    assert checkruns.publish_paused(ctx, "sur9e", 44, "shaQ") == 56
    assert len(
        [
            request
            for request in transport.requests
            if request.method == "POST"
        ]
    ) == 2
    assert json.loads(ctx.state.meta_get(PAUSED_KEY))["sha"] == "shaQ"
    assert ctx.state.meta_get(KEY) == round_record


def test_publish_paused_without_a_round_record_never_creates_one(
    tmp_path, shipped_config
):
    transport = FakeTransport([json_response(201, {"id": 55})])
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert checkruns.publish_paused(ctx, "sur9e", 44, "shaP") == 55
    assert ctx.state.meta_get(KEY) is None
    assert json.loads(ctx.state.meta_get(PAUSED_KEY))["check_id"] == 55


# -- A12: conclude_pr_closed ----------------------------------------------
def test_conclude_pr_closed_patches_a_stale_run_even_without_a_record(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(
                200,
                {
                    "check_runs": [
                        {
                            "id": 222,
                            "name": "Hermes review",
                            "status": "in_progress",
                        }
                    ]
                },
            ),
            json_response(200, {"id": 222}),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)

    result = checkruns.conclude_pr_closed(
        ctx, "sur9e", 44, reason="PR closed", expected_sha="shaA"
    )

    assert result == 222
    assert [request.method for request in transport.requests] == [
        "GET",
        "PATCH",
    ]
    assert transport.requests[0].url.endswith(
        "/repos/example-org/sur9e/commits/shaA/check-runs"
        "?check_name=Hermes+review&filter=all&per_page=100"
    )
    assert transport.requests[1].url.endswith("/check-runs/222")
    body = json.loads(transport.requests[1].body.decode("utf-8"))
    assert body["status"] == "completed"
    assert body["conclusion"] == "cancelled"
    assert body["output"]["title"] == "Review cancelled"


def test_conclude_pr_closed_publishes_when_no_run_exists(
    tmp_path, shipped_config, monkeypatch
):
    monkeypatch.setattr(checkruns, "utcnow_iso", lambda: TS)
    transport = FakeTransport(
        [json_response(200, {"check_runs": []}), json_response(201, {"id": 55})]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.upsert_entity("sur9e", "pr", 44, last_head_sha="shaA")

    result = checkruns.conclude_pr_closed(
        ctx, "sur9e", 44, reason="PR closed", expected_sha="shaA"
    )

    assert result == 55
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
    ]
    body = json.loads(transport.requests[1].body.decode("utf-8"))
    assert body["status"] == "completed"
    assert body["conclusion"] == "cancelled"
    assert body["head_sha"] == "shaA"


def test_conclude_pr_closed_merged_is_neutral_and_concludes_the_record(
    tmp_path, shipped_config
):
    transport = FakeTransport(
        [
            json_response(200, {"id": 111}),
            json_response(200, {"check_runs": []}),
        ]
    )
    ctx = _ctx(tmp_path, shipped_config, transport)
    ctx.state.meta_set(KEY, json.dumps(_record(), sort_keys=True))

    result = checkruns.conclude_pr_closed(
        ctx,
        "sur9e",
        44,
        reason="PR merged",
        expected_sha="shaA",
        merged=True,
    )

    assert result == 111
    patch = transport.requests[0]
    assert patch.method == "PATCH"
    body = json.loads(patch.body.decode("utf-8"))
    assert body["status"] == "completed"
    assert body["conclusion"] == "neutral"
    assert body["output"]["title"] == "Review not run — PR merged"
    assert json.loads(ctx.state.meta_get(KEY))["completed"] is True


def test_conclude_pr_closed_never_raises_on_a_transport_failure(
    tmp_path, shipped_config
):
    def boom(method, url, headers=None, body=None):
        raise TransportError("network down")

    transport = FakeTransport([boom, boom, boom])
    ctx = _ctx(tmp_path, shipped_config, transport)

    assert (
        checkruns.conclude_pr_closed(
            ctx, "sur9e", 44, reason="PR closed", expected_sha="shaA"
        )
        is None
    )

# -- reviews.verdict_map ---------------------------------------------------
def _with_verdict_map(config, pairs):
    from dataclasses import replace

    return replace(config, reviews=replace(config.reviews, verdict_map=pairs))


def test_configured_verdict_map_overrides_the_conclusion(tmp_path, shipped_config):
    transport = FakeTransport(
        [json_response(201, {"id": 777}), json_response(200, {"id": 777})]
    )
    ctx = _ctx(
        tmp_path, _with_verdict_map(shipped_config, (("blocked", "failure"),)), transport
    )
    assert checkruns.start(ctx, "sur9e", 44, "shaA", 1) == 777

    checkruns.conclude_verdict(ctx, "sur9e", 44, "blocked")

    body = json.loads(transport.requests[1].body.decode("utf-8"))
    assert body["conclusion"] == "failure"
    # the title still comes from the built-in table, not the override
    assert body["output"]["title"] == "Finished · changes needed"


def test_configured_verdict_map_can_name_a_new_verdict(shipped_config):
    table = checkruns._configured_map(
        _CtxShim(_with_verdict_map(shipped_config, (("looks good to me", "success"),)))
    )
    assert table == {"looks good to me": "success"}
    conclusion = checkruns.verdict_conclusion("Looks   Good To Me", table=table)
    assert conclusion.conclusion == "success"
    assert conclusion.title == "Finished · looks good to me"


def test_shipped_config_matches_the_builtin_table(shipped_config):
    table = checkruns._configured_map(_CtxShim(shipped_config))
    assert table is not None
    for verdict, conclusion in checkruns._VERDICTS.items():
        assert table[verdict] == conclusion.conclusion
    assert checkruns.verdict_conclusion("blocked").conclusion == "neutral"


class _CtxShim:
    def __init__(self, config):
        self.config = config


# -- pending() ------------------------------------------------------------
def test_pending_lists_only_unfinished_records_with_a_sha(
    tmp_path, shipped_config
):
    ctx = _ctx(tmp_path, shipped_config)
    ctx.state.meta_set(KEY, json.dumps(_record(), sort_keys=True))
    ctx.state.meta_set(
        "check_run:sur9e#45",
        json.dumps(_record(check_id=222, completed=True), sort_keys=True),
    )
    ctx.state.meta_set(
        "check_run:sur9e#46",
        json.dumps(_record(check_id=333, sha=""), sort_keys=True),
    )
    ctx.state.meta_set(
        "check_run:other#47",
        json.dumps(_record(check_id=444), sort_keys=True),
    )
    ctx.state.meta_set("check_run:sur9e#48", "not json")

    assert checkruns.pending(ctx, "sur9e") == [(44, _record())]


def test_pending_never_raises_on_unreadable_state(
    tmp_path, shipped_config, monkeypatch, caplog
):
    ctx = _ctx(tmp_path, shipped_config)

    def boom(prefix=""):
        raise RuntimeError("state is gone")

    monkeypatch.setattr(ctx.state, "meta_items", boom)
    caplog.set_level(logging.WARNING)

    assert checkruns.pending(ctx, "sur9e") == []
    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "checkruns.unavailable"
    ]
    assert len(records) == 1
