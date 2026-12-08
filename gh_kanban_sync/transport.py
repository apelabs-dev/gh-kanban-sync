"""HTTP transport seam.

The engine only needs a tiny surface so tests can substitute a fake. A
Response is always returned (including for HTTP error statuses) so the GitHub
client owns policy decisions such as retries and rate limits.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, runtime_checkable


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""

    def header(self, name: str, default: Optional[str] = None) -> Optional[str]:
        """Case-insensitive header lookup."""
        if name in self.headers:
            return self.headers[name]
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return default

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


@runtime_checkable
class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: Optional[dict] = None,
        body: Optional[bytes] = None,
        timeout: float = 20,
    ) -> Response:
        ...


class UrllibTransport:
    """Stdlib transport. Never raises for HTTP error statuses."""

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[dict] = None,
        body: Optional[bytes] = None,
        timeout: float = 20,
    ) -> Response:
        req = urllib.request.Request(
            url, data=body, headers=dict(headers or {}), method=method.upper()
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(
                    status=int(getattr(resp, "status", resp.getcode())),
                    headers=dict(resp.headers.items()),
                    body=resp.read(),
                )
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            return Response(
                status=int(exc.code),
                headers=dict(exc.headers.items()) if exc.headers else {},
                body=payload,
            )
        except urllib.error.URLError as exc:
            raise TransportError("network error for %s %s: %s" % (method, url, exc.reason))


class TransportError(Exception):
    """Transport-level failure (DNS, connection, timeout)."""


def build_url(base: str, path: str, params: Optional[dict] = None) -> str:
    url = base.rstrip("/") + "/" + path.lstrip("/")
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            sep = "&" if "?" in url else "?"
            url = url + sep + urllib.parse.urlencode(clean, doseq=True)
    return url
