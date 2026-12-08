"""Hermes plugin surface for gh-kanban-sync.

The plugin is one CLI command: ``hermes gh-sync <args>``. There are no model
tools, hooks, middleware or slash commands — the runtime path is a webhook
route script or a cron job, never an agent turn.

Importing this module (and calling :func:`register`) must stay dependency-free
and side-effect-free: the loader imports the package at gateway startup and the
admission probe imports it in a bare subprocess. Only the standard library is
imported here; ``cli`` (and through it PyYAML) is imported lazily inside the
handler.
"""

from __future__ import annotations

import argparse
import sys

COMMAND_NAME = "gh-sync"

HELP = "sync GitHub issues and pull requests into Hermes Kanban boards"

DESCRIPTION = "GitHub -> Hermes Kanban sync engine (thin CLI adapter)."

USAGE = """\
usage: hermes gh-sync <command> [options]

commands:
  status           show config + state status
  handle           handle one webhook event
  reconcile        run the catch-up reconciliation pass
  dry-run-summary  summarise would-be actions in dry-run.jsonl
  events           list registered event handlers
  label            apply allowed type:/area:/priority: labels to an issue
  post-review      post a review to a pull request
  approve-board    create a board for a repo and map it in config

Run `hermes gh-sync help` for the full option list and `hermes gh-sync version`
for the plugin version (the top-level `hermes` parser consumes a bare
`--help`/`--version` before it can reach the plugin).
"""


def setup_fn(subparser) -> None:
    """Collect every argument after ``gh-sync`` and hand it to the CLI."""
    subparser.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        metavar="ARGS",
        help="arguments passed through to gh-sync (run `hermes gh-sync help`)",
    )


def handler_fn(args) -> int:
    """Run ``gh_kanban_sync.cli.main`` with the collected argv."""
    argv = list(getattr(args, "args", None) or [])
    if not argv:
        sys.stderr.write(USAGE)
        return 2

    # `hermes`' own argparse eats `--version`/`--help` before they reach the
    # pass-through REMAINDER, so expose the same two answers as plain words.
    if argv in (["version"], ["-V"], ["--version"]):
        from . import __version__

        sys.stdout.write("%s\n" % (__version__,))
        return 0
    if argv in (["help"], ["-h"], ["--help"]):
        argv = ["--help"]

    try:
        from .cli import main as cli_main

        return cli_main(argv)
    except SystemExit as exc:  # argparse --help/--version
        code = exc.code
        if isinstance(code, int):
            return code
        return 0 if code is None else 2
    except Exception as exc:  # never raise out of a Hermes handler
        sys.stderr.write("gh-sync: %s: %s\n" % (type(exc).__name__, exc))
        return 2


def register(ctx) -> None:
    """Register the single ``gh-sync`` CLI command with Hermes."""
    ctx.register_cli_command(
        name=COMMAND_NAME,
        help=HELP,
        setup_fn=setup_fn,
        handler_fn=handler_fn,
        description=DESCRIPTION,
    )
