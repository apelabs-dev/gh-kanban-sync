"""Alias the real gh_kanban_sync.kanban module for the copied siblings."""
import sys

from gh_kanban_sync import kanban as _real

sys.modules[__name__] = _real
