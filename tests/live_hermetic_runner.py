#!/usr/bin/env python3
"""Corrected G2-style hermetic live harness.

The old runner sanitized ``HOME`` to a disposable empty directory but never set
``HERMES_REAL_HOME``. The live-board snapshots inside the seven default-home
tests therefore compared two empty homes and proved nothing. This runner keeps
the hermetic disposable OS home, but pins ``HERMES_REAL_HOME`` at the real
operator home so every default-home snapshot fingerprints the real boards. It
fails closed (and refuses to pass vacuously) if the real boards are missing or
unreadable.

Production surfaces are gated byte-for-byte, with no exemptions. Every file
under the real ``~/.hermes/gh-kanban-sync`` directory (``config.yaml``,
``state.db``, ``sync.log``, ``dry-run.jsonl``, ``prwatch.json`` and anything
else present) is part of the manifest: relative path, SHA-256 and size. A
change of any kind -- addition, deletion, rewrite, append or rename -- fails
the test item that was running, through the generated per-test observer. The
whole-run decision folds the same runtime diff into ``summary["ok"]`` and the
exit code, and ``results.json`` records the before/after manifests. There is no
allow-list, no attribution and no "recorded, not gated" exemption.

The fixture-literal scan of ``dry-run.jsonl`` remains an ADDITIONAL check on
any change to that file: fixture content appended to the live runtime fails
even when it would otherwise be a plain byte difference.

Run from the repo root::

    ~/.hermes/hermes-agent/venv/bin/python tests/live_hermetic_runner.py

Evidence is written under ``<repo>/.dispatch/live-hermetic/`` (gitignored).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from gh_kanban_sync.kanban import scrubbed_env  # noqa: E402
from tests.live_boards import live_board_paths, snapshot_live_boards  # noqa: E402

NODES = [
    "tests/test_issues.py::test_live_specify_and_complete_real_core",
    "tests/test_harness_throwaway_home.py::test_throwaway_home_creates_and_reads_card",
    "tests/test_live_isolation.py::test_scrubbed_env_profile_home_under_native_root_does_not_escape",
    "tests/test_live_isolation.py::test_scrubbed_env_default_root_fallback_does_not_escape",
    "tests/test_live_isolation.py::test_scrubbed_env_ignores_inherited_kanban_home",
    "tests/test_live_isolation.py::test_write_path_stays_inside_throwaway_home",
    "tests/test_plugin_install_dispatch.py::test_installed_plugin_registers_and_handles_an_event",
]

# Card titles/slugs the seven nodes create (grepped from the test files). A live
# dry-run append carrying one of these is a test escape, not gateway churn.
FIXTURE_SIGNATURES = (
    "example-org/new-thing",
    "installed-plugin-1",
    "Harness card",
    "Isolation card",
    "isolation proof",
    "live specify",
    "harnessdb",
    "isolatedboard",
    "c2spec",
)

SCRATCH_ROOT = Path(
    os.environ.get("GH_SYNC_LIVE_SCRATCH")
    or Path.home() / ".hermes" / "profiles" / "reviewer" / "cache" / "scratch"
)
DEFAULT_OUT = REPO / ".dispatch" / "live-hermetic"
HERMES_AGENT_ROOT = os.environ.get("HERMES_AGENT_ROOT") or str(
    Path.home() / ".hermes" / "hermes-agent"
)
SCRUBBED_ENV_KEYS = (
    "HOME",
    "HERMES_HOME",
    "HERMES_KANBAN_HOME",
    "HERMES_REAL_HOME",
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_AGENT_ROOT",
    "TMPDIR",
    "PYTHONDONTWRITEBYTECODE",
    "GH_SYNC_ALLOW_LIVE",
    "PYTHONPATH",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(root: Path, *, skip_pycache: bool = False) -> dict:
    root = Path(root)
    if not root.is_dir():
        return {}
    manifest = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if skip_pycache and (
            "__pycache__" in relative.parts or path.suffix == ".pyc"
        ):
            continue
        manifest[str(relative)] = {
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        }
    return manifest


def strict_production(real: Path) -> dict:
    """Surfaces a test must never move (byte-identical gate)."""
    real = Path(real)
    config = real / "config.yaml"
    archived = real / "kanban" / "boards" / "_archived" / "kanban.db"
    ghsync_config = real / "gh-kanban-sync" / "config.yaml"
    return {
        "config_sha256": _sha256(config) if config.is_file() else None,
        "boards": snapshot_live_boards(real),
        "archived_size": archived.stat().st_size if archived.is_file() else None,
        "plugin": _manifest(
            real / "plugins" / "gh-kanban-sync", skip_pycache=True
        ),
        "ghsync_config_sha256": (
            _sha256(ghsync_config) if ghsync_config.is_file() else None
        ),
    }


def runtime_production(real: Path) -> dict:
    """The FULL byte-identity manifest of the real gh-kanban-sync directory.

    Every file is included, ``config.yaml`` and ``__pycache__`` alike. No
    surface here is exempt from the gate.
    """
    return _manifest(Path(real) / "gh-kanban-sync")


def runtime_differences(before: dict, after: dict) -> dict:
    """Map every changed runtime path to its before/after manifest entries."""
    diff = {}
    for name in sorted(set(before) | set(after)):
        old = before.get(name)
        new = after.get(name)
        if old == new:
            continue
        diff[name] = {"before": old, "after": new}
    return diff


def runtime_changed_paths(diff: dict) -> list:
    return sorted(diff)


def runtime_fixture_hits(real: Path, before: dict, after: dict) -> list:
    """Fixture literals in dry-run.jsonl mean a real test escape (extra check)."""
    root = Path(real) / "gh-kanban-sync"
    hits = []
    for name in sorted(set(before) | set(after)):
        old = before.get(name)
        new = after.get(name)
        if old == new or Path(name).name != "dry-run.jsonl":
            continue
        before_size = None if old is None else old["size"]
        try:
            raw = (root / name).read_bytes()
        except OSError:
            continue
        if before_size is not None and len(raw) > before_size:
            text = raw[before_size:].decode("utf-8", "replace")
        else:
            # Rewritten/truncated/new file: no trustworthy append window, so
            # scan the whole file rather than skip the content check.
            text = raw.decode("utf-8", "replace")
        for signature in FIXTURE_SIGNATURES:
            if signature in text:
                hits.append({"path": name, "signature": signature})
    return hits


def strict_differences(before: dict, after: dict) -> dict:
    out = {}
    for key in sorted(set(before) | set(after)):
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if key in ("plugin", "boards") and isinstance(old, dict) and isinstance(new, dict):
            changes = {
                name: {"before": old.get(name), "after": new.get(name)}
                for name in set(old) | set(new)
                if old.get(name) != new.get(name)
            }
            if changes:
                out[key] = changes
        else:
            out[key] = {"before": old, "after": new}
    return out


def strict_changed_paths(diff: dict) -> list:
    paths = []
    for key in sorted(diff):
        if key in ("plugin", "boards"):
            paths.extend("%s:%s" % (key, name) for name in sorted(diff[key]))
        else:
            paths.append(key)
    return paths


def real_root() -> Path:
    """Resolve the operator's real Hermes root from the explicit escape hatch."""
    home = Path(
        os.environ.get("HERMES_REAL_HOME") or Path.home()
    ).expanduser()
    return (home / ".hermes").resolve()


def assert_real_boards(real: Path) -> list:
    boards = live_board_paths(real)
    if not boards:
        raise AssertionError(
            "real Hermes root %s has no readable Kanban board; the live-board "
            "snapshot would be vacuous. When HOME is sanitized, point "
            "HERMES_REAL_HOME at the operator's real home." % real
        )
    return boards


OBSERVER_TEMPLATE = '''"""Per-test production observers for the hermetic live run."""
import json
from pathlib import Path

import pytest

from tests.live_boards import live_board_paths, snapshot_live_boards

REAL = Path(__REAL__)
OUT = Path(__OUT__)
RUNTIME_ROOT = REAL / "gh-kanban-sync"
FIXTURE_SIGNATURES = __SIGNATURES__
_STATE = {}


def _sha256(path):
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(root, skip_pycache=False):
    root = Path(root)
    if not root.is_dir():
        return {}
    manifest = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if skip_pycache and (
            "__pycache__" in relative.parts or path.suffix == ".pyc"
        ):
            continue
        manifest[str(relative)] = {
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        }
    return manifest


def strict():
    config = REAL / "config.yaml"
    archived = REAL / "kanban" / "boards" / "_archived" / "kanban.db"
    ghsync_config = RUNTIME_ROOT / "config.yaml"
    return {
        "config_sha256": _sha256(config) if config.is_file() else None,
        "boards": snapshot_live_boards(REAL),
        "archived_size": archived.stat().st_size if archived.is_file() else None,
        "plugin": _manifest(
            REAL / "plugins" / "gh-kanban-sync", skip_pycache=True
        ),
        "ghsync_config_sha256": (
            _sha256(ghsync_config) if ghsync_config.is_file() else None
        ),
    }


def runtime():
    return _manifest(RUNTIME_ROOT)


def _runtime_diff(before, after):
    diff = {}
    for name in sorted(set(before) | set(after)):
        old = before.get(name)
        new = after.get(name)
        if old == new:
            continue
        diff[name] = {"before": old, "after": new}
    return diff


def _fixture_hits(before, after):
    hits = []
    for name in sorted(set(before) | set(after)):
        old = before.get(name)
        new = after.get(name)
        if old == new or Path(name).name != "dry-run.jsonl":
            continue
        try:
            raw = (RUNTIME_ROOT / name).read_bytes()
        except OSError:
            continue
        before_size = None if old is None else old["size"]
        if before_size is not None and len(raw) > before_size:
            text = raw[before_size:].decode("utf-8", "replace")
        else:
            text = raw.decode("utf-8", "replace")
        for signature in FIXTURE_SIGNATURES:
            if signature in text:
                hits.append({"path": name, "signature": signature})
    return hits


def _changed_strict(before, after):
    paths = []
    for key in sorted(set(before) | set(after)):
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if key in ("plugin", "boards") and isinstance(old, dict) and isinstance(new, dict):
            paths.extend(
                "%s:%s" % (key, name)
                for name in sorted(set(old) | set(new))
                if old.get(name) != new.get(name)
            )
        else:
            paths.append(key)
    return paths


def _append(record):
    with OUT.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\\n")


def pytest_runtest_setup(item):
    boards = live_board_paths(REAL)
    _STATE[item.nodeid] = {
        "boards": len(boards),
        "strict_before": strict(),
        "runtime_before": runtime(),
    }
    assert boards, (
        "real Hermes root %s has no readable Kanban board; the live-board "
        "snapshot would be vacuous. When HOME is sanitized, point "
        "HERMES_REAL_HOME at the operator's real home." % REAL
    )


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item, nextitem):
    state = _STATE.pop(item.nodeid, None)
    if state is None:
        _append(
            {
                "nodeid": item.nodeid,
                "real": str(REAL),
                "real_board_paths": 0,
                "strict_equal": None,
                "strict_changed_paths": ["observer-setup-missing"],
                "runtime_equal": None,
                "runtime_changed_paths": ["observer-setup-missing"],
                "runtime_diff": {},
                "runtime_fixture_hits": [],
            }
        )
        raise AssertionError("per-test observer setup did not run for %s" % item.nodeid)

    strict_after = strict()
    runtime_after = runtime()
    runtime_diff = _runtime_diff(state["runtime_before"], runtime_after)
    hits = _fixture_hits(state["runtime_before"], runtime_after)
    changed = _changed_strict(state["strict_before"], strict_after)
    record = {
        "nodeid": item.nodeid,
        "real": str(REAL),
        "real_board_paths": state["boards"],
        "strict_equal": not changed,
        "strict_changed_paths": changed,
        "runtime_equal": not runtime_diff,
        "runtime_changed_paths": sorted(runtime_diff),
        "runtime_diff": runtime_diff,
        "runtime_fixture_hits": hits,
    }
    _append(record)

    if changed:
        raise AssertionError(
            "STRICT production surfaces changed during %s: %s"
            % (item.nodeid, json.dumps(changed, sort_keys=True))
        )
    if runtime_diff:
        raise AssertionError(
            "RUNTIME production surfaces changed during %s: %s"
            % (item.nodeid, json.dumps(runtime_diff, sort_keys=True))
        )
    if hits:
        raise AssertionError(
            "test fixture content escaped into live gh-sync runtime during %s: %s"
            % (item.nodeid, json.dumps(hits, sort_keys=True))
        )
'''


def render_observer(real, out, signatures=FIXTURE_SIGNATURES) -> str:
    """Render the per-test observer the runner installs as a pytest plugin."""
    return (
        OBSERVER_TEMPLATE.replace("__REAL__", repr(str(real)))
        .replace("__OUT__", repr(str(out)))
        .replace("__SIGNATURES__", repr(tuple(signatures)))
    )


def outer_ok(summary: dict, expected_nodes=NODES) -> bool:
    """The whole-run success predicate, including the runtime byte-identity gate."""
    counts = summary.get("counts") or {}
    cases = summary.get("cases") or []
    return bool(
        summary.get("returncode") == 0
        and len(cases) == len(expected_nodes)
        and counts.get("passed") == len(expected_nodes)
        and counts.get("skipped") == 0
        and counts.get("failure") == 0
        and counts.get("error") == 0
        and not summary.get("strict_diff")
        and not summary.get("runtime_diff")
        and not summary.get("runtime_fixture_signature_hits")
        and summary.get("real_boards_nonempty")
        and summary.get("delegated_marker_present")
    )


def _junit_cases(path: Path) -> list:
    if not path.is_file():
        return []
    xml = ET.parse(path)
    cases = []
    for case in xml.iter("testcase"):
        state = next(
            (
                label
                for label in ("failure", "error", "skipped")
                if case.find(label) is not None
            ),
            "passed",
        )
        detail = case.find(state)
        cases.append(
            {
                "name": case.get("name"),
                "classname": case.get("classname"),
                "result": state,
                "message": "" if detail is None else detail.get("message"),
            }
        )
    return cases


def _write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _compact_summary(summary: dict) -> dict:
    compact = {
        "ok": bool(summary.get("ok")),
        "returncode": summary.get("returncode"),
        "seconds": summary.get("seconds"),
        "counts": summary.get("counts"),
        "real_boards": len(summary.get("real_boards") or []),
        "strict_diff_empty": not summary.get("strict_diff"),
        "strict_changed_paths": summary.get("strict_changed_paths") or [],
        "runtime_changed_paths": summary.get("runtime_changed_paths") or [],
        "scratch_deleted": summary.get("scratch_deleted"),
        "delegated_marker_present": bool(
            summary.get("delegated_marker_present")
        ),
    }
    if summary.get("error"):
        compact["error"] = summary["error"]
    return compact


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="evidence directory (default: <repo>/.dispatch/live-hermetic)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    summary = {
        "harness": "hermetic G2-style live runner pinned to HERMES_REAL_HOME",
        "repo": str(REPO),
        "out": str(out),
        "nodes": list(NODES),
        "ok": False,
        "delegated_marker_present": False,
    }
    scratch = None
    try:
        real = real_root()
        summary["real"] = str(real)
        summary["real_boards"] = [str(path) for path in assert_real_boards(real)]
        summary["real_boards_nonempty"] = bool(summary["real_boards"])

        marker = os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT")
        if not marker:
            raise AssertionError(
                "HERMES_DELEGATED_CHILD_CONTEXT is not present in the outer "
                "environment; this runner must inherit the delegated marker."
            )
        summary["delegated_marker_present"] = True

        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        scratch = Path(
            tempfile.mkdtemp(prefix="t-b3fed3c6-r2-", dir=str(SCRATCH_ROOT))
        )
        os_home = scratch / "os-home"
        os_home.mkdir()
        hermes_home = scratch / "hermes-home"
        hermes_home.mkdir()
        pytest_tmp = scratch / "pytest"
        summary["scratch"] = str(scratch)

        jsonl_path = out / "per-test-safety.jsonl"
        if jsonl_path.exists():
            jsonl_path.unlink()

        observer = scratch / "live_hermetic_observer.py"
        observer.write_text(
            render_observer(real, out / "per-test-safety.jsonl"),
            encoding="utf-8",
        )

        env = scrubbed_env(hermes_home)
        # ``scrubbed_env`` POPS the delegated marker; restore it explicitly.
        env.update(
            {
                "HOME": str(os_home),
                "HERMES_REAL_HOME": str(real.parent),
                "HERMES_DELEGATED_CHILD_CONTEXT": marker,
                "HERMES_AGENT_ROOT": HERMES_AGENT_ROOT,
                "TMPDIR": str(scratch),
                "PYTHONDONTWRITEBYTECODE": "1",
                "GH_SYNC_ALLOW_LIVE": "1",
                "PYTHONPATH": str(scratch) + os.pathsep + str(REPO),
            }
        )
        for name in ("HERMES_PROFILE", "GH_SYNC_CONFIG", "GH_SYNC_STATE_DIR"):
            env.pop(name, None)

        summary["env"] = {key: env.get(key) for key in SCRUBBED_ENV_KEYS}

        junit = out / "results.xml"
        argv_list = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "live_hermetic_observer",
            "--basetemp",
            str(pytest_tmp),
            "--junitxml",
            str(junit),
            *NODES,
        ]
        summary["argv"] = argv_list

        strict_before = strict_production(real)
        runtime_before = runtime_production(real)
        before = {"strict": strict_before, "runtime": runtime_before}
        _write_json(out / "production-before.json", before)

        started = time.monotonic()
        with (out / "pytest.log").open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                argv_list,
                cwd=str(REPO),
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=1800,
                check=False,
            )
        seconds = round(time.monotonic() - started, 2)

        strict_after = strict_production(real)
        runtime_after = runtime_production(real)
        after = {"strict": strict_after, "runtime": runtime_after}
        _write_json(out / "production-after.json", after)

        strict_diff = strict_differences(strict_before, strict_after)
        changed_paths = strict_changed_paths(strict_diff)
        runtime_diff = runtime_differences(runtime_before, runtime_after)
        runtime_paths = runtime_changed_paths(runtime_diff)
        fixture_hits = runtime_fixture_hits(real, runtime_before, runtime_after)
        diff = {
            "strict": strict_diff,
            "strict_changed_paths": changed_paths,
            "runtime": runtime_diff,
            "runtime_changed_paths": runtime_paths,
            "runtime_fixture_signature_hits": fixture_hits,
        }
        _write_json(out / "production-diff.json", diff)

        cases = _junit_cases(junit)
        counts = {
            label: sum(case["result"] == label for case in cases)
            for label in ("passed", "failure", "error", "skipped")
        }
        expected_names = {node.split("::")[1] for node in NODES}
        names = {case["name"] for case in cases}
        per_test = []
        jsonl = out / "per-test-safety.jsonl"
        if jsonl.is_file():
            per_test = [
                json.loads(line)
                for line in jsonl.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]

        summary.update(
            {
                "returncode": proc.returncode,
                "seconds": seconds,
                "counts": counts,
                "cases": cases,
                "per_test_safety": per_test,
                "production_before": before,
                "production_after": after,
                "production_diff": diff,
                "strict_diff": strict_diff,
                "strict_changed_paths": changed_paths,
                "runtime_diff": runtime_diff,
                "runtime_changed_paths": runtime_paths,
                "runtime_fixture_signature_hits": fixture_hits,
                "node_names_match": names == expected_names,
                "results_xml": str(junit),
                "pytest_log": str(out / "pytest.log"),
            }
        )
        summary["ok"] = outer_ok(summary)
    except subprocess.TimeoutExpired as exc:
        summary["error"] = "pytest timed out after %ss" % exc.timeout
        summary["traceback"] = traceback.format_exc()
    except Exception as exc:  # fail closed, but still emit evidence
        summary["error"] = "%s: %s" % (type(exc).__name__, exc)
        summary["traceback"] = traceback.format_exc()
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
            summary["scratch_deleted"] = not scratch.exists()
        else:
            summary["scratch_deleted"] = None
        summary.setdefault("scratch", None)
        _write_json(out / "results.json", summary)
        print("scratch_deleted=%s" % summary.get("scratch_deleted"))
        print(json.dumps(_compact_summary(summary), sort_keys=True))

    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
