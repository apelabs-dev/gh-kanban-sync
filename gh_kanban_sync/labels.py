"""Allowlisted GitHub label application and fenced taxonomy creation.

Only labels with a ``type:``, ``area:`` or ``priority:`` prefix are ever
applied or created. An existing label with an allowed prefix always applies in
its repository spelling, including a differing case; only *creation* is fenced:
``type:`` and ``priority:`` to one fixed universal set for every repo, and
``area:`` to values a repo lists in its configured ``areas``. Nothing here edits
or deletes a label, and no ``status:`` or unprefixed label is ever created.

Every create and the label apply are separate ``github.write`` operations, so
the audit log (or the dry-run log) holds one record per mutation. In dry-run
the write gate is inert and the result reports the names that would be created.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .gh import GitHubError

ALLOWED_PREFIXES = ("type:", "area:", "priority:")
FORBIDDEN_PREFIXES = ("status:",)

AREA_COLOR = "2563eb"

UNIVERSAL_LABELS = {
    "type:bug": ("a855f7", "A reproducible defect."),
    "type:feature": (
        "a855f7",
        "A proposed user-facing capability or improvement.",
    ),
    "type:question": ("a855f7", "A request for help or clarification."),
    "type:task": ("a855f7", "A scoped maintenance or contributor task."),
    "priority:p0": (
        "dc2626",
        "Critical: data loss, security risk, or a broadly blocked core workflow.",
    ),
    "priority:p1": (
        "ea580c",
        "High: a major workflow is impaired without a reasonable workaround.",
    ),
    "priority:p2": (
        "ca8a04",
        "Normal: valuable work that can be planned in the usual cadence.",
    ),
    "priority:p3": (
        "16a34a",
        "Low: polish, niche improvement, or work deferred by higher priorities.",
    ),
}


class LabelError(Exception):
    """Bad request (unmapped repo/number) or missing GitHub client."""


@dataclass
class LabelDecision:
    accepted: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    note: str = ""
    to_create: list = field(default_factory=list)


def _canonical(requested: str, existing) -> str:
    lowered = requested.lower()
    for name in existing:
        if str(name).lower() == lowered:
            return str(name)
    return ""


def _normalise_areas(areas) -> list:
    normalised = []
    seen = set()
    for raw in areas or []:
        value = str(raw).strip()
        if not value:
            continue
        lowered = value.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        normalised.append(value)
    return normalised


def _universal_names(prefix: str) -> list:
    return [
        name for name in UNIVERSAL_LABELS if name.startswith(prefix)
    ]


def classify(requested, existing, *, areas=()) -> LabelDecision:
    existing = [str(name) for name in (existing or [])]
    configured_areas = _normalise_areas(areas)
    prefixes = [
        prefix
        for prefix in ALLOWED_PREFIXES
        if any(name.lower().startswith(prefix) for name in existing)
    ]

    decision = LabelDecision()
    created = {}

    for raw in requested or []:
        label = str(raw).strip()
        if not label:
            continue
        lowered = label.lower()

        if any(lowered.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            decision.refused.append(
                (label, "status: labels are never applied")
            )
            continue

        prefix = next(
            (p for p in ALLOWED_PREFIXES if lowered.startswith(p)), None
        )
        if prefix is None:
            decision.refused.append(
                (label, "only type:, area:, priority: labels are allowed")
            )
            continue

        canonical = _canonical(label, existing)

        if lowered in created:
            name = created[lowered]
            if name not in decision.accepted:
                decision.accepted.append(name)
            continue

        if prefix in ("type:", "priority:"):
            # An existing label always applies; only creation is fenced.
            if canonical:
                if canonical not in decision.accepted:
                    decision.accepted.append(canonical)
                continue
            if lowered not in UNIVERSAL_LABELS:
                allowed = ", ".join(_universal_names(prefix))
                decision.refused.append(
                    (
                        label,
                        "%s is not in the universal %s set (%s) and is not "
                        "present in the repo" % (label, prefix, allowed),
                    )
                )
                continue
            color, description = UNIVERSAL_LABELS[lowered]
            name = lowered
            decision.to_create.append(
                {
                    "name": name,
                    "color": color,
                    "description": description,
                }
            )
            created[lowered] = name
            if name not in decision.accepted:
                decision.accepted.append(name)
            continue

        # area: — an existing label always applies; a missing one must be
        # listed in this repo's configured areas.
        if canonical:
            if canonical not in decision.accepted:
                decision.accepted.append(canonical)
            continue
        value = label[len(prefix):].strip()
        if not configured_areas:
            decision.refused.append(
                (
                    label,
                    "no areas are configured for this repo; area: labels "
                    "are only applied when they already exist",
                )
            )
            continue
        match = next(
            (
                configured
                for configured in configured_areas
                if configured.lower() == value.lower()
            ),
            None,
        )
        if match is None:
            decision.refused.append(
                (
                    label,
                    "area:%s is not a configured area for this repo "
                    "(allowed: %s)" % (value, ", ".join(configured_areas)),
                )
            )
            continue
        name = "area:%s" % match
        decision.to_create.append(
            {
                "name": name,
                "color": AREA_COLOR,
                "description": "Work in the %s area." % match,
            }
        )
        created[name.lower()] = name
        if name not in decision.accepted:
            decision.accepted.append(name)

    if not decision.accepted and not decision.refused and not decision.to_create:
        if not prefixes:
            decision.note = (
                "repo has no label taxonomy (no type:/area:/priority: labels)"
            )

    return decision


def fetch_existing_labels(ctx, repo) -> list:
    if ctx.gh is None:
        raise LabelError("no GitHub client configured")
    items = ctx.gh.get_all(
        "/repos/%s/%s/labels" % (ctx.config.org, repo), {"per_page": 100}
    )
    return [
        item["name"]
        for item in items
        if isinstance(item, dict) and "name" in item
    ]


def _create_label(ctx, repo, label) -> None:
    try:
        ctx.gh.write(
            "POST",
            "/repos/%s/%s/labels" % (ctx.config.org, repo),
            {
                "name": label["name"],
                "color": label["color"],
                "description": label["description"],
            },
            operation="github.write",
            summary="create label %s on %s" % (label["name"], repo),
            meta={"repo": repo},
        )
    except GitHubError as exc:
        # We create a name we just observed as missing, so a 422 can be a race
        # with another run: re-read the repo's labels and carry on only when
        # the name is there now (case-insensitive). Any other 422 — a bad
        # colour, an over-long name or description — and every non-422 status
        # is a real failure and must propagate.
        if exc.status != 422:
            raise
        existing = fetch_existing_labels(ctx, repo)
        if _canonical(label["name"], existing):
            return
        raise


def apply_requested_labels(ctx, repo, number, requested) -> dict:
    if repo not in ctx.config.repos:
        raise LabelError("repo %r is not mapped in config.yaml" % (repo,))
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise LabelError(
            "issue number must be a positive integer, got %r" % (number,)
        )
    if number <= 0:
        raise LabelError(
            "issue number must be a positive integer, got %r" % (number,)
        )

    area_values = getattr(ctx.config.repos[repo], "areas", ())
    existing = fetch_existing_labels(ctx, repo)
    decision = classify(requested, existing, areas=area_values)

    for label in decision.to_create:
        _create_label(ctx, repo, label)

    if decision.accepted:
        ctx.gh.write(
            "POST",
            "/repos/%s/%s/issues/%s/labels"
            % (ctx.config.org, repo, number),
            {"labels": decision.accepted},
            operation="github.write",
            summary="apply labels %s to %s#%s"
            % (",".join(decision.accepted), repo, number),
            meta={"repo": repo},
        )

    return {
        "repo": repo,
        "number": number,
        "accepted": decision.accepted,
        "refused": decision.refused,
        "created": [label["name"] for label in decision.to_create],
        "note": decision.note,
        "applied": bool(decision.accepted),
        "dry_run": bool(getattr(ctx, "dry_run", False)),
    }


def run_cli(ctx, repo, number, requested, *, as_json: bool = True) -> int:
    result = apply_requested_labels(ctx, repo, number, requested)

    if as_json:
        payload = dict(result)
        payload["refused"] = [
            {"label": label, "reason": reason}
            for label, reason in result["refused"]
        ]
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        for name in result["created"]:
            if result["dry_run"]:
                print("would create %s (dry-run)" % name)
            else:
                print("created %s" % name)
        if result["accepted"]:
            joined = ", ".join(result["accepted"])
            if result["dry_run"]:
                print(
                    "%s#%s: would apply %s (dry-run)"
                    % (result["repo"], result["number"], joined)
                )
            else:
                print(
                    "%s#%s: applied %s"
                    % (result["repo"], result["number"], joined)
                )
        for label, reason in result["refused"]:
            print("refused %s — %s" % (label, reason))
        if result["note"]:
            print("note: %s" % result["note"])

    return 0 if result["accepted"] else 1
