"""Alias the real gh_kanban_sync.router module for the copied siblings."""
import sys

from gh_kanban_sync import router as _real

sys.modules[__name__] = _real
