"""GitHub API client.

Reads go through ``get`` / ``get_all``. Every mutating request must go through
:meth:`GitHub.write`, which delegates to the Context's :func:`actions.act`
gate. That is the only way the client can write, which is what makes DRY_RUN
inert by construction.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

from .auth import AuthError
from .transport import Response, Transport, TransportError, UrllibTransport, build_url

RETRY_STATUSES = {500, 502, 503, 504}
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1, 2, 4)
# Network failures (DNS, refused connection, read timeout) are retried only for
# these: for a write, a lost response does not prove the write did not happen,
# so a retry could duplicate a comment, card or check run.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def is_own_bot_comment(item, bot_login: Optional[str]) -> bool:
    """True when *item* was written by this App's own bot account.

    ``bot_login`` is ``<app-slug>[bot]``. When it is unknown (empty/None) fall
    back to the historical heuristic: any account GitHub types as a Bot.
    """
    if not isinstance(item, dict):
        return False
    user = item.get("user")
    if not isinstance(user, dict):
        return False
    if user.get("type") != "Bot":
        return False
    if not bot_login:
        return True
    login = user.get("login")
    if not isinstance(login, str):
        return False
    return login.strip().lower() == str(bot_login).strip().lower()


class GitHubError(Exception):
    """GitHub returned a non-retryable error status."""

    def __init__(self, method: str, path: str, status: int, message: str = "") -> None:
        self.method = method
        self.path = path
        self.status = status
        super().__init__(
            "GitHub %s %s -> %s%s"
            % (method, path, status, (": " + message) if message else "")
        )


class RateLimited(GitHubError):
    def __init__(self, method: str, path: str, reset_at: Optional[int]) -> None:
        self.reset_at = reset_at
        super().__init__(
            method,
            path,
            403,
            "rate limited (reset at %s)" % (reset_at,),
        )


class GitHub:
    def __init__(
        self,
        config,
        auth,
        transport: Optional[Transport] = None,
        installation_id: Optional[int] = None,
        sleep=time.sleep,
        log=None,
    ) -> None:
        self.config = config
        self.auth = auth
        self.transport = transport or UrllibTransport()
        self.api_url = config.github.api_url.rstrip("/")
        self.timeout = config.github.timeout_seconds
        self.sleep = sleep
        self.log = log
        self._installation_id = (
            int(installation_id)
            if installation_id is not None
            else config.installation_id
        )
        self.last_rate_limit: Optional[dict] = None
        self._ctx = None
        self._bot_login: Optional[str] = None
        self._bot_login_resolved = False

    # -- context binding (for write gate) ----------------------------
    def bind_context(self, ctx) -> None:
        self._ctx = ctx

    # -- auth helpers ------------------------------------------------
    def _ensure_installation_id(self) -> int:
        if self._installation_id is not None:
            return self._installation_id
        resp = self._request("GET", "/app/installations", auth_kind="jwt")
        data = resp.json() or []
        if not isinstance(data, list) or not data:
            raise AuthError("GitHub App has no installations")
        chosen = None
        org = getattr(self.config, "org", None)
        for item in data:
            account = (item.get("account") or {}).get("login")
            if org and account == org:
                chosen = item
                break
        chosen = chosen or data[0]
        self._installation_id = int(chosen["id"])
        return self._installation_id

    def _token(self) -> str:
        installation_id = self._ensure_installation_id()
        return self.auth.installation_token(installation_id)["token"]

    def _headers(self, auth_kind: str) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "gh-kanban-sync",
        }
        if auth_kind == "jwt":
            headers["Authorization"] = "Bearer " + self.auth.jwt()
        elif auth_kind == "token":
            headers["Authorization"] = "Bearer " + self._token()
        return headers

    # -- request core ------------------------------------------------
    def _record_rate_limit(self, resp: Response) -> None:
        limit = resp.header("X-RateLimit-Limit")
        remaining = resp.header("X-RateLimit-Remaining")
        reset = resp.header("X-RateLimit-Reset")
        if limit is None and remaining is None and reset is None:
            return

        def _int(value):
            try:
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        self.last_rate_limit = {
            "limit": _int(limit),
            "remaining": _int(remaining),
            "reset": _int(reset),
        }

    def _request(
        self,
        method: str,
        path_or_url: str,
        params: Optional[dict] = None,
        *,
        body: Optional[bytes] = None,
        extra_headers: Optional[dict] = None,
        auth_kind: str = "token",
        absolute: bool = False,
    ) -> Response:
        url = (
            path_or_url
            if absolute
            else build_url(self.api_url, path_or_url, params)
        )
        display = path_or_url
        attempt = 0
        token_retried = False
        retryable_method = method.upper() in IDEMPOTENT_METHODS

        while True:
            headers = self._headers(auth_kind)
            if extra_headers:
                headers.update(extra_headers)
            try:
                resp = self.transport.request(
                    method, url, headers=headers, body=body, timeout=self.timeout
                )
            except TransportError as exc:
                # A one-off DNS blip or read timeout must not fail a whole
                # reconcile pass: retry an idempotent request on the same
                # backoff schedule as a 5xx, then surface the real error.
                if not retryable_method or attempt + 1 >= MAX_ATTEMPTS:
                    raise
                delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                if self.log:
                    self.log.debug(
                        "retrying GitHub request after transport error",
                        extra={"event": "github.retry", "reason": str(exc)},
                    )
                self.sleep(delay)
                attempt += 1
                continue
            self._record_rate_limit(resp)

            if resp.status == 401 and auth_kind == "token" and not token_retried:
                installation_id = self._ensure_installation_id()
                self.auth.invalidate(installation_id)
                token_retried = True
                continue

            if (
                resp.status == 403
                and (resp.header("X-RateLimit-Remaining") or "").strip() == "0"
            ):
                reset = resp.header("X-RateLimit-Reset")
                try:
                    reset_at = int(reset) if reset is not None else None
                except ValueError:
                    reset_at = None
                raise RateLimited(method, display, reset_at)

            retryable = resp.status in RETRY_STATUSES or resp.status == 429
            if retryable:
                if attempt + 1 >= MAX_ATTEMPTS:
                    raise GitHubError(method, display, resp.status, "retries exhausted")
                retry_after = resp.header("Retry-After")
                if retry_after is not None:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                else:
                    delay = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
                if self.log:
                    self.log.debug(
                        "retrying GitHub request",
                        extra={"event": "github.retry"},
                    )
                self.sleep(delay)
                attempt += 1
                continue

            if resp.status >= 400:
                raise GitHubError(method, display, resp.status)
            return resp

    # -- read API ----------------------------------------------------
    def get(self, path: str, params: Optional[dict] = None, *, paginate: bool = False):
        if not paginate:
            return self._request("GET", path, params)
        items = self.get_all(path, params)
        return Response(
            status=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps(items).encode("utf-8"),
        )

    def get_all(self, path: str, params: Optional[dict] = None) -> list:
        items: list = []
        first_url = build_url(self.api_url, path, params)
        url: Optional[str] = first_url
        while url:
            resp = self._request("GET", url, auth_kind="token", absolute=True)
            data = resp.json()
            if isinstance(data, list):
                items.extend(data)
            elif data is not None:
                items.append(data)
            link = resp.header("Link") or ""
            match = _NEXT_LINK.search(link)
            url = match.group(1) if match else None
        return items

    def app_permissions(self) -> dict:
        """The App's own permission map (``GET /app`` with a JWT). Read-only."""
        resp = self._request("GET", "/app", auth_kind="jwt")
        data = resp.json() or {}
        if not isinstance(data, dict):
            return {}
        permissions = data.get("permissions")
        return permissions if isinstance(permissions, dict) else {}

    def bot_login(self) -> Optional[str]:
        """This App's own bot login (`<slug>[bot]`), or None when unknown."""
        if self._bot_login_resolved:
            return self._bot_login
        configured = getattr(self.config.github, "bot_login", "")
        if configured:
            self._bot_login = configured
            self._bot_login_resolved = True
            return configured
        try:
            resp = self._request("GET", "/app", auth_kind="jwt")
            data = resp.json() or {}
            slug = data.get("slug") if isinstance(data, dict) else None
            if isinstance(slug, str) and slug.strip():
                self._bot_login = "%s[bot]" % slug.strip()
                self._bot_login_resolved = True
                return self._bot_login
            self._bot_login = None
        except Exception as exc:
            if self.log:
                self.log.debug(
                    "GitHub /app slug lookup failed",
                    extra={
                        "event": "github.bot_login_failed",
                        "reason": str(exc),
                    },
                )
            self._bot_login = None
        self._bot_login_resolved = True
        return None

    # -- write API (always through Context.act) ----------------------
    def write(
        self,
        method: str,
        path: str,
        payload: Any,
        *,
        operation: str = "github.write",
        summary: str,
        meta: Optional[dict] = None,
    ) -> Response:
        if self._ctx is None:
            raise RuntimeError(
                "GitHub.write requires a Context; call build_context() or bind_context()"
            )
        meta = meta or {}
        repo = meta.get("repo")
        action_payload = {"method": method.upper(), "path": path, "payload": payload}

        def _do_write() -> Response:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            return self._request(
                method.upper(),
                path,
                body=body,
                extra_headers={"Content-Type": "application/json"},
            )

        result = self._ctx.act(
            operation,
            repo=repo,
            summary=summary,
            payload=action_payload,
            fn=_do_write,
        )
        if result.executed:
            return result.result
        return Response(
            status=0,
            headers={"X-Dry-Run": "1"},
            body=json.dumps({"dry_run": True}).encode("utf-8"),
        )
