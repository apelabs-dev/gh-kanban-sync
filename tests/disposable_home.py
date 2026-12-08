"""Ownership of throwaway ``HERMES_HOME`` directories used by tests.

The first real ``hermes`` CLI call in an empty home bootstraps a ~1.1 GB
dependency environment into it. pytest only retains the last few ``tmp_path``
roots, so cleanup cannot be left to basetemp rotation: each test removes its own
home on pass, failure, skip and error.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def disposable_home(path):
    """Create *path* as a throwaway home and remove it whatever the body does."""
    home = Path(path)
    home.mkdir(parents=True, exist_ok=True)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)
