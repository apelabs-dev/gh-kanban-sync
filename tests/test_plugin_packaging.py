"""Packaging contract: manifest, version parity, and loader mechanics.

These tests never import ``hermes_cli``. The checks that matter for admission
are reproduced locally so the suite runs on a bare checkout.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import uuid

import yaml

from gh_kanban_sync import __version__

REQUIRED_MANIFEST_FIELDS = (
    "name",
    "version",
    "description",
    "author",
    "license",
    "kind",
    "manifest_version",
    "api_version",
    "requires_hermes",
)

# Operator-token grammar the Hermes manifest parser accepts for version specs.
_CLAUSE_RE = re.compile(r"^\s*(>=|<=|==|!=|~=|>|<)\s*\d+(?:\.\d+)*\s*$")


class RecordingCtx:
    """Minimal recording implementation of the PluginContext surface."""

    def __init__(self) -> None:
        self.cli_commands = []
        self.tools = []
        self.hooks = []
        self.middleware = []
        self.commands = []
        self.platforms = []

    def register_cli_command(self, name, help=None, setup_fn=None, handler_fn=None,
                             description=""):
        self.cli_commands.append(
            {
                "name": name,
                "help": help,
                "setup_fn": setup_fn,
                "handler_fn": handler_fn,
                "description": description,
            }
        )

    def register_tool(self, *args, **kwargs):
        self.tools.append((args, kwargs))

    def register_hook(self, *args, **kwargs):
        self.hooks.append((args, kwargs))

    def register_middleware(self, *args, **kwargs):
        self.middleware.append((args, kwargs))

    def register_command(self, *args, **kwargs):
        self.commands.append((args, kwargs))

    def register_platform(self, *args, **kwargs):
        self.platforms.append((args, kwargs))


def _manifest(repo_root):
    with (repo_root / "plugin.yaml").open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _pyproject_version(repo_root):
    path = repo_root / "pyproject.toml"
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python 3.9/3.10 fallback
        match = re.search(
            r'^version\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"), re.M
        )
        assert match, "no [project] version in pyproject.toml"
        return match.group(1)
    with path.open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def _declared_dependencies(repo_root):
    """Return ``{normalized name: spec}`` from [project].dependencies."""
    path = repo_root / "pyproject.toml"
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python 3.9/3.10 fallback
        text = path.read_text(encoding="utf-8")
        block = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.S | re.M)
        assert block, "no [project] dependencies in pyproject.toml"
        entries = re.findall(r'"([^"]+)"', block.group(1))
    else:
        with path.open("rb") as handle:
            entries = tomllib.load(handle)["project"]["dependencies"]

    declared = {}
    for entry in entries:
        match = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*(.*)$", entry)
        assert match, "unparseable dependency %r" % (entry,)
        declared[match.group(1).lower()] = match.group(2).strip()
    return declared


def _version_tuple(value):
    match = re.match(r"\s*(\d+(?:\.\d+)*)", str(value))
    assert match, "unparseable version %r" % (value,)
    return tuple(int(part) for part in match.group(1).split("."))


def _satisfies(version, spec):
    """Local PEP 440 subset: comma-separated ``>=``/``<=``/``==``/``>``/``<``."""
    installed = _version_tuple(version)
    for clause in [part.strip() for part in spec.split(",") if part.strip()]:
        match = re.match(r"^(>=|<=|==|>|<)\s*(\d+(?:\.\d+)*)$", clause)
        assert match, "unparseable dependency clause %r" % (clause,)
        operator, target_raw = match.groups()
        target = _version_tuple(target_raw)
        width = max(len(installed), len(target))
        left = installed + (0,) * (width - len(installed))
        right = target + (0,) * (width - len(target))
        if operator == ">=" and not left >= right:
            return False
        if operator == "<=" and not left <= right:
            return False
        if operator == "==" and left != right:
            return False
        if operator == ">" and not left > right:
            return False
        if operator == "<" and not left < right:
            return False
    return True


def test_manifest_parses_and_has_required_fields(repo_root):
    manifest = _manifest(repo_root)

    for field in REQUIRED_MANIFEST_FIELDS:
        assert field in manifest, "plugin.yaml is missing %r" % (field,)
    assert manifest["name"] == "gh-kanban-sync"
    assert manifest["license"] == "MIT"
    assert manifest["kind"] == "standalone"
    assert manifest["manifest_version"] == 2
    assert manifest["api_version"] == 1
    assert manifest["requires_hermes"] == ">=0.22"

    # Hermes v2 has no provides_commands/provides_cli_commands field; the CLI
    # surface is discovered from register(). Unknown fields would only warn,
    # but they must not creep in.
    assert "provides_commands" not in manifest
    assert "provides_cli_commands" not in manifest


def test_requires_hermes_clauses_parse(repo_root):
    spec = _manifest(repo_root)["requires_hermes"]
    clauses = [part.strip() for part in spec.split(",") if part.strip()]
    assert clauses, "requires_hermes must not be empty"
    for clause in clauses:
        assert _CLAUSE_RE.match(clause), "unparseable requires_hermes clause %r" % (
            clause,
        )


def test_one_version_on_three_surfaces(repo_root):
    manifest_version = str(_manifest(repo_root)["version"])
    pyproject_version = str(_pyproject_version(repo_root))

    # Release Please bumps all three together; pin the shape, not the number.
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    assert manifest_version == __version__
    assert pyproject_version == __version__


def test_register_registers_only_the_gh_sync_cli_command(repo_root):
    from gh_kanban_sync import plugin

    ctx = RecordingCtx()
    plugin.register(ctx)

    assert [entry["name"] for entry in ctx.cli_commands] == ["gh-sync"]
    assert ctx.cli_commands[0]["setup_fn"] is plugin.setup_fn
    assert ctx.cli_commands[0]["handler_fn"] is plugin.handler_fn
    assert ctx.tools == []
    assert ctx.hooks == []
    assert ctx.middleware == []
    assert ctx.commands == []
    assert ctx.platforms == []


def test_register_is_side_effect_free(repo_root):
    from gh_kanban_sync import plugin

    watched = {
        "open",
        "os.mkdir",
        "os.rename",
        "os.remove",
        "os.system",
        "subprocess.Popen",
        "socket.connect",
    }
    state = {"active": True, "events": []}

    def hook(event, args):
        if state["active"] and event in watched:
            state["events"].append(event)

    sys.addaudithook(hook)
    try:
        plugin.register(RecordingCtx())
    finally:
        state["active"] = False

    assert state["events"] == [], "register() touched the filesystem/network: %r" % (
        state["events"],
    )


def test_register_is_idempotent_on_fresh_contexts(repo_root):
    from gh_kanban_sync import plugin

    first, second = RecordingCtx(), RecordingCtx()
    plugin.register(first)
    plugin.register(second)

    assert len(first.cli_commands) == 1
    assert len(second.cli_commands) == 1
    assert first.cli_commands[0]["name"] == second.cli_commands[0]["name"]


def test_real_loader_mechanics_resolve_relative_import(repo_root):
    from gh_kanban_sync import plugin as plugin_module

    package_name = "gh_kanban_sync_loader_probe_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(
        package_name,
        repo_root / "__init__.py",
        submodule_search_locations=[str(repo_root)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    try:
        spec.loader.exec_module(module)

        assert callable(module.register)
        submodule_name = package_name + ".gh_kanban_sync.plugin"
        assert submodule_name in sys.modules, "relative import did not resolve"
        assert module.register is sys.modules[submodule_name].register
        # The loaded module is a separate copy, but identical in behaviour.
        assert plugin_module.register.__name__ == module.register.__name__

        ctx = RecordingCtx()
        module.register(ctx)
        assert [entry["name"] for entry in ctx.cli_commands] == ["gh-sync"]
    finally:
        for name in [n for n in sys.modules if n == package_name
                     or n.startswith(package_name + ".")]:
            sys.modules.pop(name, None)


# Distribution name -> importable module, for the runtime version guard.
_DEPENDENCY_MODULES = {
    "cryptography": "cryptography",
    "pyjwt": "jwt",
    "pyyaml": "yaml",
}


def test_dependency_bounds_admit_the_running_versions(repo_root):
    """A too-low ceiling makes Hermes disable the plugin at enable time.

    ``hermes plugins validate`` only checks PEP 508 syntax; the resolver is
    what rejects a version above the declared ceiling. Pin the declaration to
    what actually imports in the runtime that will load the plugin.
    """
    import importlib

    declared = _declared_dependencies(repo_root)
    checked = []
    for distribution, module_name in _DEPENDENCY_MODULES.items():
        spec = declared.get(distribution)
        if spec is None:
            continue
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        version = getattr(module, "__version__", None)
        assert version, "%s has no __version__" % (module_name,)
        assert _satisfies(version, spec), (
            "%s %s is outside the declared range %r (raise the ceiling in "
            "pyproject.toml)" % (distribution, version, spec)
        )
        checked.append((distribution, version))

    assert checked, "none of the declared dependencies was importable"
