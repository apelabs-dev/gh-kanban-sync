"""Pure renderers for every Discord notification line.

No I/O, no ``ctx``, and no imports from the sync modules: a call site passes
data only, so a worker can never hand-write a line that leaks a routing marker
or an unidentifiable ``#n``.
"""

from __future__ import annotations

import re

VERDICTS = ("Ship", "Ship with nits", "Changes needed", "Blocked")

LABELS = {
    "ship": ("✅", "Ship"),
    "ship with nits": ("🟡", "Ship with nits"),
    "changes needed": ("⚠️", "Changes needed"),
    "blocked": ("🚫", "Blocked / Triage blocked"),
    "started": ("👀", "Reopened, triage/review started"),
    "ci red": ("🔴", "CI red / run alert"),
    "new issue": ("🆕", "New issue"),
    "board ask": ("📋", "Board ask / Board created"),
    "comment": ("💬", "Comment"),
}

EVENT_STYLES = {
    "new": (LABELS["new issue"][0], "New issue"),
    "triage blocked": (LABELS["blocked"][0], "Triage blocked"),
    "triage archived": (LABELS["blocked"][0], "Triage archived"),
}

_ROUTING_MARKER_RE = re.compile(r"^\s*\[#\w+\]\s*")
_BULLET_RE = re.compile(r"^\s*[-•]\s+")
_MARKER_ANY_RE = re.compile(r"^\s*\[#\w+\]", re.M)
_HEADER_RE = re.compile(r"^#{1,6} ", re.M)
_TABLE_RE = re.compile(r"^\s*\|.*\|\s*$", re.M)


def normalize_verdict(raw) -> str:
    value = str(raw or "").strip()
    lowered = value.lower()
    for verdict in VERDICTS:
        if lowered == verdict.lower():
            return verdict
    raise ValueError(
        "invalid verdict %r; choose one of: %s"
        % (raw, ", ".join(VERDICTS))
    )


def strip_marker(text):
    if not isinstance(text, str) or not text:
        return text
    return _ROUTING_MARKER_RE.sub("", text, count=1)


def _collapse(text) -> str:
    value = " ".join(str(text or "").split())
    while value:
        stripped = strip_marker(value)
        stripped = _BULLET_RE.sub("", stripped, count=1).strip()
        if stripped == value:
            break
        value = stripped
    return value[:300].strip()


def one_line(text) -> str:
    return _collapse(text)


def _guard(text: str) -> str:
    for pattern in (_MARKER_ANY_RE, _HEADER_RE, _TABLE_RE):
        if pattern.search(text):
            raise ValueError(
                "notification text must not contain routing markers, "
                "markdown headers or pipe tables"
            )
    return text


def _identity(repo, number=None, title=None) -> str:
    label = "**%s" % repo
    if number is not None:
        label += "#%s" % number
    label += "**"
    clean_title = _collapse(title) if title else ""
    if clean_title:
        label += " · %s" % clean_title
    return label


def review_ping(
    repo, number, title, verdict, one_line, url=None, card_id=None
) -> str:
    canonical = normalize_verdict(verdict)
    emoji = LABELS[canonical.lower()][0]
    lines = [
        _identity(repo, number, title),
        "%s **%s** — %s" % (emoji, canonical, _collapse(one_line)),
    ]
    if url:
        lines.append("- review: <%s>" % url)
    if card_id:
        lines.append("- card: %s" % card_id)
    return _guard("\n".join(lines))


def issue_ping(
    repo, number, title, event, *, detail=None, url=None, card_id=None
) -> str:
    key = str(event or "").strip().lower()
    if key not in EVENT_STYLES:
        raise ValueError(
            "invalid issue event %r; choose one of: %s"
            % (event, ", ".join(sorted(EVENT_STYLES)))
        )
    emoji, label = EVENT_STYLES[key]
    lines = [_identity(repo, number, title), "%s **%s**" % (emoji, label)]
    if detail:
        lines[-1] += " — %s" % _collapse(detail)
    if card_id:
        lines.append("- card: %s" % card_id)
    if url:
        lines.append("<%s>" % url)
    return _guard("\n".join(lines))


def reopen_ping(repo, number, title, *, kind="issue", url=None, card_id=None):
    key = str(kind or "issue").strip().lower()
    if key not in ("issue", "pr"):
        raise ValueError("invalid reopen kind %r; choose issue or pr" % (kind,))
    line = "%s **Reopened**" % LABELS["started"][0]
    if key == "pr":
        line += " — review re-armed"
    lines = [_identity(repo, number, title), line]
    if card_id:
        lines.append("- card: %s" % card_id)
    if url:
        lines.append("<%s>" % url)
    return _guard("\n".join(lines))


def prwatch_block(repo, number, title, lines, url) -> str:
    block = [_identity(repo, number, title)]
    for line in lines or []:
        clean = _collapse(line)
        if clean:
            block.append("- %s" % clean)
    if url:
        block.append("<%s>" % url)
    return _guard("\n".join(block))


def prwatch_ping(lead_counts, blocks) -> str:
    parts = []
    for key, label in (
        ("merged", "merged"),
        ("closed", "closed"),
        ("reply", "new review/comment"),
        ("ci", "CI red"),
        ("conflict", "conflict"),
    ):
        if lead_counts.get(key):
            parts.append("%s %s" % (lead_counts[key], label))
    lead = "🔔 **PR watch** — " + (
        ", ".join(parts) if parts else "status change"
    )
    text = lead
    for block in blocks or []:
        text += "\n\n" + str(block)
    return _guard(text)


def board_ask(repo, *, url=None, board=None) -> str:
    lines = ["**%s**" % repo]
    if board:
        lines.append(
            "%s **Board created** — board `%s`"
            % (LABELS["board ask"][0], _collapse(board))
        )
    else:
        lines.append(
            "%s **Board ask** — new repo, no board yet"
            % (LABELS["board ask"][0],)
        )
    if url:
        lines.append("<%s>" % url)
    return _guard("\n".join(lines))


def alert(title, detail, *, channel="logs") -> str:
    lines = ["%s **%s**" % (LABELS["ci red"][0], _collapse(title))]
    if isinstance(detail, str):
        detail_lines = detail.splitlines()
    else:
        detail_lines = list(detail or [])
    for line in detail_lines:
        clean = _collapse(line)
        if clean:
            lines.append("- %s" % clean)
    return _guard("\n".join(lines))
