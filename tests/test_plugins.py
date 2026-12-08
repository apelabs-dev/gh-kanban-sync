from __future__ import annotations

import types

from gh_kanban_sync import plugins, reconcile, router


def test_load_all_is_idempotent(tmp_path, monkeypatch):
    package = tmp_path / "pkg"
    features = package / "features"
    features.mkdir(parents=True)
    (features / "demo.py").write_text("", encoding="utf-8")

    calls = []
    fake_module = types.SimpleNamespace(
        register_handlers=lambda: calls.append(1)
    )
    monkeypatch.setattr(plugins, "__file__", str(package / "plugins.py"))
    monkeypatch.setattr(
        plugins,
        "importlib",
        types.SimpleNamespace(
            invalidate_caches=lambda: None,
            import_module=lambda name: fake_module,
        ),
    )
    monkeypatch.setattr(plugins, "_LOADED", None)

    first = plugins.load_all()
    second = plugins.load_all()

    assert first == ["gh_kanban_sync.features.demo"]
    assert second is first
    assert calls == [1]


def test_load_all_reregisters_after_registry_reset(tmp_path, monkeypatch):
    package = tmp_path / "pkg"
    features = package / "features"
    features.mkdir(parents=True)
    (features / "demo.py").write_text("", encoding="utf-8")

    calls = []
    imports = []

    def register_handlers():
        calls.append(1)
        router.register("demo.event", lambda ctx, payload: None)

    fake_module = types.SimpleNamespace(register_handlers=register_handlers)

    def import_module(name):
        imports.append(name)
        return fake_module

    monkeypatch.setattr(plugins, "__file__", str(package / "plugins.py"))
    monkeypatch.setattr(
        plugins,
        "importlib",
        types.SimpleNamespace(
            invalidate_caches=lambda: None,
            import_module=import_module,
        ),
    )

    first = plugins.load_all()
    assert first == ["gh_kanban_sync.features.demo"]
    assert imports == ["gh_kanban_sync.features.demo"]
    assert calls == [1]
    assert router.registered()

    assert plugins.load_all() is first
    assert calls == [1]
    assert imports == ["gh_kanban_sync.features.demo"]

    router.reset_registry()
    reconcile.reset_reconcilers()
    second = plugins.load_all()

    assert second is first
    assert router.registered()
    assert calls == [1, 1]
    assert imports == ["gh_kanban_sync.features.demo"]

    router.reset_registry()
    reconcile.reset_reconcilers()
    plugins.load_all()
    assert calls == [1, 1, 1]
    assert imports == ["gh_kanban_sync.features.demo"]
