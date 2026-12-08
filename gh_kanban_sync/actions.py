"""The single mutation gate.

Every would-be side effect in the engine goes through :func:`act`. In dry-run
mode ``fn`` is never called; instead one JSON object is appended to
``dry-run.jsonl``. In live mode ``fn`` runs and an audit line is appended to
``sync-actions.jsonl``.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .state import utcnow_iso

OPS = (
    "kanban.create",
    "kanban.edit",
    "kanban.comment",
    "kanban.complete",
    "kanban.archive",
    "kanban.link",
    "kanban.assign",
    "kanban.unblock",
    "kanban.promote",
    "kanban.reopen",
    "kanban.reclaim",
    "kanban.link_ref",
    "kanban.reopen_review",
    "kanban.specify",
    "kanban.notify_subscribe",
    "github.write",
    "discord.send",
)

_LOCK = threading.Lock()
_GATE = threading.local()


@dataclass
class ActResult:
    executed: bool
    payload: dict
    result: Any = None


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with _LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass


def apply_gate(
    dry_run: bool,
    state_dir: Any,
    op: str,
    *,
    repo: Optional[str],
    summary: str,
    payload: dict,
    fn: Callable[[], Any],
) -> ActResult:
    """Run *fn* or record it, without needing a Context.

    Adapter mutations call this directly so a handler cannot bypass the gate by
    calling a Kanban method outside ``ctx.act``. Nested gates (for example
    ``ctx.act(..., fn=lambda: ctx.kanban.comment(...))``) defer to the
    enclosing gate: they execute ``fn`` but never append a second record.
    """
    if op not in OPS:
        raise ValueError("unknown action op %r (known: %s)" % (op, ", ".join(OPS)))

    depth = getattr(_GATE, "depth", 0)
    if depth > 0:
        return ActResult(executed=True, payload=payload, result=fn())

    _GATE.depth = depth + 1
    try:
        record = {
            "ts": utcnow_iso(),
            "op": op,
            "repo": repo,
            "summary": summary,
            "payload": payload,
        }
        state_dir = Path(state_dir)

        if dry_run:
            _append(state_dir / "dry-run.jsonl", record)
            return ActResult(executed=False, payload=payload, result=None)

        result = fn()
        live_record = dict(record)
        live_record["executed"] = True
        _append(state_dir / "sync-actions.jsonl", live_record)
        return ActResult(executed=True, payload=payload, result=result)
    finally:
        _GATE.depth = depth


def act(
    ctx,
    op: str,
    *,
    repo: Optional[str],
    summary: str,
    payload: dict,
    fn: Callable[[], Any],
) -> ActResult:
    return apply_gate(
        ctx.dry_run,
        ctx.config.state_dir,
        op,
        repo=repo,
        summary=summary,
        payload=payload,
        fn=fn,
    )


def dry_run_summary(path: Any) -> dict:
    path = Path(path)
    if not path.exists():
        return {"total": 0, "first_ts": None, "last_ts": None, "by_repo_op": []}

    counts: dict[tuple[Optional[str], str], int] = {}
    first_ts = None
    last_ts = None
    total = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            key = (record.get("repo"), record.get("op") or "?")
            counts[key] = counts.get(key, 0) + 1
            ts = record.get("ts")
            if ts:
                first_ts = ts if first_ts is None or ts < first_ts else first_ts
                last_ts = ts if last_ts is None or ts > last_ts else last_ts

    by_repo_op = [
        {"repo": repo, "op": op, "count": count}
        for (repo, op), count in sorted(
            counts.items(), key=lambda item: (item[0][0] or "", item[0][1])
        )
    ]
    return {
        "total": total,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "by_repo_op": by_repo_op,
    }
