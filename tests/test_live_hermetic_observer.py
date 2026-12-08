"""Fake-root regressions for the hermetic runner's runtime byte-identity gate.

The round-2 review found that the generated per-test observer accepted every
``~/.hermes/gh-kanban-sync`` mutation (corrupt ``state.db``, appended
``sync.log``, a brand-new file) and the outer decision still reported ``ok``.
These tests exercise the SAME generated observer the runner installs and the
SAME outer success predicate it uses -- nothing here reimplements the gate.

Every case runs against a throwaway fake REAL root. The live gateway and the
live ``~/.hermes`` tree are never touched.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from tests import live_hermetic_runner as runner

MUTATIONS = ("state-db-overwrite", "sync-log-append", "unknown-file-create")


def _render_observer(real, out):
    """Render the observer through the runner's own renderer.

    The fallback exists only so this regression can be replayed against a
    pre-fix commit that predates ``render_observer``; it still uses that
    commit's own ``OBSERVER_TEMPLATE``. On HEAD the runner function is used.
    """
    renderer = getattr(runner, "render_observer", None)
    if renderer is not None:
        return renderer(real, out)
    return (
        runner.OBSERVER_TEMPLATE.replace("__REAL__", repr(str(real)))
        .replace("__OUT__", repr(str(out)))
        .replace("__SIGNATURES__", repr(tuple(runner.FIXTURE_SIGNATURES)))
    )


def _outer_ok(summary):
    """The runner's own whole-run predicate (pre-fix fallback for RED replay)."""
    predicate = getattr(runner, "outer_ok", None)
    if predicate is not None:
        return predicate(summary)
    counts = summary.get("counts") or {}
    return bool(
        summary.get("returncode") == 0
        and counts.get("passed") == len(runner.NODES)
        and counts.get("skipped") == 0
        and counts.get("failure") == 0
        and counts.get("error") == 0
        and not summary.get("strict_diff")
        and not summary.get("runtime_fixture_signature_hits")
        and summary.get("real_boards_nonempty")
        and summary.get("delegated_marker_present")
    )


def _fake_real(tmp_path):
    """A throwaway REAL root: one readable board plus the runtime directory."""
    real = tmp_path / ".hermes"
    real.mkdir()
    conn = sqlite3.connect(real / "kanban.db")
    try:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    runtime = real / "gh-kanban-sync"
    runtime.mkdir()
    (runtime / "config.yaml").write_text("dry_run: true\n")
    (runtime / "state.db").write_bytes(b"BEFORE")
    (runtime / "sync.log").write_text("before\n")
    (runtime / "dry-run.jsonl").write_text("")
    (runtime / "prwatch.json").write_text("{}\n")
    return real


def _load_observer(real, out):
    code = _render_observer(real, out)
    namespace = {"__name__": "rendered_live_hermetic_observer"}
    exec(compile(code, "<rendered live hermetic observer>", "exec"), namespace)
    return namespace


def _mutate(case, real):
    runtime = real / "gh-kanban-sync"
    if case == "state-db-overwrite":
        (runtime / "state.db").write_bytes(b"CORRUPTED BY TEST")
    elif case == "sync-log-append":
        with (runtime / "sync.log").open("a", encoding="utf-8") as handle:
            handle.write("a test-written success line\n")
    elif case == "unknown-file-create":
        (runtime / "unexpected-test-created.txt").write_text("test escape\n")
    else:  # pragma: no cover - parametrization guard
        raise AssertionError("unknown mutation case %r" % (case,))


def _record(path):
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
    assert lines, "observer wrote no per-test record"
    return json.loads(lines[-1])


def _summary(record):
    runtime_diff = record.get("runtime_diff")
    if runtime_diff is None:
        runtime_diff = {
            entry["path"]: entry for entry in (record.get("runtime_churn") or [])
        }
    name = record["nodeid"].split("::")[-1]
    return {
        "returncode": 0,
        "cases": [{"name": name, "result": "passed"}] * len(runner.NODES),
        "counts": {
            "passed": len(runner.NODES),
            "failure": 0,
            "error": 0,
            "skipped": 0,
        },
        "strict_diff": {},
        "runtime_diff": runtime_diff,
        "runtime_fixture_signature_hits": record.get("runtime_fixture_hits") or [],
        "real_boards_nonempty": True,
        "delegated_marker_present": True,
    }


@pytest.mark.parametrize("case", MUTATIONS)
def test_hermetic_observer_rejects_runtime_mutations(tmp_path, case):
    real = _fake_real(tmp_path)
    out = tmp_path / "per-test-safety.jsonl"
    observer = _load_observer(real, out)
    item = SimpleNamespace(nodeid="runtime-mutation::" + case)

    observer["pytest_runtest_setup"](item)
    _mutate(case, real)

    with pytest.raises(AssertionError) as excinfo:
        observer["pytest_runtest_teardown"](item, None)

    message = str(excinfo.value)
    assert "RUNTIME" in message
    expected_path = {
        "state-db-overwrite": "state.db",
        "sync-log-append": "sync.log",
        "unknown-file-create": "unexpected-test-created.txt",
    }[case]
    assert expected_path in message

    record = _record(out)
    assert record["runtime_equal"] is False
    assert expected_path in record["runtime_changed_paths"]
    assert record["runtime_diff"][expected_path]["after"] is not None
    assert _outer_ok(_summary(record)) is False


def test_hermetic_observer_allows_identical_runtime(tmp_path):
    real = _fake_real(tmp_path)
    out = tmp_path / "per-test-safety.jsonl"
    observer = _load_observer(real, out)
    item = SimpleNamespace(nodeid="runtime-identical")

    observer["pytest_runtest_setup"](item)
    observer["pytest_runtest_teardown"](item, None)

    record = _record(out)
    assert record["runtime_equal"] is True
    assert record["runtime_changed_paths"] == []
    assert record["runtime_diff"] == {}
    assert _outer_ok(_summary(record)) is True
