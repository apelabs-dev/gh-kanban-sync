"""Context object passed to every handler and reconciler."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import actions, capabilities as capabilities_module
from . import notify as notify_module
from .auth import AppAuth
from .config import Config, hermes_home
from .gh import GitHub
from .kanban import KanbanAdapter
from .logging_setup import debug_enabled, setup_logging
from .state import State
from .transport import Transport, UrllibTransport

# One-time startup fallbacks proven already safe on a stock Hermes. Only the
# primitives that are actually missing produce a note.
_MISSING_CAPABILITY_NOTES = (
    (
        "reopen",
        "a comment-only 'operator must reopen' breadcrumb on done review cards",
        "reopen",
    ),
    (
        "link-ref",
        "a plain comment naming the review card instead of a cross-board "
        "reference",
        "link_ref",
    ),
)


@dataclass
class Context:
    config: Config
    state: State
    kanban: KanbanAdapter
    notify_fn: Callable
    gh: Optional[GitHub]
    dry_run: bool
    logger: logging.Logger
    delivery_id: Optional[str] = None
    capabilities: Optional[capabilities_module.Capabilities] = None

    def caps(self) -> capabilities_module.Capabilities:
        """Lazily detect (once per Context) which primitives exist."""
        if self.capabilities is None:
            caps = capabilities_module.detect(self.kanban)
            self.capabilities = caps
            _note_missing_capabilities(self, caps)
        return self.capabilities

    def card_for(self, repo, kind, number) -> Optional[str]:
        entity = self.state.get_entity(repo, kind, int(number))
        return entity.card_id if entity else None

    def notify(
        self, kind: str, text: str, *, direct: bool = False, repo: Optional[str] = None
    ):
        return self.notify_fn(self, kind, text, direct=direct, repo=repo)

    def act(self, op, **kwargs) -> actions.ActResult:
        return actions.act(self, op, **kwargs)

    def close(self) -> None:
        self.state.close()


def force_direct_notify(ctx: Context) -> Context:
    """Make every ``ctx.notify`` use the webhook (``direct=True``) channel.

    A route script's stdout is its payload channel, so the cron ``direct=False``
    path (which prints ``[#dev] ...``) must never be used there. In dry-run this
    records a ``discord.send`` entry instead of sending anything.
    """

    def _direct_notify(
        context, kind: str, text: str, *, direct: bool = False, repo=None
    ):
        return notify_module.notify(
            context, kind, text, direct=True, repo=repo
        )

    ctx.notify_fn = _direct_notify
    return ctx


def _note_missing_capabilities(ctx: Context, caps) -> None:
    # Only a trusted probe can prove a primitive is absent. A failed probe
    # ("assumed") and an explicit env override are not evidence of a missing
    # primitive, so they never emit a note.
    if getattr(caps, "source", None) != "probe" or not caps.missing():
        return
    for cap, fallback, attr in _MISSING_CAPABILITY_NOTES:
        if not getattr(caps, attr):
            capabilities_module.note_missing(ctx, cap, fallback)


def _warn_stray_profile_state(logger: logging.Logger, state_dir: Path) -> None:
    """Name a leftover profile state database that this run will not use.

    Only a profile home (``.../profiles/<name>``) can carry a stray state: the
    root daemon's state is the resolved one. The file is never deleted,
    migrated or renamed here; the warning exists so a silent split cannot
    return unnoticed.
    """
    home = hermes_home()
    if home.parent.name != "profiles" or not home.name:
        return
    stray = home / "gh-kanban-sync" / "state.db"
    resolved = Path(state_dir) / "state.db"
    if stray == resolved or not stray.exists():
        return
    logger.warning(
        "profile state database %s exists but this invocation uses %s; "
        "the profile state is ignored (remove it once no worker needs it)"
        % (stray, resolved),
        extra={"event": "config.stray_profile_state"},
    )


def build_context(
    config: Config,
    *,
    transport: Optional[Transport] = None,
    runner=None,
) -> Context:
    state_dir = Path(config.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    state = State(state_dir / "state.db")
    state.migrate()

    logger = setup_logging(state_dir, debug=debug_enabled())
    _warn_stray_profile_state(logger, state_dir)
    kanban = KanbanAdapter(
        config.hermes_home,
        runner=runner,
        tmp_dir=state_dir / "tmp",
        dry_run=config.dry_run,
        state_dir=state_dir,
        shared_home=config.shared_kanban_home,
    )

    gh = None
    if config.github.app_id is not None:
        shared_transport = transport or UrllibTransport()
        auth = AppAuth(
            config.github.app_id,
            config.github.private_key_path,
            shared_transport,
            api_url=config.github.api_url,
        )
        gh = GitHub(
            config,
            auth,
            transport=shared_transport,
            installation_id=config.installation_id,
            log=logger,
        )

    ctx = Context(
        config=config,
        state=state,
        kanban=kanban,
        notify_fn=notify_module.notify,
        gh=gh,
        dry_run=config.dry_run,
        logger=logger,
    )
    if gh is not None:
        gh.bind_context(ctx)

    # Capability detection stays lazy on purpose. Eagerly probing from
    # build_context would shell out during dry-run (whose contract is "no
    # subprocess at all", see tests/test_actions_dryrun.py) and would add a
    # stray `hermes` invocation to the cron wrapper's captured output. The
    # probe therefore runs the first time a handler needs a primitive, and the
    # one-time notes fire then.
    return ctx
