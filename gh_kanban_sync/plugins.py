"""Feature-module discovery contract for C2-C5.

A feature is a module at ``gh_kanban_sync/features/<name>.py`` exposing
``register_handlers() -> None``. ``load_all()`` imports each module and calls
that function. A broken module is skipped with a warning so it cannot take the
whole engine down.

C1 ships no ``features/`` directory; creating it is how later cards extend the
router without editing any C1 file.

Feature modules are imported relative to the package this module was loaded as
(``__package__``), not as the absolute ``gh_kanban_sync.features.*``. Hermes
imports a directory plugin under ``hermes_plugins.<slug>``, where an absolute
name either fails to import or silently loads a second copy of the engine, so
the handlers would land in a router the CLI never reads.

``load_all()`` imports each module at most once, but re-invokes its
``register_handlers()`` after the router registry has been reset (the test
suite does this before every test). ``plugins.reset()`` drops both caches and is
safe to call at any time.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Optional

from . import router

_LOADED: Optional[list[str]] = None
_MODULES: dict[str, object] = {}
_REGISTRATIONS_OBSERVED = False

# The package this module was actually imported as. Hermes loads a directory
# plugin under a namespaced name (``hermes_plugins.<slug>``), so the features are
# ``hermes_plugins.<slug>.gh_kanban_sync.features.<name>`` -- never the absolute
# ``gh_kanban_sync.features.<name>``, which either fails or imports a *second*
# copy of the engine whose router/reconcile registries the CLI never reads.
_PACKAGE = __package__ or "gh_kanban_sync"


def _feature_module_name(stem: str) -> str:
    """Fully-qualified name of one feature module in *this* package."""
    return "%s.features.%s" % (_PACKAGE, stem)


def reset() -> None:
    """Forget imported modules and registration bookkeeping."""
    global _LOADED, _REGISTRATIONS_OBSERVED
    _LOADED = None
    _MODULES.clear()
    _REGISTRATIONS_OBSERVED = False


def _register(module) -> None:
    register = getattr(module, "register_handlers", None)
    if callable(register):
        register()


def _discover(logger: logging.Logger) -> list[str]:
    features_dir = Path(__file__).resolve().parent / "features"
    if not features_dir.is_dir():
        return []

    importlib.invalidate_caches()
    loaded = []
    for path in sorted(features_dir.glob("*.py")):
        if path.name.startswith("_"):
            continue
        module_name = _feature_module_name(path.stem)
        module = _MODULES.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except ImportError as exc:
                logger.warning(
                    "skipping feature module %s: %s" % (module_name, exc),
                    extra={"event": "plugins.skip"},
                )
                continue
            _MODULES[module_name] = module
        _register(module)
        loaded.append(module_name)
    return loaded


def load_all(logger: logging.Logger = None) -> list[str]:
    """Import every feature module once and return the loaded module names.

    C5 is long-lived and may call this more than once. A second call reuses the
    imported modules without registering twice, unless the router registry has
    since been reset; then the already-imported modules are re-registered in
    place (without re-importing them). The same list object is returned every
    time until :func:`reset` is called.
    """
    global _LOADED, _REGISTRATIONS_OBSERVED
    logger = logger or logging.getLogger("gh_kanban_sync")

    if _LOADED is None:
        _LOADED = _discover(logger)
        _REGISTRATIONS_OBSERVED = bool(router.registered())
    elif _REGISTRATIONS_OBSERVED and not router.registered():
        for module in _MODULES.values():
            _register(module)
        _REGISTRATIONS_OBSERVED = bool(router.registered())
    return _LOADED
