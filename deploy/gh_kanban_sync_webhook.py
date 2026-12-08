#!/usr/bin/env python3
"""Hermes webhook route script for gh-kanban-sync.

Install path: ``~/.hermes/scripts/gh_kanban_sync_webhook.py`` (copied there by
``deploy/ACTIVATE.md`` step 3). The installed copy is invoked by Hermes with
the Hermes venv interpreter, once per delivery, with the parsed payload JSON on
stdin and the H1 transport metadata in the environment.

Installed Hermes contract (H1):
  - payload JSON on stdin, cwd = the script's directory
  - HERMES_WEBHOOK_EVENT_TYPE and HERMES_WEBHOOK_DELIVERY_ID exported; Hermes
    already verified X-Hub-Signature-256 before running the script
  - empty stdout / "[SILENT]" / non-zero exit  ->  webhook dropped (no agent turn)
  - JSON object on stdout REPLACES the payload
  - a strict route's non-zero exit answers HTTP 500 and releases the delivery
  - route key ``require_delivery_metadata: true`` demands both headers

The route is activatable with that contract. On a Hermes build without the
env vars, ``gh_kanban_sync.webhook.main`` detects the missing metadata and
fails closed (rc 2, empty stdout); that is the pre-existing body-only refusal.

This wrapper only resolves the ``gh_kanban_sync`` package and delegates to
``gh_kanban_sync.webhook.main``. It prints no extra output.

Package resolution order:
  1. ``$GH_SYNC_REPO``
  2. ``~/.hermes/plugins/gh-kanban-sync``
  3. ``~/projects/gh-kanban-sync``
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _candidates():
    env_root = os.environ.get("GH_SYNC_REPO")
    if env_root:
        yield Path(env_root).expanduser()
    yield Path.home() / ".hermes" / "plugins" / "gh-kanban-sync"
    yield Path.home() / "projects" / "gh-kanban-sync"


def _find_package_root():
    for base in _candidates():
        try:
            if (base / "gh_kanban_sync" / "webhook.py").is_file():
                return base
        except OSError:
            continue
    return None


def _ensure_runtime_deps():
    """Re-exec under the Hermes venv when this interpreter cannot import yaml.

    Hermes runs webhook scripts with its managed runtime python, which ships no
    third-party packages; the plugin's config loader needs PyYAML. A runtime
    generation rotation silently removes anything installed there, and every
    delivery then answers 500 (observed 2026-11-06: 24/25 org-hook deliveries).
    Re-execing into the venv is rotation-proof and costs one exec per delivery
    only in the broken case.
    """
    try:
        import yaml  # noqa: F401
        return
    except Exception:
        pass
    venv = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python"
    me = Path(__file__).resolve()
    if venv.is_file() and Path(sys.executable).resolve() != venv.resolve():
        os.execv(str(venv), [str(venv), str(me)] + sys.argv[1:])


def main() -> int:
    _ensure_runtime_deps()
    root = _find_package_root()
    if root is None:
        sys.stderr.write(
            "gh_kanban_sync_webhook: gh_kanban_sync package not found "
            "(set GH_SYNC_REPO)\n"
        )
        return 2
    root_text = str(root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    from gh_kanban_sync.webhook import main as webhook_main

    return webhook_main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
