from __future__ import annotations

from dataclasses import replace

import pytest

from gh_kanban_sync.gh import GitHub, GitHubError, RateLimited
from gh_kanban_sync.transport import TransportError
from tests.fakes import FakeAuth, FakeTransport, json_response


def make_client(shipped_config, transport, sleeps=None, tokens=("tok-1",)):
    config = replace(
        shipped_config,
        github=replace(
            shipped_config.github,
            app_id=123,
            api_url="https://api.github.com",
            timeout_seconds=5,
        ),
    )
    auth = FakeAuth(tokens=tokens)
    client = GitHub(
        config,
        auth,
        transport=transport,
        installation_id=42,
        sleep=sleeps.append if sleeps is not None else (lambda _s: None),
    )
    return client, auth


def test_pagination_follows_link_header(shipped_config):
    transport = FakeTransport(
        [
            json_response(
                200,
                [{"number": 1}],
                {"Link": '<https://api.github.com/repos/x/issues?page=2>; rel="next"'},
            ),
            json_response(
                200,
                [{"number": 2}],
                {"Link": '<https://api.github.com/repos/x/issues?page=3>; rel="next"'},
            ),
            json_response(200, [{"number": 3}]),
        ]
    )
    client, _ = make_client(shipped_config, transport)

    items = client.get_all("/repos/x/issues", {"per_page": 1})

    assert [item["number"] for item in items] == [1, 2, 3]
    assert transport.call_count == 3
    assert "page=2" in transport.requests[1].url
    assert "page=3" in transport.requests[2].url


def test_get_paginate_returns_merged_response(shipped_config):
    transport = FakeTransport([json_response(200, [{"a": 1}])])
    client, _ = make_client(shipped_config, transport)
    response = client.get("/repos/x/issues", paginate=True)
    assert response.json() == [{"a": 1}]


def test_retries_500_then_succeeds_with_backoff(shipped_config):
    sleeps = []
    transport = FakeTransport([json_response(500, {}), json_response(200, {"ok": True})])
    client, _ = make_client(shipped_config, transport, sleeps=sleeps)

    response = client.get("/repos/x/issues")

    assert response.status == 200
    assert sleeps == [1]
    assert transport.call_count == 2


def test_429_honours_retry_after(shipped_config):
    sleeps = []
    transport = FakeTransport(
        [json_response(429, {}, {"Retry-After": "2"}), json_response(200, {})]
    )
    client, _ = make_client(shipped_config, transport, sleeps=sleeps)

    client.get("/repos/x/issues")

    assert sleeps == [2]
    assert transport.call_count == 2


def test_403_rate_limit_raises_with_reset(shipped_config):
    transport = FakeTransport(
        [
            json_response(
                403,
                {"message": "API rate limit exceeded"},
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000123"},
            )
        ]
    )
    client, _ = make_client(shipped_config, transport)

    with pytest.raises(RateLimited) as excinfo:
        client.get("/repos/x/issues")

    assert excinfo.value.reset_at == 1_700_000_123
    assert client.last_rate_limit == {
        "limit": None,
        "remaining": 0,
        "reset": 1_700_000_123,
    }


def test_401_invalidates_and_retries_once(shipped_config):
    transport = FakeTransport([json_response(401, {}), json_response(200, {"ok": True})])
    client, auth = make_client(
        shipped_config, transport, tokens=("tok-1", "tok-2")
    )

    response = client.get("/repos/x/issues")

    assert response.status == 200
    assert auth.invalidated == [42]
    assert auth.token_calls == [42, 42]
    assert transport.requests[0].headers["Authorization"] == "Bearer tok-1"
    assert transport.requests[1].headers["Authorization"] == "Bearer tok-2"


def test_second_401_raises(shipped_config):
    transport = FakeTransport([json_response(401, {}), json_response(401, {})])
    client, auth = make_client(
        shipped_config, transport, tokens=("tok-1", "tok-2")
    )

    with pytest.raises(GitHubError) as excinfo:
        client.get("/repos/x/issues")

    assert excinfo.value.status == 401
    assert auth.invalidated == [42]


def test_request_headers_use_installation_token_not_jwt(shipped_config):
    transport = FakeTransport([json_response(200, {})])
    client, _ = make_client(shipped_config, transport)

    client.get("/repos/x/issues")

    headers = transport.requests[0].headers
    assert headers["Authorization"] == "Bearer tok-1"
    assert headers["User-Agent"] == "gh-kanban-sync"


def test_error_message_contains_method_path_status_only(shipped_config):
    transport = FakeTransport([json_response(404, {"message": "nope"})])
    client, _ = make_client(shipped_config, transport)
    with pytest.raises(GitHubError) as excinfo:
        client.get("/repos/x/issues")
    message = str(excinfo.value)
    assert "GET" in message
    assert "/repos/x/issues" in message
    assert "404" in message
    assert "tok-1" not in message


def test_write_requires_context(shipped_config):
    client, _ = make_client(shipped_config, FakeTransport([]))
    with pytest.raises(RuntimeError):
        client.write("POST", "/x", {}, summary="write")


def _timeout(*_args, **_kwargs):
    raise TransportError(
        "network error for GET https://api.github.com/repos/x/issues: "
        "[Errno 60] Operation timed out"
    )


def test_get_retries_transport_error_then_succeeds(shipped_config):
    """A single DNS/timeout blip must not fail the caller's whole pass."""
    sleeps: list = []
    transport = FakeTransport([_timeout, json_response(200, {"ok": True})])
    client, _ = make_client(shipped_config, transport, sleeps=sleeps)

    resp = client.get("/repos/x/issues")

    assert resp.json() == {"ok": True}
    assert transport.call_count == 2
    assert sleeps == [1]


def test_get_raises_after_transport_retries_exhausted(shipped_config):
    sleeps: list = []
    transport = FakeTransport([_timeout, _timeout, _timeout])
    client, _ = make_client(shipped_config, transport, sleeps=sleeps)

    with pytest.raises(TransportError) as excinfo:
        client.get("/repos/x/issues")

    assert "Operation timed out" in str(excinfo.value)
    assert transport.call_count == 3
    assert sleeps == [1, 2]


def test_write_is_never_retried_after_transport_error(shipped_config):
    """A lost write response does not prove the write failed; never duplicate it."""
    transport = FakeTransport([_timeout])
    client, _ = make_client(shipped_config, transport)
    executed: list = []

    def fake_act(operation, repo, summary, payload, fn):
        executed.append(fn())

        class _Result:
            executed = True

        return _Result()

    client.bind_context(type("Ctx", (), {"act": staticmethod(fake_act)})())

    with pytest.raises(TransportError):
        client.write("POST", "/repos/x/issues/1/comments", {"body": "hi"}, summary="c")

    assert transport.call_count == 1


def test_bot_login_uses_the_configured_login_without_a_request(shipped_config):
    config = replace(
        shipped_config,
        github=replace(
            shipped_config.github, bot_login="example-app[bot]"
        ),
    )
    transport = FakeTransport([])
    client, _ = make_client(config, transport)

    assert client.bot_login() == "example-app[bot]"
    assert transport.call_count == 0


def test_bot_login_derives_the_slug_once_and_caches_it(shipped_config):
    transport = FakeTransport(
        [json_response(200, {"slug": "example-app"})]
    )
    client, _ = make_client(shipped_config, transport)

    assert client.bot_login() == "example-app[bot]"
    assert transport.call_count == 1
    assert transport.requests[0].method == "GET"
    assert transport.requests[0].url.endswith("/app")
    assert client.bot_login() == "example-app[bot]"
    assert transport.call_count == 1


def test_bot_login_failure_returns_none_and_is_cached(shipped_config):
    transport = FakeTransport(
        [json_response(403, {"message": "forbidden"})]
    )
    client, _ = make_client(shipped_config, transport)

    assert client.bot_login() is None
    assert client.bot_login() is None
    assert transport.call_count == 1
