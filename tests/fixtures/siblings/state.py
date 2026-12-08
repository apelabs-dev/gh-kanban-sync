"""Alias the real gh_kanban_sync.state module for the copied siblings."""
import sys

from gh_kanban_sync import state as _real

sys.modules[__name__] = _real
