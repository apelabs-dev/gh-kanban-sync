"""Kanban CLI adapter.

Every call is an argv list (never a shell string) executed with a scrubbed
environment so delegate-child contexts cannot block mutations and so we can
never inherit a live board selection. Read-only commands are always executed;
every mutation is self-gated through :func:`actions.apply_gate`, so DRY_RUN is
enforced here even when a handler calls a method directly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from . import actions

SCRUB_ENV_VARS = (
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_KANBAN_TASK",
    "HERMES_KANBAN_DB",
    "HERMES_KANBAN_BOARD",
    "HERMES_KANBAN_WORKSPACE",
    "HERMES_KANBAN_WORKSPACES_ROOT",
)


class KanbanError(Exception):
    def __init__(self, argv, rc: int, stderr: str = "", message: str = "") -> None:
        self.argv = list(argv)
        self.rc = rc
        self.stderr = stderr or ""
        detail = message or self.stderr.strip()[:500]
        super().__init__(
            "kanban command failed (rc=%s): %s%s"
            % (rc, " ".join(self.argv), (" :: " + detail) if detail else "")
        )


class UngatedAdapter(KanbanError):
    """Raised when a mutation is attempted on an adapter with no dry_run mode."""

    def __init__(self) -> None:
        super().__init__(
            [],
            0,
            message=(
                "KanbanAdapter was constructed without dry_run; refusing to mutate. "
                "Pass dry_run=True/False (and state_dir) so the gate can decide."
            ),
        )


def _is_within(path: Path, root: Path) -> bool:
    """True when *path* is *root* or lives underneath it (3.8-compatible)."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def scrubbed_env(
    home: Any,
    extra: Optional[dict] = None,
    *,
    shared_home: Optional[Any] = None,
) -> dict:
    """Build a subprocess env pinned to a Kanban root with live context removed.

    By default the root is *home* (the invoking ``$HERMES_HOME``): a worker
    profile therefore cannot see the live boards. ``HERMES_KANBAN_HOME`` is
    always set explicitly, because Hermes' ``kanban_home()`` honours it above
    everything and collapses a ``HERMES_HOME`` under the native ``~/.hermes``
    back to the shared root. A stale inherited ``HERMES_KANBAN_DB`` or board
    selection would otherwise leak live state into the child.

    The one documented relaxation is *shared_home* (``kanban.shared_home``):
    when set, the exported root becomes that explicit shared root instead of
    the invoking profile home. An inherited ``HERMES_KANBAN_DB`` is preserved
    only when it already points inside the shared root; everything else stays
    scrubbed, and ``extra`` still cannot re-introduce a live Kanban root or
    board selection.
    """
    base = (
        Path(shared_home).expanduser()
        if shared_home
        else Path(home).expanduser()
    )
    resolved_home = str(base)
    inherited_db = os.environ.get("HERMES_KANBAN_DB")
    env = dict(os.environ)
    for key in SCRUB_ENV_VARS:
        env.pop(key, None)
    env["HERMES_HOME"] = resolved_home
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    if extra:
        for key, value in extra.items():
            env[str(key)] = str(value)
    env["HERMES_KANBAN_HOME"] = resolved_home
    if shared_home and inherited_db:
        inherited = Path(inherited_db).expanduser()
        try:
            within = _is_within(inherited.resolve(), base.resolve())
        except OSError:
            within = False
        if within:
            env["HERMES_KANBAN_DB"] = inherited_db
        else:
            env.pop("HERMES_KANBAN_DB", None)
    else:
        env.pop("HERMES_KANBAN_DB", None)
    env.pop("HERMES_KANBAN_BOARD", None)
    return env


SPECIFY_TRIAGE_SNIPPET = """
import os
import sys
from pathlib import Path

for root in (
    os.environ.get("HERMES_AGENT_ROOT"),
    str(Path.home() / ".hermes" / "hermes-agent"),
):
    if root and Path(root).is_dir() and root not in sys.path:
        sys.path.insert(0, root)

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

card_id, board = sys.argv[1], sys.argv[2]
with kbc.connect_closing(board=board) as conn:
    promoted = kb.specify_triage_task(conn, card_id, author="gh-sync")
print("promoted:", bool(promoted))
""".strip()


def _hermes_agent_root():
    """Agent root discovered from the already-imported core, if present."""
    module = sys.modules.get("hermes_cli")
    module_file = getattr(module, "__file__", None)
    if not module_file:
        return None
    root = Path(module_file).resolve().parents[1]
    return str(root) if root.is_dir() else None


DEFAULT_KANBAN_TIMEOUT = 120


def _default_runner(argv, env, timeout=None):
    return subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=(
            DEFAULT_KANBAN_TIMEOUT if timeout is None else timeout
        ),
        check=False,
    )


def _extract_json(text: str, expect: type):
    """Find the first parseable JSON array/object in CLI output."""
    if not text:
        return [] if expect is list else {}
    starts = [i for i, char in enumerate(text) if char in "[{"]
    if not starts:
        return [] if expect is list else {}
    value = None
    for start in starts:
        try:
            value = json.loads(text[start:])
            break
        except json.JSONDecodeError:
            continue
    if value is None:
        raise json.JSONDecodeError("no JSON payload found", text, 0)
    if expect is list and isinstance(value, dict):
        return [value]
    return value


class KanbanAdapter:
    def __init__(
        self,
        home: Any,
        runner=None,
        env: Optional[dict] = None,
        tmp_dir: Optional[Any] = None,
        dry_run: Optional[bool] = None,
        state_dir: Optional[Any] = None,
        shared_home: Optional[Any] = None,
    ) -> None:
        self.home = Path(home).expanduser()
        self.shared_home = (
            Path(shared_home).expanduser() if shared_home else None
        )
        self.runner = runner or _default_runner
        self.env = env or {}
        self.tmp_dir = (
            Path(tmp_dir).expanduser()
            if tmp_dir is not None
            else self.home / "gh-kanban-sync" / "tmp"
        )
        self.dry_run = dry_run
        if state_dir is not None:
            self.state_dir = Path(state_dir).expanduser()
        elif tmp_dir is not None:
            self.state_dir = Path(tmp_dir).expanduser().parent
        else:
            self.state_dir = self.home / "gh-kanban-sync"

    # -- mutation gate ------------------------------------------------
    def _gate(
        self,
        op: str,
        *,
        repo: Optional[str],
        summary: str,
        payload: dict,
        fn,
    ):
        if self.dry_run is None:
            raise UngatedAdapter()
        return actions.apply_gate(
            self.dry_run,
            self.state_dir,
            op,
            repo=repo,
            summary=summary,
            payload=payload,
            fn=fn,
        )

    @staticmethod
    def _dry_run_result(op: str, card_id: Optional[str], *, create: bool = False) -> dict:
        result = {"ok": True, "dry_run": True, "op": op, "card_id": card_id}
        if create:
            result["id"] = None
        return result

    # -- plumbing -----------------------------------------------------
    def _argv(self, board: str, *parts: str) -> list[str]:
        return ["hermes", "kanban", "--board", str(board)] + list(parts)

    def _run(
        self,
        argv: list[str],
        env_extra: Optional[dict] = None,
        timeout: Optional[float] = None,
    ):
        env = scrubbed_env(
            self.home, self.env, shared_home=self.shared_home
        )
        if env_extra:
            for key, value in env_extra.items():
                env[str(key)] = str(value)
        if timeout is None:
            proc = self.runner(argv, env)
        else:
            proc = self.runner(argv, env, timeout=timeout)
        rc = getattr(proc, "returncode", 0)
        if rc != 0:
            stderr = getattr(proc, "stderr", "") or ""
            raise KanbanError(argv, rc, stderr)
        return proc

    def _run_json(
        self,
        argv: list[str],
        expect: type = dict,
        timeout: Optional[float] = None,
    ):
        proc = self._run(argv, timeout=timeout)
        stdout = getattr(proc, "stdout", "") or ""
        try:
            return _extract_json(stdout, expect)
        except json.JSONDecodeError:
            raise KanbanError(argv, 0, stdout, "could not parse JSON output")

    @staticmethod
    def _ok(card_id: str, **extra) -> dict:
        result = {"ok": True, "card_id": card_id}
        result.update(extra)
        return result

    # -- mutations ----------------------------------------------------
    def create_card(
        self,
        repo: str,
        number: int,
        *,
        kind: str,
        title: str,
        body: str,
        board: Optional[str] = None,
        triage: bool = True,
        assignee: Optional[str] = None,
        parents=(),
        workspace: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        if not board:
            raise ValueError("create_card requires a board")
        parents = list(parents)
        key = idempotency_key or "gh:%s#%s" % (repo, number)

        def _do_create() -> dict:
            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            fd, path = tempfile.mkstemp(
                dir=str(self.tmp_dir), prefix="body-", suffix=".md"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(body or "")
                argv = self._argv(board, "create", title, "--body-file", path)
                if triage:
                    argv += ["--triage"]
                if assignee:
                    argv += ["--assignee", assignee]
                for parent in parents:
                    argv += ["--parent", str(parent)]
                if workspace:
                    argv += ["--workspace", workspace]
                argv += ["--idempotency-key", key, "--json"]
                return self._run_json(argv, dict)
            finally:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass

        payload = {
            "board": board,
            "repo": repo,
            "number": int(number),
            "kind": kind,
            "title": title,
            "body": body,
            "triage": bool(triage),
            "assignee": assignee,
            "parents": parents,
            "workspace": workspace,
        }
        payload["idempotency_key"] = key
        gate = self._gate(
            "kanban.create",
            repo=repo,
            summary="create %s card for %s#%s" % (kind, repo, number),
            payload=payload,
            fn=_do_create,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.create", None, create=True)
        return gate.result

    def edit_card(
        self,
        card_id: str,
        *,
        board: str,
        title: Optional[str] = None,
        body: Optional[str] = None,
        repo: Optional[str] = None,
    ) -> dict:
        def _do_edit() -> dict:
            argv = self._argv(board, "edit", card_id)
            if title is not None:
                argv += ["--title", title]
            if body is not None:
                argv += ["--body", body]
            self._run(argv)
            return self._ok(card_id, title=title, body=body)

        payload = {
            "board": board,
            "card_id": card_id,
            "title": title,
            "body": body,
        }
        gate = self._gate(
            "kanban.edit",
            repo=repo,
            summary="edit card %s" % card_id,
            payload=payload,
            fn=_do_edit,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.edit", card_id)
        return gate.result

    def comment(
        self,
        card_id: str,
        text: str,
        *,
        board: str,
        repo: Optional[str] = None,
    ) -> dict:
        def _do_comment() -> dict:
            argv = self._argv(board, "comment", card_id, text)
            self._run(argv)
            return self._ok(card_id, comment=text)

        payload = {"board": board, "card_id": card_id, "text": text}
        gate = self._gate(
            "kanban.comment",
            repo=repo,
            summary="comment on card %s" % card_id,
            payload=payload,
            fn=_do_comment,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.comment", card_id)
        return gate.result

    def complete(
        self,
        card_id: str,
        *,
        board: str,
        summary: Optional[str] = None,
        repo: Optional[str] = None,
        force: bool = False,
    ) -> dict:
        def _do_complete() -> dict:
            argv = self._argv(board, "complete", card_id)
            if summary:
                argv += ["--summary", summary]
            if force:
                argv += ["--force"]
            self._run(argv)
            return self._ok(card_id, summary=summary)

        payload = {
            "board": board,
            "card_id": card_id,
            "summary": summary,
            "force": bool(force),
        }
        gate = self._gate(
            "kanban.complete",
            repo=repo,
            summary="complete card %s%s" % (card_id, " (force)" if force else ""),
            payload=payload,
            fn=_do_complete,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.complete", card_id)
        return gate.result

    def archive(
        self, card_id: str, *, board: str, repo: Optional[str] = None
    ) -> dict:
        def _do_archive() -> dict:
            argv = self._argv(board, "archive", card_id)
            self._run(argv)
            return self._ok(card_id)

        payload = {"board": board, "card_id": card_id}
        gate = self._gate(
            "kanban.archive",
            repo=repo,
            summary="archive card %s" % card_id,
            payload=payload,
            fn=_do_archive,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.archive", card_id)
        return gate.result

    def link(
        self,
        parent_id: str,
        child_id: str,
        *,
        board: str,
        repo: Optional[str] = None,
    ) -> dict:
        def _do_link() -> dict:
            argv = self._argv(board, "link", parent_id, child_id)
            self._run(argv)
            return self._ok(child_id, parent_id=parent_id)

        payload = {"board": board, "parent_id": parent_id, "child_id": child_id}
        gate = self._gate(
            "kanban.link",
            repo=repo,
            summary="link %s under %s" % (child_id, parent_id),
            payload=payload,
            fn=_do_link,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.link", child_id)
        return gate.result

    def reopen(
        self,
        card_id: str,
        *,
        board: str,
        repo: Optional[str] = None,
        reason: str,
    ) -> dict:
        def _do_reopen() -> dict:
            argv = self._argv(
                board, "reopen", card_id, "--reason", str(reason)
            )
            self._run(argv)
            return self._ok(card_id, reason=reason)

        payload = {"board": board, "card_id": card_id, "reason": reason}
        gate = self._gate(
            "kanban.reopen",
            repo=repo,
            summary="reopen card %s (%s)" % (card_id, reason),
            payload=payload,
            fn=_do_reopen,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.reopen", card_id)
        return gate.result

    def reclaim(
        self,
        card_id: str,
        *,
        board: str,
        repo: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> dict:
        def _do_reclaim() -> dict:
            argv = self._argv(board, "reclaim", card_id)
            if reason:
                argv += ["--reason", str(reason)]
            self._run(argv)
            return self._ok(card_id, reason=reason)

        payload = {"board": board, "card_id": card_id, "reason": reason}
        gate = self._gate(
            "kanban.reclaim",
            repo=repo,
            summary="reclaim card %s%s"
            % (card_id, (" (%s)" % reason) if reason else ""),
            payload=payload,
            fn=_do_reclaim,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.reclaim", card_id)
        return gate.result

    def link_ref(
        self,
        card_id: str,
        target: str,
        *,
        board: str,
        repo: Optional[str] = None,
        note: Optional[str] = None,
    ) -> dict:
        def _do_link_ref() -> dict:
            argv = self._argv(board, "link-ref", card_id, target)
            if note:
                argv += ["--note", str(note)]
            self._run(argv)
            return self._ok(card_id, target=target, note=note)

        payload = {
            "board": board,
            "card_id": card_id,
            "target": target,
            "note": note,
        }
        gate = self._gate(
            "kanban.link_ref",
            repo=repo,
            summary="link-ref card %s -> %s" % (card_id, target),
            payload=payload,
            fn=_do_link_ref,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.link_ref", card_id)
        return gate.result

    def assign(
        self,
        card_id: str,
        profile: str,
        *,
        board: str,
        repo: Optional[str] = None,
    ) -> dict:
        def _do_assign() -> dict:
            argv = self._argv(board, "assign", card_id, profile)
            self._run(argv)
            return self._ok(card_id, assignee=profile)

        payload = {"board": board, "card_id": card_id, "profile": profile}
        gate = self._gate(
            "kanban.assign",
            repo=repo,
            summary="assign card %s to %s" % (card_id, profile),
            payload=payload,
            fn=_do_assign,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.assign", card_id)
        return gate.result

    def unblock(
        self, card_id: str, *, board: str, repo: Optional[str] = None
    ) -> dict:
        def _do_unblock() -> dict:
            argv = self._argv(board, "unblock", card_id)
            self._run(argv)
            return self._ok(card_id)

        payload = {"board": board, "card_id": card_id}
        gate = self._gate(
            "kanban.unblock",
            repo=repo,
            summary="unblock card %s" % card_id,
            payload=payload,
            fn=_do_unblock,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.unblock", card_id)
        return gate.result

    def promote(
        self, card_id: str, *, board: str, repo: Optional[str] = None
    ) -> dict:
        def _do_promote() -> dict:
            argv = self._argv(board, "promote", card_id)
            self._run(argv)
            return self._ok(card_id)

        payload = {"board": board, "card_id": card_id}
        gate = self._gate(
            "kanban.promote",
            repo=repo,
            summary="promote card %s" % card_id,
            payload=payload,
            fn=_do_promote,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.promote", card_id)
        return gate.result

    def reopen_review(
        self, card_id: str, *, board: str, repo: Optional[str] = None
    ) -> dict:
        def _do_reopen_review() -> dict:
            argv = self._argv(board, "reopen-review", card_id)
            self._run(argv)
            return self._ok(card_id)

        payload = {"board": board, "card_id": card_id}
        gate = self._gate(
            "kanban.reopen_review",
            repo=repo,
            summary="reopen review card %s" % card_id,
            payload=payload,
            fn=_do_reopen_review,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.reopen_review", card_id)
        return gate.result

    def specify_triage_card(
        self, card_id: str, *, board: str, repo: Optional[str] = None
    ) -> dict:
        """Move a card out of Triage without the LLM specifier.

        Runs the Hermes core ``specify_triage_task`` under the current
        interpreter with the scrubbed environment, so the board root is the
        same throwaway/real home the CLI adapter uses.
        """

        def _do_specify() -> dict:
            argv = [
                sys.executable,
                "-c",
                SPECIFY_TRIAGE_SNIPPET,
                str(card_id),
                str(board),
            ]
            root = _hermes_agent_root()
            env_extra = {"HERMES_AGENT_ROOT": root} if root else None
            proc = self._run(argv, env_extra=env_extra)
            stdout = getattr(proc, "stdout", "") or ""
            promoted = "promoted: True" in stdout
            return self._ok(card_id, promoted=promoted)

        payload = {"board": board, "card_id": card_id}
        gate = self._gate(
            "kanban.specify",
            repo=repo,
            summary="specify triage card %s" % card_id,
            payload=payload,
            fn=_do_specify,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.specify", card_id)
        return gate.result

    def notify_subscribe(
        self,
        card_id: str,
        platform: str,
        chat_id: str,
        *,
        board: str,
        thread_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        delivery_mode: Optional[str] = None,
        repo: Optional[str] = None,
    ) -> dict:
        def _do_subscribe() -> dict:
            argv = self._argv(board, "notify-subscribe", card_id,
                               "--platform", platform, "--chat-id", chat_id)
            if thread_id:
                argv += ["--thread-id", thread_id]
            if chat_type:
                argv += ["--chat-type", chat_type]
            if delivery_mode:
                argv += ["--delivery-mode", delivery_mode]
            self._run(argv)
            return self._ok(card_id, platform=platform, chat_id=chat_id)

        payload = {
            "board": board,
            "card_id": card_id,
            "platform": platform,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "chat_type": chat_type,
            "delivery_mode": delivery_mode,
        }
        gate = self._gate(
            "kanban.notify_subscribe",
            repo=repo,
            summary="subscribe %s to card %s" % (platform, card_id),
            payload=payload,
            fn=_do_subscribe,
        )
        if not gate.executed:
            return self._dry_run_result("kanban.notify_subscribe", card_id)
        return gate.result

    # -- reads (always executed) -------------------------------------
    def show(
        self,
        card_id: str,
        *,
        board: str,
        timeout: Optional[float] = None,
    ) -> dict:
        argv = self._argv(board, "show", card_id, "--json")
        return self._run_json(argv, dict, timeout=timeout)

    def list(self, board: str, **filters) -> list:
        supported = {
            "status": "--status",
            "assignee": "--assignee",
            "tenant": "--tenant",
            "session": "--session",
            "sort": "--sort",
            "workflow_template_id": "--workflow-template-id",
            "step_key": "--step-key",
        }
        argv = self._argv(board, "list")
        for key, value in filters.items():
            if key == "archived":
                if value:
                    argv.append("--archived")
                continue
            if key == "mine":
                if value:
                    argv.append("--mine")
                continue
            if key not in supported:
                raise ValueError("unsupported list filter %r" % key)
            argv += [supported[key], str(value)]
        argv.append("--json")
        return self._run_json(argv, list)
