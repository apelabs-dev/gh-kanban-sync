"""C5 feature registration: new-repository discovery.

Discovery is registered as a reconciler under kind ``"issue"`` because
``reconcile.register_reconciler`` only accepts ``"issue"``/``"pr"`` and the
check is per-repository (run once for each active repo), not per issue.
"""

from __future__ import annotations

from .. import discovery, reconcile, router


def register_handlers() -> None:
    router.register("repository", discovery.handle_repository)
    router.register(
        "installation_repositories", discovery.handle_installation_repositories
    )
    reconcile.register_reconciler("issue", discovery.discovery_reconciler)
