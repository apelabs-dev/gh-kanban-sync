from __future__ import annotations

from datetime import datetime, timezone

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from gh_kanban_sync.auth import AppAuth, AuthConfigError
from tests.fakes import FakeTransport, json_response


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture(scope="module")
def key_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("key") / "app.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return path


def token_response(token: str, expires_epoch: int):
    return json_response(201, {"token": token, "expires_at": _iso(expires_epoch)})


def test_jwt_claims(key_path):
    clock = Clock(1_700_000_000)
    auth = AppAuth(1234, key_path, FakeTransport(), clock=clock)
    token = auth.jwt()
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["iss"] == "1234"
    assert abs(claims["iat"] - (clock.value - 60)) <= 5
    assert claims["exp"] - claims["iat"] <= 600
    assert claims["exp"] - claims["iat"] == 600


def test_token_request_url_and_bearer_jwt(key_path):
    clock = Clock(1_700_000_000)
    transport = FakeTransport([token_response("inst-token", 1_700_003_600)])
    auth = AppAuth(1234, key_path, transport, clock=clock, api_url="https://api.github.com")

    result = auth.installation_token(42)

    assert result["token"] == "inst-token"
    assert result["expires_at"].tzinfo is not None
    assert transport.call_count == 1
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url == "https://api.github.com/app/installations/42/access_tokens"
    expected = "Bearer " + auth.jwt()
    assert request.headers["Authorization"] == expected
    assert request.headers["Accept"] == "application/vnd.github+json"


def test_token_is_cached(key_path):
    clock = Clock(1_700_000_000)
    transport = FakeTransport([token_response("inst-token", 1_700_003_600)])
    auth = AppAuth(1, key_path, transport, clock=clock)

    first = auth.installation_token(42)
    second = auth.installation_token(42)

    assert first["token"] == second["token"] == "inst-token"
    assert transport.call_count == 1


def test_token_refreshes_inside_refresh_margin(key_path):
    start = 1_700_000_000
    clock = Clock(start)
    transport = FakeTransport(
        [
            token_response("old-token", start + 3600),
            token_response("new-token", start + 7200),
        ]
    )
    auth = AppAuth(1, key_path, transport, clock=clock)

    assert auth.installation_token(42)["token"] == "old-token"
    clock.value = start + 3600 - 300  # exactly at expires_at - 300
    assert auth.installation_token(42)["token"] == "new-token"
    assert transport.call_count == 2


def test_invalidate_forces_refetch(key_path):
    start = 1_700_000_000
    clock = Clock(start)
    transport = FakeTransport(
        [token_response("one", start + 3600), token_response("two", start + 3600)]
    )
    auth = AppAuth(1, key_path, transport, clock=clock)

    auth.installation_token(42)
    auth.invalidate(42)
    assert auth.installation_token(42)["token"] == "two"
    assert transport.call_count == 2


def test_unreadable_key_raises_without_key_material(tmp_path):
    auth = AppAuth(1, tmp_path / "missing.pem", FakeTransport())
    with pytest.raises(AuthConfigError) as excinfo:
        auth.jwt()
    message = str(excinfo.value)
    assert "PRIVATE KEY" not in message
    assert "missing.pem" in message


def test_repr_has_no_key_material(key_path):
    auth = AppAuth(1, key_path, FakeTransport())
    text = repr(auth)
    assert "PRIVATE KEY" not in text
    assert "redacted" in text


def test_auth_error_does_not_echo_token(key_path):
    clock = Clock(1_700_000_000)
    transport = FakeTransport([json_response(401, {"message": "bad credentials"})])
    auth = AppAuth(1, key_path, transport, clock=clock)
    with pytest.raises(Exception) as excinfo:
        auth.installation_token(42)
    assert "inst-token" not in str(excinfo.value)
    assert "401" in str(excinfo.value)
