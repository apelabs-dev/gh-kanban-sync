"""Feature registration for the issue lifecycle (C2)."""

from __future__ import annotations

from .. import issues, router


def register_handlers() -> None:
    if router.registered().get("issues"):
        return
    issues.register_handlers()
