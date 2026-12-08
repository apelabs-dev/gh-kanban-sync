from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gh_kanban_sync import cli, labels
from gh_kanban_sync.config import load_config, with_overrides
from gh_kanban_sync.context import build_context
from gh_kanban_sync.gh import GitHub, GitHubError
from tests.fakes import FakeAuth, FakeTransport, json_response


def make_ctx(
    tmp_path, config_path, *, dry_run, responses=None, areas=None, repo="sur9e"
):
    config = load_config(config_path)
    if areas is not None:
        repos = dict(config.repos)
        repos[repo] = replace(repos[repo], areas=tuple(areas))
        config = replace(config, repos=repos)
    config = with_overrides(
        config, dry_run=dry_run, state_dir=tmp_path / "state"
    )
    ctx = build_context(config)
    gh_config = replace(
        config,
        github=replace(config.github, app_id=1, api_url="https://api.github.com"),
    )
    transport = FakeTransport(responses or [])
    gh = GitHub(
        gh_config, FakeAuth(), transport=transport, installation_id=42
    )
    gh.bind_context(ctx)
    ctx.gh = gh
    return ctx, transport


def test_allowed_prefixes_and_canonical_spelling():
    decision = labels.classify(
        ["type:Bug", "type:bug", "area:sync"],
        ["type:bug", "type:feature", "area:sync"],
    )
    assert decision.accepted == ["type:bug", "area:sync"]
    assert decision.refused == []
    assert decision.note == ""


def test_status_labels_are_refused():
    decision = labels.classify(
        ["status:accepted"], ["status:accepted", "type:bug", "area:sync"]
    )
    assert decision.accepted == []
    assert decision.refused == [
        ("status:accepted", "status: labels are never applied")
    ]


def test_unknown_prefix_refused():
    decision = labels.classify(
        ["bug", "component:api"], ["type:bug", "area:sync"]
    )
    assert decision.accepted == []
    reasons = dict(decision.refused)
    assert reasons["bug"] == "only type:, area:, priority: labels are allowed"
    assert (
        reasons["component:api"]
        == "only type:, area:, priority: labels are allowed"
    )


def test_nonexistent_label_refused_and_never_created(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[json_response(200, [{"name": "type:bug"}])],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:nope"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == []
    assert result["created"] == []
    assert result["refused"] == [
        (
            "type:nope",
            "type:nope is not in the universal type: set "
            "(type:bug, type:feature, type:question, type:task) and is "
            "not present in the repo",
        )
    ]
    assert [request.method for request in transport.requests] == ["GET"]
    assert transport.requests[0].url.split("?")[0].endswith(
        "/repos/example-org/sur9e/labels"
    )


def test_existing_non_universal_type_applies_but_missing_is_refused():
    decision = labels.classify(["type:docs", "area:sync"], ["bug", "type:docs"])
    assert decision.accepted == ["type:docs"]
    assert [label for label, _ in decision.refused] == ["area:sync"]
    reasons = dict(decision.refused)
    assert "no areas are configured for this repo" in reasons["area:sync"]
    assert decision.to_create == []
    assert decision.note == ""

    decision = labels.classify(["type:docs", "priority:high"], ["bug"])
    assert decision.accepted == []
    assert [label for label, _ in decision.refused] == [
        "type:docs",
        "priority:high",
    ]
    reasons = dict(decision.refused)
    assert "not in the universal type: set" in reasons["type:docs"]
    assert "not present in the repo" in reasons["type:docs"]
    assert "not in the universal priority: set" in reasons["priority:high"]
    assert "not present in the repo" in reasons["priority:high"]
    assert decision.to_create == []


def test_existing_non_universal_type_is_applied_alongside_created_universal(
    tmp_path, config_path
):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, [{"name": "bug"}, {"name": "type:docs"}]),
            json_response(201, {"name": "type:feature"}),
            json_response(200, {}),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:docs", "type:feature"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:docs", "type:feature"]
    assert result["created"] == ["type:feature"]
    assert result["refused"] == []

    creates = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?")[0].endswith(
            "/repos/example-org/sur9e/labels"
        )
    ]
    assert len(creates) == 1
    assert json.loads(creates[0].body)["name"] == "type:feature"

    applies = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?")[0].endswith(
            "/repos/example-org/sur9e/issues/12/labels"
        )
    ]
    assert len(applies) == 1
    assert json.loads(applies[0].body) == {
        "labels": ["type:docs", "type:feature"]
    }


def test_classify_plans_creation_for_missing_universal_labels():
    decision = labels.classify(["type:feature", "Priority:P2"], [])
    assert decision.accepted == ["type:feature", "priority:p2"]
    assert [item["name"] for item in decision.to_create] == [
        "type:feature",
        "priority:p2",
    ]
    assert decision.to_create[0] == {
        "name": "type:feature",
        "color": "a855f7",
        "description": "A proposed user-facing capability or improvement.",
    }
    assert decision.to_create[1]["color"] == "ca8a04"
    assert decision.note == ""

    decision = labels.classify([], [])
    assert decision.accepted == []
    assert decision.to_create == []
    assert "no label taxonomy" in decision.note


def test_apply_labels_posts_once_with_canonical_names(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(
                200, [{"name": "type:bug"}, {"name": "area:sync"}]
            ),
            json_response(
                200, [{"name": "type:bug"}, {"name": "area:sync"}]
            ),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:bug", "area:sync"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:bug", "area:sync"]
    assert result["applied"] is True
    assert result["dry_run"] is False

    methods = [request.method for request in transport.requests]
    assert methods.count("POST") == 1
    assert "PATCH" not in methods
    assert "DELETE" not in methods

    post = transport.requests[-1]
    assert post.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/issues/12/labels"
    )
    assert json.loads(post.body) == {"labels": ["type:bug", "area:sync"]}


def test_empty_repo_creates_then_applies_universal_labels(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(201, {"name": "type:feature"}),
            json_response(201, {"name": "priority:p2"}),
            json_response(
                200,
                [{"name": "type:feature"}, {"name": "priority:p2"}],
            ),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:feature", "priority:p2"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:feature", "priority:p2"]
    assert result["created"] == ["type:feature", "priority:p2"]
    assert result["refused"] == []
    assert result["applied"] is True

    methods = [request.method for request in transport.requests]
    assert methods == ["GET", "POST", "POST", "POST"]
    create_feature, create_priority, apply = transport.requests[1:]
    assert create_feature.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/labels"
    )
    assert json.loads(create_feature.body) == {
        "name": "type:feature",
        "color": "a855f7",
        "description": "A proposed user-facing capability or improvement.",
    }
    assert json.loads(create_priority.body) == {
        "name": "priority:p2",
        "color": "ca8a04",
        "description": "Normal: valuable work that can be planned in the usual "
        "cadence.",
    }
    assert apply.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/issues/12/labels"
    )
    assert json.loads(apply.body) == {
        "labels": ["type:feature", "priority:p2"]
    }


def test_pr_number_creates_and_applies_universal_labels(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(201, {"name": "type:feature"}),
            json_response(201, {"name": "priority:p2"}),
            json_response(
                200,
                [{"name": "type:feature"}, {"name": "priority:p2"}],
            ),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 44, ["type:feature", "priority:p2"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:feature", "priority:p2"]
    assert result["created"] == ["type:feature", "priority:p2"]
    assert result["refused"] == []
    assert result["applied"] is True

    methods = [request.method for request in transport.requests]
    assert methods == ["GET", "POST", "POST", "POST"]
    create_feature, create_priority, apply = transport.requests[1:]
    assert create_feature.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/labels"
    )
    assert json.loads(create_feature.body)["name"] == "type:feature"
    assert create_priority.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/labels"
    )
    assert json.loads(create_priority.body)["name"] == "priority:p2"
    assert apply.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/issues/44/labels"
    )
    assert json.loads(apply.body) == {
        "labels": ["type:feature", "priority:p2"]
    }
    assert not any(
        request.method == "GET" and "/issues/44" in request.url
        for request in transport.requests
    )


def test_pr_free_form_area_and_status_are_refused(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        areas=["sync"],
        responses=[
            json_response(
                200,
                [
                    {"name": "type:bug"},
                    {"name": "priority:p2"},
                    {"name": "area:sync"},
                ],
            )
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 44, ["area:foo", "status:accepted"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == []
    assert result["created"] == []
    reasons = dict(result["refused"])
    assert "not a configured area" in reasons["area:foo"]
    assert reasons["status:accepted"] == "status: labels are never applied"
    assert [request.method for request in transport.requests] == ["GET"]


def test_pr_labels_creation_and_apply_are_dry_run_safe(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=True,
        responses=[json_response(200, [])],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 44, ["type:feature", "priority:p2"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:feature", "priority:p2"]
    assert result["created"] == ["type:feature", "priority:p2"]
    assert result["applied"] is True
    assert result["dry_run"] is True
    assert [request.method for request in transport.requests] == ["GET"]


def test_reapplying_existing_pr_labels_creates_nothing_and_does_not_duplicate(
    tmp_path, config_path
):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(201, {"name": "type:feature"}),
            json_response(201, {"name": "priority:p2"}),
            json_response(200, []),
            json_response(
                200,
                [{"name": "type:feature"}, {"name": "priority:p2"}],
            ),
            json_response(200, []),
        ],
    )
    try:
        first = labels.apply_requested_labels(
            ctx, "sur9e", 44, ["type:feature", "priority:p2"]
        )
        second = labels.apply_requested_labels(
            ctx, "sur9e", 44, ["type:feature", "priority:p2"]
        )
    finally:
        ctx.close()

    assert first["created"] == ["type:feature", "priority:p2"]
    assert second["created"] == []
    assert second["accepted"] == ["type:feature", "priority:p2"]

    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
        "POST",
        "POST",
        "GET",
        "POST",
    ]
    second_writes = transport.requests[4:]
    assert [request.method for request in second_writes] == ["GET", "POST"]
    assert not any(
        request.url.split("?")[0].endswith(
            "/repos/example-org/sur9e/labels"
        )
        for request in second_writes
        if request.method == "POST"
    )
    apply = second_writes[-1]
    assert apply.url.split("?")[0].endswith(
        "/repos/example-org/sur9e/issues/44/labels"
    )
    payload = json.loads(apply.body)["labels"]
    assert payload == ["type:feature", "priority:p2"]
    assert len(payload) == len(set(payload))


def test_label_colours_are_bare_six_hex():
    pattern = re.compile(r"^[0-9a-f]{6}$")
    assert pattern.match(labels.AREA_COLOR)
    for name, (color, _description) in labels.UNIVERSAL_LABELS.items():
        assert pattern.match(color), name


def test_created_label_colours_are_bare_six_hex(tmp_path, config_path):
    names = list(labels.UNIVERSAL_LABELS) + ["area:sync"]
    responses = [json_response(200, [])]
    responses.extend(json_response(201, {"name": name}) for name in names)
    responses.append(json_response(200, {}))
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        areas=["sync"],
        responses=responses,
    )
    try:
        result = labels.apply_requested_labels(ctx, "sur9e", 12, names)
    finally:
        ctx.close()

    assert result["created"] == names
    creates = [
        request
        for request in transport.requests
        if request.method == "POST"
        and request.url.split("?")[0].endswith(
            "/repos/example-org/sur9e/labels"
        )
    ]
    assert [json.loads(request.body)["name"] for request in creates] == names
    pattern = re.compile(r"^[0-9a-f]{6}$")
    for request in creates:
        color = json.loads(request.body)["color"]
        assert pattern.match(color), (request.body, color)


def test_configured_area_created_and_applied(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        areas=["sync", "ui", "sync"],
        responses=[
            json_response(200, []),
            json_response(201, {"name": "area:sync"}),
            json_response(200, {}),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["area:sync"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["area:sync"]
    assert result["created"] == ["area:sync"]
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
        "POST",
    ]
    assert json.loads(transport.requests[1].body) == {
        "name": "area:sync",
        "color": "2563eb",
        "description": "Work in the sync area.",
    }


def test_unconfigured_area_is_refused_with_allowed_list(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        areas=["sync", "ui"],
        responses=[json_response(200, [])],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["area:foo"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == []
    assert result["created"] == []
    assert result["refused"] == [
        (
            "area:foo",
            "area:foo is not a configured area for this repo "
            "(allowed: sync, ui)",
        )
    ]
    assert [request.method for request in transport.requests] == ["GET"]


def test_area_without_configured_areas_is_refused(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[json_response(200, [])],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["area:x"]
        )
    finally:
        ctx.close()

    assert result["created"] == []
    assert result["refused"] == [
        (
            "area:x",
            "no areas are configured for this repo; area: labels are only "
            "applied when they already exist",
        )
    ]
    assert [request.method for request in transport.requests] == ["GET"]


def test_existing_area_still_applies_without_configured_areas(
    tmp_path, config_path
):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, [{"name": "area:ops"}]),
            json_response(200, {}),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["area:ops"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["area:ops"]
    assert result["created"] == []
    assert [request.method for request in transport.requests] == ["GET", "POST"]
    assert json.loads(transport.requests[-1].body) == {"labels": ["area:ops"]}


def test_existing_label_with_different_case_is_reused(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, [{"name": "Type:Feature"}]),
            json_response(200, {}),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:feature"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["Type:Feature"]
    assert result["created"] == []
    assert [request.method for request in transport.requests] == ["GET", "POST"]
    assert json.loads(transport.requests[-1].body) == {
        "labels": ["Type:Feature"]
    }


def test_create_422_is_treated_as_already_created(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(422, {"message": "Validation Failed"}),
            json_response(200, [{"name": "type:feature"}]),
            json_response(200, {}),
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:feature"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:feature"]
    assert result["created"] == ["type:feature"]
    assert result["applied"] is True
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
        "GET",
        "POST",
    ]
    assert transport.requests[2].url.split("?")[0].endswith(
        "/repos/example-org/sur9e/labels"
    )
    assert json.loads(transport.requests[-1].body) == {
        "labels": ["type:feature"]
    }


def test_create_422_without_the_label_reraises(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(422, {"message": "Validation Failed"}),
            json_response(200, []),
        ],
    )
    try:
        with pytest.raises(GitHubError) as excinfo:
            labels.apply_requested_labels(
                ctx, "sur9e", 12, ["type:feature"]
            )
    finally:
        ctx.close()

    assert getattr(excinfo.value, "status", None) == 422
    assert [request.method for request in transport.requests] == [
        "GET",
        "POST",
        "GET",
    ]
    assert not any(
        request.method == "POST"
        and request.url.split("?")[0].endswith(
            "/repos/example-org/sur9e/issues/12/labels"
        )
        for request in transport.requests
    )


def test_create_error_other_than_422_is_raised(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=False,
        responses=[
            json_response(200, []),
            json_response(403, {"message": "nope"}),
        ],
    )
    try:
        with pytest.raises(GitHubError) as excinfo:
            labels.apply_requested_labels(
                ctx, "sur9e", 12, ["type:feature"]
            )
    finally:
        ctx.close()

    assert getattr(excinfo.value, "status", None) == 403
    assert [request.method for request in transport.requests] == ["GET", "POST"]


def test_creation_and_apply_are_dry_run_safe(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=True,
        responses=[json_response(200, [])],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:feature"]
        )
    finally:
        ctx.close()

    assert result["accepted"] == ["type:feature"]
    assert result["created"] == ["type:feature"]
    assert result["applied"] is True
    assert result["dry_run"] is True
    assert [request.method for request in transport.requests] == ["GET"]

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == [
        "github.write",
        "github.write",
    ]
    assert lines[0]["summary"] == "create label type:feature on sur9e"
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


def test_human_output_reports_created_lines(tmp_path, config_path, capsys):
    ctx, _ = make_ctx(
        tmp_path,
        config_path,
        dry_run=True,
        responses=[json_response(200, [])],
    )
    try:
        rc = labels.run_cli(
            ctx, "sur9e", 12, ["type:feature"], as_json=False
        )
    finally:
        ctx.close()

    out = capsys.readouterr().out
    assert rc == 0
    assert "would create type:feature (dry-run)" in out
    assert "sur9e#12: would apply type:feature (dry-run)" in out


def test_unknown_prefix_and_status_still_refused():
    decision = labels.classify(
        ["bug", "status:accepted", "component:api"],
        ["type:bug", "status:accepted"],
    )
    assert decision.accepted == []
    reasons = dict(decision.refused)
    assert reasons["bug"] == "only type:, area:, priority: labels are allowed"
    assert reasons["component:api"] == (
        "only type:, area:, priority: labels are allowed"
    )
    assert reasons["status:accepted"] == "status: labels are never applied"
    assert decision.to_create == []


def test_apply_labels_is_dry_run_safe(tmp_path, config_path):
    ctx, transport = make_ctx(
        tmp_path,
        config_path,
        dry_run=True,
        responses=[
            json_response(
                200, [{"name": "type:bug"}, {"name": "area:sync"}]
            )
        ],
    )
    try:
        result = labels.apply_requested_labels(
            ctx, "sur9e", 12, ["type:bug", "area:sync"]
        )
    finally:
        ctx.close()

    assert result["applied"] is True
    assert result["dry_run"] is True
    assert [request.method for request in transport.requests] == ["GET"]

    lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()
    ]
    assert [line["op"] for line in lines] == ["github.write"]
    assert not (tmp_path / "state" / "sync-actions.jsonl").exists()


def test_unmapped_repo_and_bad_number_raise_label_error(tmp_path, config_path):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    ctx = build_context(config)
    try:
        with pytest.raises(labels.LabelError):
            labels.apply_requested_labels(ctx, "not-mapped", 12, ["type:bug"])
        with pytest.raises(labels.LabelError):
            labels.apply_requested_labels(ctx, "sur9e", 0, ["type:bug"])
        with pytest.raises(labels.LabelError):
            labels.apply_requested_labels(ctx, "sur9e", "abc", ["type:bug"])
    finally:
        ctx.close()


class _StubGitHub:
    def __init__(self):
        self.writes = []

    def write(self, *args, **kwargs):
        self.writes.append((args, kwargs))
        return SimpleNamespace(status=0)


class _StubCtx:
    def __init__(self, config, dry_run=True):
        self.config = config
        self.dry_run = dry_run
        self.gh = _StubGitHub()

    def close(self):
        return None


def test_cli_label_subcommand(tmp_path, config_path, monkeypatch, capsys):
    monkeypatch.setattr(
        labels, "fetch_existing_labels", lambda ctx, repo: ["type:bug"]
    )
    monkeypatch.setattr(
        cli, "build_context", lambda config: _StubCtx(config, dry_run=True)
    )
    state_dir = str(tmp_path / "state")

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            state_dir,
            "label",
            "sur9e",
            "12",
            "type:bug",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "sur9e#12: would apply type:bug (dry-run)" in out

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            state_dir,
            "--json",
            "label",
            "sur9e",
            "12",
            "type:bug",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["accepted"] == ["type:bug"]
    assert payload["applied"] is True
    assert payload["dry_run"] is True
    assert payload["number"] == 12
    assert payload["refused"] == []
    assert payload["repo"] == "sur9e"

    rc = cli.main(
        [
            "--config",
            str(config_path),
            "--state-dir",
            state_dir,
            "--json",
            "label",
            "sur9e",
            "12",
            "status:accepted",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["accepted"] == []
    assert payload["applied"] is False
    assert payload["refused"] == [
        {
            "label": "status:accepted",
            "reason": "status: labels are never applied",
        }
    ]
