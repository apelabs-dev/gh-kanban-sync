"""gh-kanban-sync core engine (C1).

The package is intentionally import-light: optional dependencies (PyJWT,
cryptography) are imported only inside the auth code path, so the CLI's
read-only commands work on a bare Python 3.9.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0" # x-release-please-version
