"""Hermes webhook route script for gh-kanban-sync.

INSTALLED CONTRACT — H1 (activatable).

Hermes runs a webhook route script as ``python <script>`` with the payload JSON
on stdin, cwd set to the script's directory, and these variables exported:

  * ``HERMES_WEBHOOK_EVENT_TYPE`` — the authenticated GitHub event name
  * ``HERMES_WEBHOOK_DELIVERY_ID`` — the literal delivery identity
  * ``HERMES_WEBHOOK_DELIVERY_ID_SOURCE`` — ``header`` or ``generated``

Hermes verifies ``X-Hub-Signature-256`` before invoking the script, so the env
metadata is authenticated transport metadata. A route script's stdout is its
payload channel: empty stdout (or ``[SILENT]``) is a deliberate veto, a JSON
object replaces the payload, and a non-zero exit on a strict route answers HTTP
500 and releases the delivery for retry. This script therefore stays silent on
the success path and exits 2 on the fail-closed path.

This module requires an event and a delivery id. Precedence is: explicit
``--event``/``--delivery`` arguments (the manual path), then the two Hermes env
vars, then a preview-only derived event / synthetic id. The delivery id is used
*literally* for dedupe — never hashed, truncated or prefixed. When the route is
invoked without the Hermes env vars (an older Hermes build), detection fails
closed: :func:`main` returns 2, applies nothing and prints nothing to stdout,
which is the pre-existing body-only refusal.

Manual/staged-adapter path: ``--event`` and ``--delivery`` are required and
``--secret``/``--signature`` must be supplied together and verify. An explicitly
supplied signature is always verified, even when the env metadata is present.

A JSON object on stdout is only emitted with ``--json`` (manual/debug).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

EVENT_NAMES = (
    "issues",
    "pull_request",
    "issue_comment",
    "repository",
    "installation_repositories",
)

_SIGNATURE_PREFIX = "sha256="
_SYNTHETIC_PREFIX = "syn:"


class MissingMetadata(ValueError):
    """Authoritative event/delivery/signature metadata was not supplied.

    ``reason`` distinguishes the transport-metadata failure (the only one that
    warrants a one-time "no webhook env" operator note) from a bad signature or
    bad manual arguments.
    """

    def __init__(self, message, *, reason: str = "arguments") -> None:
        super().__init__(message)
        self.reason = reason


def derive_event(payload: dict) -> str:
    """Derive the GitHub event name from the payload shape.

    This is a convenience for previews only.  It is not authoritative enough to
    dispatch a live delivery, because GitHub events do not carry a trustworthy
    event name in the body.
    """
    if not isinstance(payload, dict):
        return "unknown"
    # An issue_comment payload also carries "issue", so it must be recognised
    # before the issues branch; otherwise a preview mislabels the comment.
    if "comment" in payload and "issue" in payload:
        return "issue_comment"
    if "issue" in payload:
        return "issues"
    if "pull_request" in payload:
        return "pull_request"
    if "repositories_added" in payload or "repositories_removed" in payload:
        return "installation_repositories"
    if isinstance(payload.get("repository"), dict):
        return "repository"
    return "unknown"


def verify_signature(secret: str, raw_body: bytes, header: Optional[str]) -> bool:
    """Return True only for a valid ``sha256=<hex>`` HMAC header.

    Fails closed and never raises: a missing/blank secret, a missing or
    malformed header, a wrong prefix, or non-hex content all return False.
    """
    try:
        if not isinstance(secret, str) or not secret.strip():
            return False
        if not isinstance(header, str) or not header:
            return False
        if not header.startswith(_SIGNATURE_PREFIX):
            return False
        provided = header[len(_SIGNATURE_PREFIX):].strip()
        if not provided:
            return False
        int(provided, 16)
        expected = hmac.new(
            secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, provided.lower())
    except Exception:
        return False


@dataclass
class Envelope:
    event: str
    delivery_id: str
    payload: dict
    raw_body: bytes
    signature_verified: bool
    source: str
    authoritative: bool = False


def _synthetic_delivery_id(event: str, payload: dict) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(
        (event + "|" + canonical).encode("utf-8")
    ).hexdigest()
    return _SYNTHETIC_PREFIX + digest[:16]


def _missing_metadata(event_given: bool, delivery_given: bool) -> list:
    missing = []
    if not event_given:
        missing.append("event (HERMES_WEBHOOK_EVENT_TYPE)")
    if not delivery_given:
        missing.append("delivery id (HERMES_WEBHOOK_DELIVERY_ID)")
    return missing


def _env_nonblank(env, name):
    value = (env or {}).get(name)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def envelope_from_stdin(
    raw: str,
    *,
    env=os.environ,
    secret: Optional[str] = None,
    delivery_id: Optional[str] = None,
    event: Optional[str] = None,
    signature: Optional[str] = None,
    require_authoritative: bool = False,
) -> Envelope:
    """Parse the script's stdin into an :class:`Envelope`.

    Raises ``ValueError`` for malformed JSON or a non-object payload, and
    :class:`MissingMetadata` when ``require_authoritative`` is set and the
    event, delivery id or verified signature is missing.  Supplying only one of
    ``secret``/``signature`` is always rejected; an invalid signature is always
    rejected.
    """
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("payload is not valid JSON: %s" % exc)
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    explicit_event = event is not None and str(event).strip() != ""
    hermes_event = _env_nonblank(env, "HERMES_WEBHOOK_EVENT_TYPE")
    event_given = bool(explicit_event or hermes_event)
    if explicit_event:
        chosen_event = str(event)
    elif hermes_event:
        chosen_event = hermes_event
    else:
        chosen_event = derive_event(payload)

    explicit_delivery = delivery_id is not None and str(delivery_id).strip() != ""
    hermes_delivery = _env_nonblank(env, "HERMES_WEBHOOK_DELIVERY_ID")
    legacy_delivery = (
        _env_nonblank(env, "GH_DELIVERY_ID")
        or _env_nonblank(env, "X_GITHUB_DELIVERY")
    )
    delivery_given = bool(explicit_delivery or hermes_delivery or legacy_delivery)
    if explicit_delivery:
        chosen_id = str(delivery_id)
    elif hermes_delivery:
        chosen_id = hermes_delivery
    elif legacy_delivery:
        chosen_id = legacy_delivery
    else:
        chosen_id = _synthetic_delivery_id(chosen_event, payload)

    raw_body = raw.encode("utf-8")
    verified = False
    if secret is not None or signature is not None:
        if secret is None or signature is None:
            raise MissingMetadata(
                "authoritative metadata requires --secret and --signature together",
                reason="signature",
            )
        if not verify_signature(secret, raw_body, signature):
            raise MissingMetadata(
                "HMAC signature verification failed", reason="signature"
            )
        verified = True

    if verified:
        source = "hmac"
    elif hermes_event and hermes_delivery:
        source = "hermes-env"
    else:
        source = "hermes-route"

    # H1: authenticated event + delivery metadata is authoritative. Hermes
    # verified the HMAC before running the route, so a signature is not needed
    # when the metadata came from the Hermes env. A signature supplied by the
    # caller was still verified above and is never skipped.
    authoritative = bool(event_given and delivery_given)
    if require_authoritative and not authoritative:
        missing = _missing_metadata(event_given, delivery_given)
        # Only a route-shaped invocation (no manual --event/--delivery) with an
        # absent or incomplete Hermes env is "no webhook env". Incomplete manual
        # arguments are the caller's mistake, not a missing primitive.
        reason = (
            "arguments"
            if (explicit_event or explicit_delivery)
            else "transport-metadata"
        )
        raise MissingMetadata(
            "no authenticated transport metadata "
            "(HERMES_WEBHOOK_EVENT_TYPE / HERMES_WEBHOOK_DELIVERY_ID); "
            "missing %s. Hermes must export both before running this route; "
            "an older Hermes build is detected and refused." % ", ".join(missing),
            reason=reason,
        )

    return Envelope(
        event=chosen_event,
        delivery_id=chosen_id,
        payload=payload,
        raw_body=raw_body,
        signature_verified=verified,
        source=source,
        authoritative=authoritative,
    )


def run_envelope(envelope: Envelope, config=None) -> dict:
    """Dispatch one authoritative envelope through the registered handlers."""
    if not getattr(envelope, "authoritative", False):
        raise MissingMetadata(
            "refusing to dispatch a non-authoritative envelope: an authenticated "
            "event and delivery id (Hermes env or explicit args) are required"
        )

    from .config import load_config
    from .context import build_context, force_direct_notify
    from . import plugins, router

    if config is None:
        config = load_config()
    ctx = build_context(config)
    # stdout is the route's payload channel: never let the cron
    # `[#dev] ...` print path touch it.
    force_direct_notify(ctx)
    try:
        plugins.load_all(ctx.logger)
        outcome = router.handle_event(
            ctx, envelope.event, envelope.payload, envelope.delivery_id
        )
    finally:
        ctx.close()

    return {
        "status": outcome.status,
        "handlers_run": outcome.handlers_run,
        "errors": outcome.errors,
        "event": envelope.event,
        "delivery_id": envelope.delivery_id,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gh_kanban_sync_webhook",
        description=(
            "Handle one GitHub webhook delivery through gh-kanban-sync. "
            "Requires authenticated transport metadata: HERMES_WEBHOOK_EVENT_TYPE "
            "and HERMES_WEBHOOK_DELIVERY_ID (or explicit --event/--delivery). "
            "Fails closed when neither is present."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the result JSON object instead of staying quiet (manual/debug only)",
    )
    parser.add_argument("--event", default=None, help="authoritative event name")
    parser.add_argument("--delivery", default=None, help="authoritative delivery id")
    parser.add_argument("--signature", default=None, help="X-Hub-Signature-256 value")
    parser.add_argument("--secret", default=None, help="HMAC secret for verification")
    parser.add_argument(
        "--secret-file", default=None, help="read the HMAC secret from a file"
    )
    parser.add_argument(
        "--raw-file", default=None, help="read the payload from a file instead of stdin"
    )
    return parser


def _read_raw(args, stdin) -> tuple[Optional[str], Optional[str]]:
    if args.raw_file:
        try:
            return Path(args.raw_file).read_text(encoding="utf-8"), None
        except OSError as exc:
            return None, "cannot read payload file %s: %s" % (args.raw_file, exc)
    stream = stdin if stdin is not None else sys.stdin
    if isinstance(stream, str):
        return stream, None
    try:
        return stream.read(), None
    except Exception as exc:
        return None, "cannot read payload from stdin: %s" % exc


def _null_runner(argv, env, timeout=None):
    """A runner that never executes anything (the fail-closed note path)."""
    import subprocess

    return subprocess.CompletedProcess(argv, 1, "", "")


def _note_missing_transport() -> None:
    """Best-effort one-time note; must never affect rc or stdout."""
    try:
        from . import capabilities

        if all(capabilities.router_env()):
            return
        from .config import load_config
        from .context import build_context, force_direct_notify

        ctx = build_context(load_config(), runner=_null_runner)
        try:
            force_direct_notify(ctx)
            capabilities.note_missing(
                ctx,
                "webhook-env",
                "the route refuses the delivery (rc 2, delivery released for "
                "retry)",
            )
        finally:
            ctx.close()
    except Exception:
        pass


def _read_secret(args) -> tuple[Optional[str], Optional[str]]:
    if args.secret_file:
        try:
            return (
                Path(args.secret_file).read_text(encoding="utf-8").strip(),
                None,
            )
        except OSError as exc:
            return None, "cannot read secret file %s: %s" % (args.secret_file, exc)
    return args.secret, None


def main(argv=None, *, stdin=None) -> int:
    """Script entrypoint. Never raises and never prints a secret."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    raw, error = _read_raw(args, stdin)
    if error:
        print("gh_kanban_sync_webhook: %s" % error, file=sys.stderr)
        return 2

    secret, error = _read_secret(args)
    if error:
        print("gh_kanban_sync_webhook: %s" % error, file=sys.stderr)
        return 2

    if (secret is None) != (args.signature is None):
        print(
            "gh_kanban_sync_webhook: --secret and --signature must be supplied "
            "together",
            file=sys.stderr,
        )
        return 2

    try:
        envelope = envelope_from_stdin(
            raw or "",
            env=os.environ,
            secret=secret,
            delivery_id=args.delivery,
            event=args.event,
            signature=args.signature,
            require_authoritative=True,
        )
    except MissingMetadata as exc:
        # One-time #dev note only for a genuinely absent/incomplete transport
        # env. A failed HMAC or missing manual argument is not a "no webhook
        # env" condition and must not post a misleading note.
        if getattr(exc, "reason", None) == "transport-metadata":
            _note_missing_transport()
        print("gh_kanban_sync_webhook: %s" % exc, file=sys.stderr)
        return 2
    except ValueError as exc:
        print("gh_kanban_sync_webhook: %s" % exc, file=sys.stderr)
        return 2

    try:
        result = run_envelope(envelope)
    except Exception as exc:
        print(
            "gh_kanban_sync_webhook: event handling failed: %s: %s"
            % (type(exc).__name__, exc),
            file=sys.stderr,
        )
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))

    status = result.get("status")
    if status not in ("handled", "ignored", "duplicate"):
        if not args.json:
            detail = "; ".join(str(item) for item in result.get("errors") or [])
            print(
                "gh_kanban_sync_webhook: %s: %s"
                % (status or "error", detail or "no details"),
                file=sys.stderr,
            )
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - manual invocation
    sys.exit(main())
