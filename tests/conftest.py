from __future__ import annotations

import contextlib
import logging
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gh_kanban_sync import capabilities, plugins, reconcile, router  # noqa: E402
from gh_kanban_sync.config import load_config  # noqa: E402
from gh_kanban_sync.state import State  # noqa: E402
from tests.disposable_home import disposable_home  # noqa: E402


@pytest.fixture(autouse=True)
def clean_registries():
    plugins.reset()
    router.reset_registry()
    reconcile.reset_reconcilers()
    yield
    plugins.reset()
    router.reset_registry()
    reconcile.reset_reconcilers()


@pytest.fixture(autouse=True)
def clean_capabilities():
    capabilities.reset_cache()
    yield
    capabilities.reset_cache()


@pytest.fixture(autouse=True)
def clean_gh_sync_env(monkeypatch):
    for name in (
        "GH_SYNC_CONFIG",
        "GH_SYNC_STATE_DIR",
        "GH_SYNC_DRY_RUN",
        "GH_SYNC_INSTALLATION_ID",
        "GH_SYNC_DEBUG",
        "GH_SYNC_CAPABILITIES",
    ):
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture
def make_hermes_home(tmp_path):
    """Factory for throwaway ``HERMES_HOME`` dirs, removed on test teardown."""
    with contextlib.ExitStack() as stack:
        def make(name="hermes-home"):
            return stack.enter_context(disposable_home(tmp_path / name))

        yield make


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def config_path() -> Path:
    return REPO_ROOT / "tests" / "fixtures" / "config.test.yaml"


@pytest.fixture
def shipped_config(config_path):
    return load_config(config_path)


@pytest.fixture
def state(tmp_path):
    store = State(tmp_path / "state.db")
    store.migrate()
    yield store
    store.close()


@pytest.fixture
def fake_ctx(tmp_path):
    """Small duck-typed ctx for router tests that only need state+logger."""
    from types import SimpleNamespace

    store = State(tmp_path / "state.db")
    store.migrate()
    ctx = SimpleNamespace(
        state=store,
        logger=logging.getLogger("tests.router"),
        dry_run=True,
        config=SimpleNamespace(state_dir=str(tmp_path)),
    )
    yield ctx
    store.close()
