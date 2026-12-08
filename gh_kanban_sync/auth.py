"""GitHub App authentication: RS256 JWT -> installation access token.

PyJWT and cryptography are imported lazily inside :meth:`AppAuth.jwt` so the
CLI remains importable on a bare Python 3.9 that has neither package. Key
material is read from disk at call time and is never stored on the instance,
logged, or included in ``repr``.
"""

from __future__ import annotations

import threading
import time
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .transport import Response, Transport, build_url


class AuthConfigError(Exception):
    """Authentication is misconfigured (missing dependency, unreadable key)."""


class AuthError(Exception):
    """GitHub rejected the App JWT or token exchange."""


_JWT_TTL = 540
_JWT_BACKDATE = 60
_REFRESH_MARGIN = 300


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_expiry(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class AppAuth:
    def __init__(
        self,
        app_id: int,
        private_key_path: Any,
        transport: Transport,
        clock=time.time,
        api_url: str = "https://api.github.com",
    ) -> None:
        self.app_id = int(app_id)
        self.private_key_path = Path(private_key_path).expanduser()
        self.transport = transport
        self.clock = clock
        self.api_url = api_url.rstrip("/")
        self._lock = threading.Lock()
        self._tokens: dict[int, tuple[str, datetime]] = {}

    def __repr__(self) -> str:
        return "AppAuth(app_id=%r, private_key_path=%r, key=<redacted>)" % (
            self.app_id,
            str(self.private_key_path),
        )

    # -- JWT ----------------------------------------------------------
    def _read_key(self) -> bytes:
        try:
            return self.private_key_path.read_bytes()
        except FileNotFoundError:
            raise AuthConfigError(
                "GitHub App private key not found at %s" % self.private_key_path
            )
        except OSError as exc:
            raise AuthConfigError(
                "cannot read GitHub App private key at %s: %s"
                % (self.private_key_path, exc.strerror or exc.__class__.__name__)
            )

    def jwt(self) -> str:
        try:
            import jwt as pyjwt
        except ImportError as exc:
            raise AuthConfigError(
                "PyJWT is required for GitHub App auth; install with "
                "'pip install PyJWT cryptography'; running under %s"
                % sys.executable
            ) from exc
        try:
            import cryptography  # noqa: F401
        except ImportError as exc:
            raise AuthConfigError(
                "cryptography is required for GitHub App auth; install with "
                "'pip install PyJWT cryptography'; running under %s"
                % sys.executable
            ) from exc

        key_bytes = self._read_key()
        now = int(self.clock())
        claims = {
            "iat": now - _JWT_BACKDATE,
            "exp": now + _JWT_TTL,
            "iss": str(self.app_id),
        }
        try:
            return pyjwt.encode(claims, key_bytes, algorithm="RS256")
        except Exception as exc:
            raise AuthConfigError(
                "could not sign GitHub App JWT; the private key may be invalid: %s"
                % exc.__class__.__name__
            ) from exc

    # -- installation tokens -----------------------------------------
    def installation_token(self, installation_id: int) -> dict:
        installation_id = int(installation_id)
        now = self.clock()
        with self._lock:
            cached = self._tokens.get(installation_id)
            if cached is not None:
                token, expires_at = cached
                if now < expires_at.timestamp() - _REFRESH_MARGIN:
                    return {"token": token, "expires_at": expires_at}

        token, expires_at = self._fetch_token(installation_id)
        with self._lock:
            self._tokens[installation_id] = (token, expires_at)
        return {"token": token, "expires_at": expires_at}

    def _fetch_token(self, installation_id: int) -> tuple[str, datetime]:
        url = build_url(
            self.api_url, "/app/installations/%s/access_tokens" % installation_id
        )
        headers = {
            "Authorization": "Bearer " + self.jwt(),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "gh-kanban-sync",
        }
        resp: Response = self.transport.request("POST", url, headers=headers, timeout=20)
        if not (200 <= resp.status < 300):
            raise AuthError(
                "installation token request failed: POST %s -> %s"
                % (url, resp.status)
            )
        data = resp.json() or {}
        token = data.get("token")
        expires_raw = data.get("expires_at")
        if not token or not expires_raw:
            raise AuthError("installation token response missing token/expires_at")
        return str(token), _parse_expiry(str(expires_raw))

    def invalidate(self, installation_id: int) -> None:
        with self._lock:
            self._tokens.pop(int(installation_id), None)
