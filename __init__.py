"""Hermes directory plugin entry point.

The repo root *is* the plugin directory: Hermes imports this file as the
package (``submodule_search_locations=[<repo root>]``), so only relative
imports work from here. ``from gh_kanban_sync...`` would fail because the repo
root is the package, not an entry on ``sys.path``.

The actual registration logic lives in :mod:`gh_kanban_sync.plugin` so the
engine stays a plain, importable package for the CLI and the test suite.
"""

from __future__ import annotations

if __package__:
    # Hermes imports this file as the package; only relative imports work.
    from .gh_kanban_sync.plugin import register
else:  # pragma: no cover - pytest imports a repo-root __init__.py bare
    # pytest collects this file as a top-level module named "__init__" (no
    # parent package), where the repo root is on sys.path instead.
    from gh_kanban_sync.plugin import register

__all__ = ["register"]
