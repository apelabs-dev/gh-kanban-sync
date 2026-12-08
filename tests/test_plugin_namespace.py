"""The directory-plugin load must register handlers in the loaded package.

Hermes imports a directory plugin as ``hermes_plugins.<slug>`` with
``submodule_search_locations=[<plugin dir>]``. A feature module imported by an
*absolute* name (``gh_kanban_sync.features.discovery``) either fails outright or
imports a second copy of the engine, so the handlers land in a router the CLI
never reads: ``hermes gh-sync events`` answers ``{}``, ``status`` reports no
handlers, and a valid webhook event is ignored with zero handlers. Both are
silent -- rc 0 with a warning at most.

These tests reproduce that load shape in-process. They take the top-level
``gh_kanban_sync`` package out of ``sys.modules`` and the repo root off
``sys.path`` while the plugin is loaded, so an absolute import cannot quietly
succeed through the test runner's own import state.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = "hermes_plugins.gh_kanban_sync"
_TOP_LEVEL = "gh_kanban_sync"


def _evict(prefix: str) -> None:
    for name in [key for key in sys.modules if key == prefix or key.startswith(prefix + ".")]:
        del sys.modules[name]
    parent, _, leaf = prefix.rpartition(".")
    holder = sys.modules.get(parent)
    if holder is not None and hasattr(holder, leaf):
        delattr(holder, leaf)


@pytest.fixture
def namespaced_plugin(monkeypatch):
    """Load this checkout the way Hermes' directory loader does.

    Yields the loaded package plus the interpreter state guard: while it is
    active, ``gh_kanban_sync`` is not importable as a top-level name, so only a
    package-relative import can populate the loaded package's registries.
    """
    saved_modules = {
        name: module
        for name, module in list(sys.modules.items())
        if name == _TOP_LEVEL or name.startswith(_TOP_LEVEL + ".")
    }
    for name in saved_modules:
        del sys.modules[name]
    saved_path = list(sys.path)
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != REPO_ROOT]

    _evict(NAMESPACE)
    created_namespace = "hermes_plugins" not in sys.modules
    if created_namespace:
        namespace = types.ModuleType("hermes_plugins")
        namespace.__path__ = []
        namespace.__package__ = "hermes_plugins"
        sys.modules["hermes_plugins"] = namespace

    spec = importlib.util.spec_from_file_location(
        NAMESPACE, REPO_ROOT / "__init__.py", submodule_search_locations=[str(REPO_ROOT)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = NAMESPACE
    module.__path__ = [str(REPO_ROOT)]
    sys.modules[NAMESPACE] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        _evict(NAMESPACE)
        if created_namespace:
            sys.modules.pop("hermes_plugins", None)
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)


def _module(name: str):
    return importlib.import_module(NAMESPACE + "." + name)


def test_directory_load_registers_handlers_in_the_loaded_package(namespaced_plugin):
    plugins = _module("gh_kanban_sync.plugins")
    router = _module("gh_kanban_sync.router")
    reconcile = _module("gh_kanban_sync.reconcile")

    loaded = plugins.load_all()

    assert loaded, "load_all() discovered no feature module"
    # Every discovered name belongs to the package that was actually loaded.
    for name in loaded:
        assert name.startswith(NAMESPACE + ".gh_kanban_sync.features."), name

    events = router.registered()
    assert set(events) >= {
        "repository",
        "installation_repositories",
        "issues",
        "pull_request",
        "check_run",
    }, sorted(events)
    # No handler was imported from a second copy of the engine.
    for handlers in events.values():
        for handler in handlers:
            assert handler.__module__.startswith(NAMESPACE + "."), handler.__module__

    reconcilers = reconcile.registered_reconcilers()
    assert reconcilers.get("issue"), "discovery reconciler not registered"
    assert reconcilers.get("global"), "pr-watch reconciler not registered"

    # The absolute import path was never populated behind our back.
    for name in ("gh_kanban_sync", "gh_kanban_sync.features.discovery"):
        assert name not in sys.modules, name


def test_loaded_plugin_cli_reports_handlers_and_handles_an_event(
    namespaced_plugin, tmp_path, monkeypatch, capsys
):
    cli = _module("gh_kanban_sync.cli")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "home"))
    config_path = REPO_ROOT / "tests" / "fixtures" / "config.test.yaml"
    state_dir = tmp_path / "state"

    assert cli.main(["events", "--json"]) == 0
    events = json.loads(capsys.readouterr().out)
    assert set(events) >= {"repository", "installation_repositories", "issues", "pull_request"}

    assert cli.main(
        [
            "status",
            "--json",
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
        ]
    ) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["handlers"], "status reported no handlers for the loaded plugin"
    assert status["handlers"].get("repository") == 1

    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps(
            {
                "action": "created",
                "repository": {
                    "full_name": "example-org/new-thing",
                    "archived": False,
                    "disabled": False,
                },
                "installation": {"account": {"login": "example-org"}},
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(
        [
            "handle",
            "--event",
            "repository",
            "--delivery",
            "namespaced-load-1",
            "--file",
            str(payload),
            "--json",
            "--config",
            str(config_path),
            "--state-dir",
            str(state_dir),
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "handled"
    assert result["handlers_run"] == 1

    # The handler ran: the dry-run gate recorded the intended actions and no
    # board was created in the throwaway home.
    logged = (state_dir / "dry-run.jsonl").read_text(encoding="utf-8").splitlines()
    actions = [json.loads(line)["op"] for line in logged if line.strip()]
    assert "kanban.create" in actions, actions
    assert "discord.send" in actions, actions
    assert not (tmp_path / "home" / "kanban" / "boards" / "new-thing").exists()
