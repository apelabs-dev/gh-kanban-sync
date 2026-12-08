from __future__ import annotations

import hashlib
import hmac
import io
import json

import pytest

from gh_kanban_sync import router, webhook
from gh_kanban_sync.config import load_config, with_overrides


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()


def _authoritative(raw: str, *, event="issues", delivery="d-1", secret="s3cr3t"):
    return webhook.envelope_from_stdin(
        raw,
        env={},
        event=event,
        delivery_id=delivery,
        secret=secret,
        signature=_sign(secret, raw.encode("utf-8")),
        require_authoritative=True,
    )


@pytest.fixture
def fixture_raw(repo_root):
    return (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )


def test_event_names():
    assert webhook.EVENT_NAMES == (
        "issues",
        "pull_request",
        "issue_comment",
        "repository",
        "installation_repositories",
    )


def test_derive_event():
    assert webhook.derive_event({"issue": {"number": 1}}) == "issues"
    assert (
        webhook.derive_event(
            {
                "action": "created",
                "issue": {"number": 1, "pull_request": {}},
                "comment": {"id": 2, "body": "@hermes-review status"},
            }
        )
        == "issue_comment"
    )
    assert webhook.derive_event({"pull_request": {"number": 1}}) == "pull_request"
    assert webhook.derive_event({"repositories_added": []}) == (
        "installation_repositories"
    )
    assert webhook.derive_event({"repositories_removed": []}) == (
        "installation_repositories"
    )
    assert (
        webhook.derive_event(
            {"action": "created", "repository": {"full_name": "x/y"}}
        )
        == "repository"
    )
    assert webhook.derive_event({"action": "created"}) == "unknown"
    assert webhook.derive_event([]) == "unknown"


def test_verify_signature_valid_and_failures(fixture_raw):
    body = fixture_raw.encode("utf-8")
    secret = "s3cr3t"
    header = _sign(secret, body)

    assert webhook.verify_signature(secret, body, header) is True
    assert webhook.verify_signature(secret, body + b" ", header) is False
    assert webhook.verify_signature("other", body, header) is False
    assert webhook.verify_signature(secret, body, None) is False
    assert webhook.verify_signature(secret, body, "") is False
    assert webhook.verify_signature(secret, body, "md5=deadbeef") is False
    assert webhook.verify_signature(secret, body, "sha256=") is False
    assert webhook.verify_signature(secret, body, "sha256=zzzz") is False
    assert webhook.verify_signature("", body, header) is False


def test_envelope_derives_event_and_synthetic_id_is_not_authoritative(fixture_raw):
    first = webhook.envelope_from_stdin(fixture_raw, env={})
    second = webhook.envelope_from_stdin(fixture_raw, env={})

    assert first.event == "issues"
    assert first.delivery_id.startswith("syn:")
    assert first.delivery_id == second.delivery_id
    assert first.source == "hermes-route"
    assert first.signature_verified is False
    assert first.authoritative is False
    assert first.payload["issue"]["number"] == 12


def test_envelope_delivery_precedence(fixture_raw):
    assert (
        webhook.envelope_from_stdin(
            fixture_raw, env={"GH_DELIVERY_ID": "env-1", "X_GITHUB_DELIVERY": "env-2"}
        ).delivery_id
        == "env-1"
    )
    assert (
        webhook.envelope_from_stdin(
            fixture_raw, env={"X_GITHUB_DELIVERY": "env-2"}
        ).delivery_id
        == "env-2"
    )
    assert (
        webhook.envelope_from_stdin(
            fixture_raw, env={"GH_DELIVERY_ID": "env-1"}, delivery_id="explicit"
        ).delivery_id
        == "explicit"
    )


def test_envelope_hmac_source_and_authoritative(fixture_raw):
    envelope = _authoritative(fixture_raw)
    assert envelope.signature_verified is True
    assert envelope.source == "hmac"
    assert envelope.authoritative is True

    with pytest.raises(webhook.MissingMetadata):
        webhook.envelope_from_stdin(
            fixture_raw,
            env={},
            event="issues",
            delivery_id="d",
            secret="s3cr3t",
            signature="sha256=00",
        )


def test_envelope_requires_secret_and_signature_together(fixture_raw):
    with pytest.raises(webhook.MissingMetadata):
        webhook.envelope_from_stdin(fixture_raw, env={}, secret="s3cr3t")
    with pytest.raises(webhook.MissingMetadata):
        webhook.envelope_from_stdin(
            fixture_raw, env={}, signature="sha256=00"
        )


def test_envelope_rejects_bad_json():
    with pytest.raises(ValueError):
        webhook.envelope_from_stdin("{not json", env={})
    with pytest.raises(ValueError):
        webhook.envelope_from_stdin("[1, 2]", env={})


def test_run_envelope_refuses_non_authoritative_envelope(
    tmp_path, config_path, fixture_raw
):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    envelope = webhook.envelope_from_stdin(fixture_raw, env={})
    with pytest.raises(webhook.MissingMetadata):
        webhook.run_envelope(envelope, config)


def test_authoritative_same_delivery_is_suppressed(
    tmp_path, config_path, fixture_raw
):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    seen = []

    def handler(ctx, payload):
        seen.append(payload["issue"]["number"])

    router.register("issues", handler)
    envelope = _authoritative(fixture_raw, delivery="same-delivery")

    first = webhook.run_envelope(envelope, config)
    second = webhook.run_envelope(envelope, config)

    assert first["status"] == "handled"
    assert second["status"] == "duplicate"
    assert seen == [12]


def test_authoritative_distinct_ids_same_body_are_not_collapsed(
    tmp_path, config_path, fixture_raw
):
    config = with_overrides(
        load_config(config_path), dry_run=True, state_dir=tmp_path / "state"
    )
    seen = []

    def handler(ctx, payload):
        seen.append(payload["issue"]["number"])

    router.register("issues", handler)

    first = webhook.run_envelope(
        _authoritative(fixture_raw, delivery="delivery-a"), config
    )
    second = webhook.run_envelope(
        _authoritative(fixture_raw, delivery="delivery-b"), config
    )

    assert first["status"] == "handled"
    assert second["status"] == "handled"
    assert seen == [12, 12]


def test_main_is_silent_and_routes_fixture(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    seen = []
    router.register("issues", lambda ctx, payload: seen.append(payload["issue"]["number"]))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        [
            "--event",
            "issues",
            "--delivery",
            "d-main",
            "--secret",
            "s3cr3t",
            "--signature",
            _sign("s3cr3t", raw.encode("utf-8")),
        ],
        stdin=io.StringIO(raw),
    )

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert seen == [12]


def test_main_json_prints_result(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    router.register("issues", lambda ctx, payload: None)

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        [
            "--json",
            "--event",
            "issues",
            "--delivery",
            "d-json",
            "--secret",
            "s3cr3t",
            "--signature",
            _sign("s3cr3t", raw.encode("utf-8")),
        ],
        stdin=io.StringIO(raw),
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["status"] == "handled"
    assert payload["event"] == "issues"
    assert payload["handlers_run"] == 1
    assert payload["delivery_id"] == "d-json"


def test_route_without_transport_env_fails_closed(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    """A Hermes build without the H1 env vars is detected and refused."""
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for name in (
        "HERMES_WEBHOOK_EVENT_TYPE",
        "HERMES_WEBHOOK_DELIVERY_ID",
        "HERMES_WEBHOOK_DELIVERY_ID_SOURCE",
        "GH_DELIVERY_ID",
        "X_GITHUB_DELIVERY",
    ):
        monkeypatch.delenv(name, raising=False)

    # No board runner may be touched at all on the fail-closed path.
    def _boom(*args, **kwargs):
        raise AssertionError("board runner called while failing closed")

    monkeypatch.setattr("gh_kanban_sync.kanban._default_runner", _boom)

    seen = []
    router.register("issues", lambda ctx, payload: seen.append(payload))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out == ""
    assert "no authenticated transport metadata" in captured.err
    assert "HERMES_WEBHOOK_EVENT_TYPE" in captured.err
    assert "HERMES_WEBHOOK_DELIVERY_ID" in captured.err
    assert "BLOCKED" not in captured.err
    assert seen == []


def test_route_with_hermes_env_dispatches_and_dedupes_on_literal_delivery_id(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_WEBHOOK_EVENT_TYPE", "issues")
    literal = "1a2b3c4d-5e6f-4a7b-8c9d-gh-delivery"
    monkeypatch.setenv("HERMES_WEBHOOK_DELIVERY_ID", literal)

    seen = []
    router.register(
        "issues", lambda ctx, payload: seen.append(payload["issue"]["number"])
    )

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert seen == [12]

    from gh_kanban_sync.state import State

    store = State(tmp_path / "state" / "state.db")
    try:
        last = store.last_delivery()
    finally:
        store.close()
    assert last["delivery_id"] == literal

    second = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()
    assert second == 0
    assert captured.out == ""
    assert seen == [12]


def test_route_stdout_stays_empty_when_a_handler_notifies(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_WEBHOOK_EVENT_TYPE", "issues")
    monkeypatch.setenv(
        "HERMES_WEBHOOK_DELIVERY_ID", "notify-delivery-1"
    )

    def handler(ctx, payload):
        ctx.notify("dev", "handler ping from the route")

    router.register("issues", handler)

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.out == ""

    records = [
        json.loads(line)
        for line in (tmp_path / "state" / "dry-run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    sends = [row for row in records if row["op"] == "discord.send"]
    assert any("handler ping from the route" in row["payload"]["text"] for row in sends)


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


def _clear_hermes_env(monkeypatch):
    for name in (
        "HERMES_WEBHOOK_EVENT_TYPE",
        "HERMES_WEBHOOK_DELIVERY_ID",
        "HERMES_WEBHOOK_DELIVERY_ID_SOURCE",
        "GH_DELIVERY_ID",
        "X_GITHUB_DELIVERY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_bad_hmac_without_env_does_not_note_missing_transport(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    """A failed signature is not a 'no webhook env' condition."""
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(state_dir))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    _clear_hermes_env(monkeypatch)

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        ["--secret", "s3cr3t", "--signature", "sha256=deadbeef"],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert captured.out == ""
    assert "HMAC signature verification failed" in captured.err
    assert _discord_sends(state_dir) == []


def test_missing_transport_env_notes_once_and_only_once(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    state_dir = tmp_path / "state"
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(state_dir))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    _clear_hermes_env(monkeypatch)

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "no authenticated transport metadata" in captured.err

    sends = _discord_sends(state_dir)
    assert len(sends) == 1
    assert "webhook-env" in sends[0]["payload"]["text"]

    second = webhook.main([], stdin=io.StringIO(raw))
    captured = capsys.readouterr()
    assert second == 2
    assert captured.out == ""
    assert len(_discord_sends(state_dir)) == 1


def test_main_secret_without_signature_is_rejected(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        ["--event", "issues", "--delivery", "d", "--secret", "s3cr3t"],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "--secret and --signature" in captured.err


def test_main_signature_without_secret_is_rejected(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        ["--event", "issues", "--delivery", "d", "--signature", "sha256=00"],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "--secret and --signature" in captured.err


def test_main_hmac_failure_is_rejected(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        [
            "--event",
            "issues",
            "--delivery",
            "d",
            "--secret",
            "s3cr3t",
            "--signature",
            "sha256=deadbeef",
        ],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()
    assert rc != 0
    assert captured.out == ""
    assert "signature verification failed" in captured.err


def test_main_blank_secret_fails_closed(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        [
            "--event",
            "issues",
            "--delivery",
            "d",
            "--secret",
            "",
            "--signature",
            "sha256=00",
        ],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "verification failed" in captured.err


def test_main_bad_json_never_raises(tmp_path, config_path, monkeypatch, capsys):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    rc = webhook.main([], stdin=io.StringIO("{broken"))
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err.strip()


def test_main_never_prints_the_secret(
    tmp_path, config_path, repo_root, monkeypatch, capsys
):
    monkeypatch.setenv("GH_SYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    raw = (repo_root / "tests" / "fixtures" / "issues_event.json").read_text(
        encoding="utf-8"
    )
    rc = webhook.main(
        [
            "--event",
            "issues",
            "--delivery",
            "d",
            "--secret",
            "top-secret-value",
            "--signature",
            "sha256=00",
        ],
        stdin=io.StringIO(raw),
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "top-secret-value" not in captured.out
    assert "top-secret-value" not in captured.err
