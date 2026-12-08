"""Feature module: register C4's outside-repo pr-watch reconciler.

``plugins.load_all()`` imports this and calls :func:`register_handlers`, so
``gh-sync reconcile`` runs the pr-watch pass once per 15-minute tick without any
further edit to the C1 core.
"""

from __future__ import annotations

from .. import prwatch, reconcile


def register_handlers() -> None:
    reconcile.register_global_reconciler(prwatch.run)
