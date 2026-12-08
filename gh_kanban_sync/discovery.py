"""New-repository discovery and the board approval gate.

An unmapped repository never gets a board automatically. Discovery asks once
(a Discord ping plus one blocked approval card), and
``gh-sync approve-board <repo>`` performs the single gated mutation that
creates the board and appends the mapping to ``config.yaml``.

Identity is always the bare repository name (``new-thing``), because that is
what the C2/C3 sibling consumers pass to ``Config.board_for``.  A full GitHub
``org/repo`` name is accepted on input but rejected unless ``org`` is exactly
the configured organisation, then normalised before it is persisted.

The approval card is created ``blocked`` and then explicitly re-kinded with the
supported ``kanban block --kind needs_input`` verb.  ``--initial-status
blocked`` alone leaves ``block_kind`` NULL, which is not the human-input
contract.  Partial progress is recorded in the state ``meta`` table so a retry
never repeats a successful ping/card/block.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from . import actions, notify_lines
from .kanban import scrubbed_env
from .state import utcnow_iso

_UNSAFE_KEY = re.compile(r"[^A-Za-z0-9_./-]")
_SPACE = re.compile(r"\s")
_REPOS_LINE = re.compile(r"^repos:\s*(?:#.*)?$")

_INTENT_KEY = "board_intent:%s"
_PREVIEW_KEY = "board_preview:%s"
_PING_KEY = "board_ping:%s"
_CARD_KEY = "board_approval_card:%s"
_BLOCK_KEY = "board_block:%s"

# GitHub org meta repos (profile README, community-health defaults, shared
# workflow templates).  They are org config, not projects: never ask for a
# board for them.
META_REPOS = frozenset({".github", ".github-private"})


def is_meta_repo(repo: str) -> bool:
    return _short_repo(repo).lower() in META_REPOS


class DiscoveryError(Exception):
    """A discovery/approval precondition failed."""


def kanban_env(config, extra: Optional[dict] = None) -> dict:
    """Env for every ``hermes`` subprocess spawned here.

    Both ``HERMES_HOME`` and ``HERMES_KANBAN_HOME`` point at the same home so
    a run can never fall back to the live boards. Delegate/board context is
    scrubbed by :func:`kanban.scrubbed_env`.
    """
    home = str(Path(config.hermes_home).expanduser())
    env = scrubbed_env(config.hermes_home, {"HERMES_KANBAN_HOME": home})
    if extra:
        for key, value in extra.items():
            env[str(key)] = str(value)
    return env


def _short_repo(repo: str) -> str:
    return str(repo).strip().rstrip("/").rsplit("/", 1)[-1]


def _full_name(config, repo: str) -> str:
    name = _short_repo(repo)
    return "%s/%s" % (config.org, name) if name else ""


def normalize_repo_identity(config, repo: str) -> str:
    """Return the bare repository name, rejecting foreign/invalid identities.

    ``<org>/new-thing`` -> ``new-thing`` only when ``<org>`` is the configured
    org.  A bare ``new-thing`` is accepted as already-normalised.
    """
    if not isinstance(repo, str):
        raise DiscoveryError("invalid repo name %r" % (repo,))
    text = repo.strip()
    if not text or text.endswith("/") or _SPACE.search(text):
        raise DiscoveryError("invalid repo name %r" % (repo,))

    parts = text.split("/")
    if len(parts) == 2:
        org, name = parts
        if not org or not name:
            raise DiscoveryError("invalid repo name %r" % (repo,))
        if org.lower() != str(config.org).lower():
            raise DiscoveryError(
                "repo %r is outside configured org %r" % (text, config.org)
            )
        text = name
    elif len(parts) != 1:
        raise DiscoveryError("invalid repo name %r" % (repo,))

    if not text or text in (".", ".."):
        raise DiscoveryError("invalid repo name %r" % (repo,))
    return text


def is_mapped(config, repo: str) -> bool:
    try:
        name = normalize_repo_identity(config, repo)
    except DiscoveryError:
        return False
    return config.board_for(name) is not None


def board_slug_for(repo: str) -> str:
    """Last path segment, lowercased, non-alphanumerics collapsed to '-'."""
    tail = _short_repo(repo)
    slug = re.sub(r"[^a-z0-9]+", "-", tail.lower()).strip("-")
    return slug or "board"


def board_create_command(config, repo: str, board: str) -> str:
    """The exact one-liner an operator can paste to create the board."""
    workdir = _short_repo(repo)
    return (
        'hermes kanban boards create %s --name "%s" --default-workdir "~/projects/%s"'
        % (board, repo, workdir)
    )


def _mapped_board(config, repo: str) -> Optional[str]:
    try:
        name = normalize_repo_identity(config, repo)
    except DiscoveryError:
        return None
    board = config.board_for(name)
    if board is not None:
        return board
    # Compatibility with a mapping written by the previous (full-name) code.
    return config.board_for(_full_name(config, name))


def _is_known(config, repo: str) -> bool:
    return _mapped_board(config, repo) is not None


def _run_hermes(config, argv):
    return subprocess.run(
        argv,
        env=kanban_env(config),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _parse_card_id(text: str) -> Optional[str]:
    text = text or ""
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value = json.loads(text[index:])
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        if isinstance(value.get("id"), str):
            return value["id"]
        task = value.get("task")
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            return task["id"]
    return None


def _approval_body(config, full: str, name: str, board: str) -> str:
    command = board_create_command(config, full, board)
    return (
        "A new repository `%s` has no Kanban board mapped in gh-kanban-sync.\n"
        "\n"
        "Create the board:\n"
        "\n"
        "    %s\n"
        "\n"
        "Approve with:\n"
        "\n"
        "    gh-sync approve-board %s [--board %s]\n"
        "\n"
        "Revert (remove the board and the config mapping):\n"
        "\n"
        "    hermes kanban boards delete %s\n"
        "\n"
        "then delete the `%s: {board: %s}` line from `repos:` in config.yaml.\n"
        % (full, command, full, board, board, name, board)
    )


def _delivery_ok(result) -> bool:
    """Treat an explicit notification failure as failure, even without raising.

    ``notify`` normally raises ``NotifyError``; a caller/injected notifier may
    instead return ``None``/``False`` or ``{"ok": False}``.  Fail closed rather
    than recording a ping that never reached Discord.
    """
    if result is None or result is False:
        return False
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("delivered") is False:
            return False
    return True


def _flag(ctx, key: str) -> bool:
    return str(ctx.state.meta_get(key, "")) == "1"


def _mark(ctx, key: str) -> None:
    ctx.state.meta_set(key, "1")


def _do_create(ctx, name: str, full: str, slug: str):
    tmp_dir = Path(ctx.config.state_dir) / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(
        dir=str(tmp_dir), prefix="board-approval-", suffix=".md"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_approval_body(ctx.config, full, name, slug))
        argv = [
            "hermes",
            "kanban",
            "--board",
            ctx.config.unmapped_repo.board,
            "create",
            "Create board for %s?" % full,
            "--body-file",
            path,
            "--initial-status",
            "blocked",
            "--idempotency-key",
            "gh-board:%s" % name,
            "--json",
        ]
        proc = _run_hermes(ctx.config, argv)
        if getattr(proc, "returncode", 1) != 0:
            raise DiscoveryError(
                "kanban create failed (rc=%s): %s"
                % (
                    getattr(proc, "returncode", "?"),
                    (getattr(proc, "stderr", "") or "").strip()[:300],
                )
            )
        return _parse_card_id(getattr(proc, "stdout", "") or "")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _block_argv(config, card_id: str) -> list:
    return [
        "hermes",
        "kanban",
        "--board",
        config.unmapped_repo.board,
        "block",
        str(card_id),
        "--kind",
        "needs_input",
    ]


def _do_block(ctx, card_id: str):
    proc = _run_hermes(ctx.config, _block_argv(ctx.config, card_id))
    if getattr(proc, "returncode", 1) != 0:
        raise DiscoveryError(
            "kanban block --kind needs_input failed (rc=%s): %s"
            % (
                getattr(proc, "returncode", "?"),
                (getattr(proc, "stderr", "") or "").strip()[:300],
            )
        )
    return True


def _preview_ask(ctx, name: str, full: str, slug: str) -> None:
    """Record dry-run intent and preview every output without marking it done."""
    ctx.state.meta_set(_INTENT_KEY % name, "dry-run")
    if ctx.state.meta_get(_PREVIEW_KEY % name):
        return
    ctx.state.meta_set(_PREVIEW_KEY % name, utcnow_iso())

    ctx.notify(
        "dev",
        notify_lines.board_ask(full),
        direct=True,
        repo=full,
    )

    actions.apply_gate(
        True,
        ctx.config.state_dir,
        "kanban.create",
        repo=full,
        summary="request board approval for %s" % full,
        payload={
            "scope": "board-approval",
            "repo": full,
            "repo_name": name,
            "board": slug,
            "command": board_create_command(ctx.config, full, slug),
            "block_kind": "needs_input",
        },
        fn=lambda: None,
    )
    actions.apply_gate(
        True,
        ctx.config.state_dir,
        "kanban.edit",
        repo=full,
        summary="prepare board approval card for %s as needs_input" % full,
        payload={
            "scope": "board-approval",
            "repo": full,
            "repo_name": name,
            "board": ctx.config.unmapped_repo.board,
            "requested_board": slug,
            "card_id": None,
            "block_kind": "needs_input",
            "argv": _block_argv(ctx.config, "<card id>"),
        },
        fn=lambda: None,
    )


def ask_for_board(ctx, repo: str) -> None:
    """Ask exactly once for a board for an unmapped repository.

    Outputs are idempotent and their success is recorded separately, so a
    reconcile retry after a failed ping/card/block continues from the failed
    step instead of either dropping the ask or repeating successful outputs.
    """
    name = normalize_repo_identity(ctx.config, repo)
    full = _full_name(ctx.config, name)
    if is_meta_repo(name) or _is_known(ctx.config, name):
        return

    unmapped_board = ctx.config.unmapped_repo.board
    slug = board_slug_for(name)
    if ctx.dry_run:
        _preview_ask(ctx, name, full, slug)
        return

    ctx.state.meta_set(_INTENT_KEY % name, "live")

    if not _flag(ctx, _PING_KEY % name):
        result = ctx.notify(
            "dev",
            notify_lines.board_ask(full),
            direct=True,
            repo=full,
        )
        if not _delivery_ok(result):
            raise DiscoveryError("board approval ping failed for %s" % full)
        _mark(ctx, _PING_KEY % name)

    card_id = ctx.state.meta_get(_CARD_KEY % name)
    if not card_id:
        gate = actions.apply_gate(
            ctx.dry_run,
            ctx.config.state_dir,
            "kanban.create",
            repo=full,
            summary="request board approval for %s" % full,
            payload={
                "scope": "board-approval",
                "repo": full,
                "repo_name": name,
                "board": slug,
                "command": board_create_command(ctx.config, full, slug),
                "block_kind": "needs_input",
            },
            fn=lambda: _do_create(ctx, name, full, slug),
        )
        if not gate.executed:
            return
        card_id = gate.result
        if not card_id:
            raise DiscoveryError(
                "kanban create returned no card id for %s" % full
            )
        ctx.state.meta_set(_CARD_KEY % name, str(card_id))

    if card_id and not _flag(ctx, _BLOCK_KEY % name):
        gate = actions.apply_gate(
            ctx.dry_run,
            ctx.config.state_dir,
            "kanban.edit",
            repo=full,
            summary="prepare board approval card %s as needs_input" % card_id,
            payload={
                "scope": "board-approval",
                "repo": full,
                "repo_name": name,
                "board": unmapped_board,
                "requested_board": slug,
                "card_id": str(card_id),
                "block_kind": "needs_input",
                "argv": _block_argv(ctx.config, str(card_id)),
            },
            fn=lambda: _do_block(ctx, str(card_id)),
        )
        if not gate.executed:
            return
        _mark(ctx, _BLOCK_KEY % name)

    # Reserve the pending approval only after every real output exists.  A
    # dry-run never reaches this line, so it cannot permanently suppress the
    # live rollout.
    if card_id and _flag(ctx, _BLOCK_KEY % name):
        ctx.state.request_board_approval(name)


def handle_repository(ctx, payload) -> None:
    if not isinstance(payload, dict):
        return
    if payload.get("action") not in ("created", "unarchived"):
        return
    repository = payload.get("repository") or {}
    if not isinstance(repository, dict):
        return
    if repository.get("archived") is True or repository.get("disabled") is True:
        return
    full = repository.get("full_name")
    try:
        name = normalize_repo_identity(ctx.config, full)
    except DiscoveryError:
        return
    if _is_known(ctx.config, name):
        return
    ask_for_board(ctx, name)


def handle_installation_repositories(ctx, payload) -> None:
    if not isinstance(payload, dict):
        return
    installation = payload.get("installation") or {}
    if isinstance(installation, dict):
        account = installation.get("account") or {}
        login = account.get("login") if isinstance(account, dict) else None
        if login and str(login).lower() != str(ctx.config.org).lower():
            return

    added = payload.get("repositories_added") or []
    if not isinstance(added, (list, tuple)):
        return
    for entry in added:
        if not isinstance(entry, dict):
            continue
        if entry.get("archived") is True or entry.get("disabled") is True:
            continue
        try:
            name = normalize_repo_identity(ctx.config, entry.get("full_name"))
        except DiscoveryError:
            continue
        if _is_known(ctx.config, name):
            continue
        ask_for_board(ctx, name)


def discovery_reconciler(ctx, repo_full_name) -> None:
    if not repo_full_name:
        return
    try:
        name = normalize_repo_identity(ctx.config, repo_full_name)
    except DiscoveryError:
        return
    if _is_known(ctx.config, name):
        return
    ask_for_board(ctx, name)


def _yaml_key(value: str) -> str:
    if _UNSAFE_KEY.search(value):
        return json.dumps(value)
    return value


def _add_repo_mapping(path: Path, repo: str, board: str, full: str = "") -> None:
    """Append ``repo: {board: board}`` to the ``repos:`` block, preserving text."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DiscoveryError("cannot read config %s: %s" % (path, exc))

    lines = text.splitlines(keepends=True)
    repos_index = None
    for index, line in enumerate(lines):
        if _REPOS_LINE.match(line.rstrip("\r\n")):
            repos_index = index
            break
    if repos_index is None:
        raise DiscoveryError("config %s has no top-level repos: section" % path)

    end = repos_index + 1
    last_content = repos_index
    indent = None
    while end < len(lines):
        line = lines[end]
        stripped = line.strip()
        if stripped and not line[:1].isspace():
            break
        if stripped:
            last_content = end
            if indent is None:
                indent = len(line) - len(line.lstrip())
        end += 1

    names = set()
    for line in lines[repos_index + 1:end]:
        match = re.match(r"^\s+([^:#][^:]*):", line)
        if match:
            names.add(match.group(1).strip().strip("\"'"))

    if repo in names or (full and full in names):
        raise DiscoveryError("%s is already mapped in %s" % (repo, path))

    if indent is None:
        indent = 2
    new_line = "%s%s: {board: %s}\n" % (
        " " * indent,
        _yaml_key(repo),
        _yaml_key(board),
    )
    lines.insert(last_content + 1, new_line)
    new_text = "".join(lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        raise DiscoveryError("cannot write config %s: %s" % (path, exc))


def _finish_approval_card(ctx, name: str, full: str, board: str, card_id: str) -> None:
    unmapped_board = ctx.config.unmapped_repo.board

    def _comment():
        proc = _run_hermes(
            ctx.config,
            [
                "hermes",
                "kanban",
                "--board",
                unmapped_board,
                "comment",
                card_id,
                "Board %s created and %s mapped." % (board, full),
            ],
        )
        if getattr(proc, "returncode", 1) != 0:
            raise DiscoveryError("kanban comment failed")
        return True

    def _complete():
        proc = _run_hermes(
            ctx.config,
            [
                "hermes",
                "kanban",
                "--board",
                unmapped_board,
                "complete",
                card_id,
                "--summary",
                "board %s created" % board,
            ],
        )
        if getattr(proc, "returncode", 1) != 0:
            raise DiscoveryError("kanban complete failed")
        return True

    try:
        actions.apply_gate(
            ctx.dry_run,
            ctx.config.state_dir,
            "kanban.comment",
            repo=full,
            summary="comment on board approval card %s" % card_id,
            payload={
                "board": unmapped_board,
                "card_id": card_id,
                "text": "board created",
            },
            fn=_comment,
        )
        actions.apply_gate(
            ctx.dry_run,
            ctx.config.state_dir,
            "kanban.complete",
            repo=full,
            summary="complete board approval card %s" % card_id,
            payload={"board": unmapped_board, "card_id": card_id},
            fn=_complete,
        )
    except Exception:
        ctx.logger.exception(
            "could not close board approval card %s" % card_id,
            extra={"event": "discovery.approval_card"},
        )


def approve_board(ctx, repo: str, board: Optional[str] = None) -> dict:
    """Create the board and append the bare repo mapping, through one gate."""
    name = normalize_repo_identity(ctx.config, repo)
    full = _full_name(ctx.config, name)

    board = (board or board_slug_for(name)).strip()
    if not board or _SPACE.search(board):
        raise DiscoveryError("invalid board slug %r" % (board,))

    existing = _mapped_board(ctx.config, name)
    if existing is not None:
        raise DiscoveryError("%s is already mapped to board %s" % (full, existing))

    if ctx.config.source_path is None:
        raise DiscoveryError("no config file to update")
    config_path = Path(ctx.config.source_path)

    def _do_create():
        proc = _run_hermes(
            ctx.config, ["hermes", "kanban", "boards", "create", board]
        )
        if getattr(proc, "returncode", 1) != 0:
            raise DiscoveryError(
                "kanban boards create failed (rc=%s): %s"
                % (
                    getattr(proc, "returncode", "?"),
                    (getattr(proc, "stderr", "") or "").strip()[:300],
                )
            )
        _add_repo_mapping(config_path, name, board, full=full)
        return {"board": board, "config_path": str(config_path), "repo": name}

    gate = actions.apply_gate(
        ctx.dry_run,
        ctx.config.state_dir,
        "kanban.create",
        repo=full,
        summary="create board %s and map %s" % (board, full),
        payload={
            "scope": "board",
            "repo": full,
            "repo_name": name,
            "board": board,
        },
        fn=_do_create,
    )

    if not gate.executed:
        return {
            "ok": True,
            "repo": name,
            "board": board,
            "board_created": False,
            "config_path": str(config_path),
            "dry_run": True,
        }

    decided = ctx.state.decide_board_approval(name, "approved")
    if not decided and full != name:
        ctx.state.decide_board_approval(full, "approved")

    card_id = ctx.state.meta_get(_CARD_KEY % name)
    if not card_id and full != name:
        card_id = ctx.state.meta_get(_CARD_KEY % full)
    if card_id:
        _finish_approval_card(ctx, name, full, board, str(card_id))

    ctx.notify(
        "dev",
        notify_lines.board_ask(full, board=board),
        direct=True,
        repo=full,
    )

    return {
        "ok": True,
        "repo": name,
        "board": board,
        "board_created": True,
        "config_path": str(config_path),
        "dry_run": False,
    }
