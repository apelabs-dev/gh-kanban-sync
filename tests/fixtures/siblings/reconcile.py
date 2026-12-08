"""Alias the real gh_kanban_sync.reconcile module for the copied siblings."""
import sys

from gh_kanban_sync import reconcile as _real

sys.modules[__name__] = _real
