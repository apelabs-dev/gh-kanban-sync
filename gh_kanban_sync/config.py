"""Configuration loading and validation for gh-kanban-sync."""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

import yaml


class ConfigError(Exception):
    """Raised when config.yaml is missing, malformed, or invalid."""


_TOP_LEVEL_KEYS = {
    "org",
    "dry_run",
    "github",
    "repos",
    "unmapped_repo",
    "bots",
    "timing",
    "reviews",
    "discord",
    "state",
    "prwatch",
    "prs",
    "kanban",
    "label_helper_python",
}

_FALSE_VALUES = {"0", "false", "no", "off"}

_VERSION_RELEASE_RE = re.compile(r"^v?\d+(?:\.\d+)*(?![\w])")


def _title_is_version_release(rest: str) -> bool:
    """True when *rest* starts with a version number (``1.2.3``, ``v1.2.3-rc.1``)."""
    return _VERSION_RELEASE_RE.match(rest) is not None


@dataclass(frozen=True)
class GitHubConfig:
    app_id: Optional[int] = None
    private_key_path: str = "~/.hermes/secrets/github-app.pem"
    api_url: str = "https://api.github.com"
    bot_login: str = ""
    timeout_seconds: int = 20


@dataclass(frozen=True)
class RepoConfig:
    board: str
    checkout: Optional[str] = None
    areas: tuple[str, ...] = ()
    # Extra release-PR files for this repo only, added to prs.release_files.
    release_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnmappedRepoConfig:
    board: str = "default"
    approval: bool = True


@dataclass(frozen=True)
class BotsConfig:
    authors: tuple[str, ...] = ()
    suffix_pattern: str = "*[bot]"


@dataclass(frozen=True)
class TimingConfig:
    debounce_seconds: int = 600
    reconcile_interval_seconds: int = 900
    review_debounce_seconds: int = 600


REVIEW_CONCLUSIONS = ("success", "neutral", "failure", "cancelled")
# Documented default; keep in lock-step with checkruns._VERDICTS (tested).
DEFAULT_VERDICT_MAP = (
    ("ship", "success"),
    ("ship with nits", "success"),
    ("changes requested", "neutral"),
    ("changes needed", "neutral"),
    ("blocked", "neutral"),
)

_REVIEW_KEYS = {
    "check_run",
    "coalesce_seconds",
    "commands",
    "commands_mentions",
    "skip",
    "standby_comment",
    "verdict_map",
}

_SKIP_KEYS = {"enabled", "marker", "max_changed_files", "max_changed_lines"}

DEFAULT_SKIP_MARKER = "[skip hermes-review]"


@dataclass(frozen=True)
class SkipReviewConfig:
    """The author opt-out for small PRs (``reviews.skip``).

    A PR whose body carries ``marker`` gets no review round for that head when
    its author is a trusted member and the diff stays within both caps; the
    ``Hermes review`` check is published completed/neutral instead. A PR over
    either cap, or from an untrusted author, is reviewed as usual.
    """

    enabled: bool = True
    marker: str = DEFAULT_SKIP_MARKER
    max_changed_lines: int = 100
    max_changed_files: int = 10


@dataclass(frozen=True)
class ReviewsConfig:
    coalesce_seconds: int = 60
    standby_comment: bool = True
    # Operator commands in PR comments (A5). ``commands_mentions`` is the
    # install's own bot handle; the generic default lives in commands.MENTIONS.
    commands: bool = True
    commands_mentions: tuple = ()
    check_run: bool = True
    verdict_map: tuple[tuple[str, str], ...] = DEFAULT_VERDICT_MAP
    skip: SkipReviewConfig = field(default_factory=SkipReviewConfig)

    def status_line(self) -> str:
        def _on_off(value) -> str:
            return "on" if value else "off"

        return "reviews: check_run=%s standby=%s coalesce=%ss commands=%s" % (
            _on_off(self.check_run),
            _on_off(self.standby_comment),
            self.coalesce_seconds,
            _on_off(self.commands),
        )


@dataclass(frozen=True)
class DiscordConfig:
    targets: dict = field(default_factory=dict)


@dataclass(frozen=True)
class StateConfig:
    # Empty means "resolve like default_state_dir()": the root companion of a
    # profile home that has no config of its own, else
    # $HERMES_HOME/gh-kanban-sync (see Config.state_dir).
    dir: str = ""


@dataclass(frozen=True)
class PrwatchConfig:
    # None = "outside-repo PR watch disabled" (no built-in default login).
    author: Optional[str] = None


_CI_HOLD_KEYS = {"enabled", "ping", "recheck_seconds"}


@dataclass(frozen=True)
class CiHoldConfig:
    """``prs.ci_hold``: no review while a fork head's CI awaits approval."""

    enabled: bool = False
    ping: bool = True
    recheck_seconds: int = 60


@dataclass(frozen=True)
class PrsConfig:
    skip_head_prefixes: tuple[str, ...] = ("release-please--",)
    skip_title_prefixes: tuple[str, ...] = (
        "chore(main): release",
        "chore: release",
    )
    # Logins allowed to open a release PR that gets the automatic neutral
    # ``Review not run — release PR`` check (the GitHub Actions bot, under both
    # of its spellings). Any other author gets no automatic check.
    release_logins: tuple[str, ...] = (
        "github-actions[bot]",
        "app/github-actions",
    )
    # Logins allowed as the committer of every commit on a release PR. GitHub
    # records web-flow as the committer of the release commits it signs.
    release_committers: tuple[str, ...] = ("web-flow",)
    # Every file a release PR may touch for the automatic check: exact paths.
    # A file outside this list (plus repos.<name>.release_files), or a file
    # list that cannot be read, means no automatic check. Empty = never.
    release_files: tuple[str, ...] = (
        "CHANGELOG.md",
        ".release-please-manifest.json",
        "plugin.yaml",
        "pyproject.toml",
        "package.json",
        "package-lock.json",
    )
    ci_hold: CiHoldConfig = field(default_factory=CiHoldConfig)


_KANBAN_KEYS = {"shared_home"}


@dataclass(frozen=True)
class KanbanConfig:
    # Empty means "pin the Kanban subprocess to $HERMES_HOME" (profile
    # isolation). See Config.shared_kanban_home / Config.kanban_home.
    shared_home: str = ""


@dataclass(frozen=True)
class Config:
    org: str
    dry_run: bool = True
    github: GitHubConfig = field(default_factory=GitHubConfig)
    repos: dict = field(default_factory=dict)
    unmapped_repo: UnmappedRepoConfig = field(default_factory=UnmappedRepoConfig)
    bots: BotsConfig = field(default_factory=BotsConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    reviews: ReviewsConfig = field(default_factory=ReviewsConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    state: StateConfig = field(default_factory=StateConfig)
    prwatch: PrwatchConfig = field(default_factory=PrwatchConfig)
    prs: PrsConfig = field(default_factory=PrsConfig)
    kanban: KanbanConfig = field(default_factory=KanbanConfig)
    label_helper_python: str = ""
    source_path: Optional[Path] = field(default=None, compare=False)
    state_dir_override: Optional[str] = field(default=None, compare=False)

    # -- repo mapping -------------------------------------------------
    def board_for(self, repo: str) -> Optional[str]:
        entry = self.repos.get(repo)
        return entry.board if entry else None

    def checkout_for(self, repo: str) -> Optional[Path]:
        entry = self.repos.get(repo)
        if entry is None or not entry.checkout:
            return None
        return Path(entry.checkout).expanduser()

    def areas_for(self, repo: str) -> tuple[str, ...]:
        entry = self.repos.get(repo)
        return entry.areas if entry else ()

    def release_files_for(self, repo: str) -> tuple[str, ...]:
        # The default release allowlist plus this repo's extras, in order, no repeats.
        entry = self.repos.get(repo)
        extra = entry.release_files if entry else ()
        merged: list[str] = []
        for pattern in (*self.prs.release_files, *extra):
            if pattern not in merged:
                merged.append(pattern)
        return tuple(merged)

    # -- bots ---------------------------------------------------------
    def is_bot(self, author: str) -> bool:
        if not author:
            return False
        author = author.strip()
        lowered = author.lower()
        for known in self.bots.authors:
            if lowered == known.lower():
                return True
        pattern = (self.bots.suffix_pattern or "").strip().lower()
        if not pattern:
            return False
        # A leading "*" means "literal suffix". Handle it explicitly, because
        # fnmatch would read the "[" in "*[bot]" as a character class and
        # wrongly match names ending in b/o/t.
        if pattern.startswith("*"):
            suffix = pattern[1:]
            if suffix and lowered.endswith(suffix):
                return True
        if "[" in pattern or "]" in pattern:
            return False
        return fnmatch.fnmatchcase(lowered, pattern)

    # -- release PRs --------------------------------------------------
    def is_release_pr(self, pr) -> bool:
        """True when *pr* is a release PR that should get no review card.

        The head branch is the primary signal. Title prefixes are a fallback
        for release-please variants that use an ordinary branch name, so they
        only apply when the head branch did not match. A title prefix counts
        only when the text after it is a version-bearing release title (an
        optional ``v`` followed by a dotted version, e.g. ``0.5.1`` or
        ``v1.2.3-rc.1``); a title like ``chore: release notes typo`` therefore
        stays reviewable. Missing or malformed fields are tolerated and never
        raise.
        """
        if not isinstance(pr, dict):
            return False

        head = pr.get("head")
        ref = head.get("ref") if isinstance(head, dict) else None
        if isinstance(ref, str):
            for prefix in self.prs.skip_head_prefixes:
                if prefix and ref.startswith(prefix):
                    return True

        title = pr.get("title")
        if isinstance(title, str):
            for prefix in self.prs.skip_title_prefixes:
                if not prefix or not title.startswith(prefix):
                    continue
                rest = title[len(prefix):].strip()
                if _title_is_version_release(rest):
                    return True
        return False

    # -- paths --------------------------------------------------------
    @property
    def hermes_home(self) -> Path:
        return hermes_home()

    @property
    def effective_home(self) -> Path:
        """Alias kept for the config API described in the brief."""
        return self.hermes_home

    @property
    def shared_kanban_home(self) -> Optional[Path]:
        """The explicit shared Kanban root, or ``None`` when unset."""
        raw = (self.kanban.shared_home or "").strip()
        return Path(raw).expanduser() if raw else None

    @property
    def kanban_home(self) -> Path:
        """The root a Kanban subprocess must see.

        ``kanban.shared_home`` wins when set; otherwise the invoking
        ``$HERMES_HOME`` (profile isolation) is pinned.
        """
        shared = self.shared_kanban_home
        return shared if shared is not None else self.hermes_home

    def kanban_status(self) -> str:
        shared = self.shared_kanban_home
        if shared is not None:
            return "kanban: shared=%s" % shared
        return "kanban: profile=%s" % self.hermes_home

    @property
    def state_dir(self) -> Path:
        if self.state_dir_override:
            return Path(self.state_dir_override).expanduser()
        raw = os.environ.get("GH_SYNC_STATE_DIR")
        if raw:
            return Path(raw).expanduser()
        if self.state.dir:
            return Path(self.state.dir).expanduser()
        shared = self.shared_kanban_home
        if shared is not None:
            return shared / "gh-kanban-sync"
        return default_state_dir()

    @property
    def installation_id(self) -> Optional[int]:
        raw = os.environ.get("GH_SYNC_INSTALLATION_ID")
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            raise ConfigError(
                "GH_SYNC_INSTALLATION_ID must be an integer, got %r" % (raw,)
            )


def hermes_home() -> Path:
    """The Hermes root: ``$HERMES_HOME`` or ``~/.hermes``."""
    raw = os.environ.get("HERMES_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".hermes"


def default_config_path() -> Path:
    """Where an installed plugin keeps its config.

    The repo root is the plugin directory, so a config file beside it would be
    shipped to every install. Runtime config lives in the user's Hermes home:
    ``$HERMES_HOME/gh-kanban-sync/config.yaml``.

    A worker runs with ``$HERMES_HOME`` pointing at its profile directory
    (``~/.hermes/profiles/<name>``). When that profile has no config of its
    own, fall back to the root home's config instead of failing with
    "config file not found".
    """
    home = hermes_home()
    candidate = home / "gh-kanban-sync" / "config.yaml"
    if (
        home.parent.name == "profiles"
        and home.name
        and not candidate.exists()
    ):
        return home.parent.parent / "gh-kanban-sync" / "config.yaml"
    return candidate


def default_state_dir() -> Path:
    """Where state lives for the invoking home, following the config fallback.

    A worker runs with ``$HERMES_HOME`` pointing at its profile directory
    (``~/.hermes/profiles/<name>``). :func:`default_config_path` falls back to
    the root home's config when that profile has no config of its own; state
    follows the *same* decision, keyed on the config's existence (not on a
    leftover ``state.db``) so one invocation can never load the root config and
    then read a different state database. A profile with its own config keeps
    its state inside the profile.
    """
    home = hermes_home()
    candidate = home / "gh-kanban-sync" / "config.yaml"
    if (
        home.parent.name == "profiles"
        and home.name
        and not candidate.exists()
    ):
        return home.parent.parent / "gh-kanban-sync"
    return home / "gh-kanban-sync"


def _as_int(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer, got %r" % (label, value))
    if value <= minimum:
        raise ConfigError("%s must be > %d, got %d" % (label, minimum, value))
    return value


def _as_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError("%s must be a boolean, got %r" % (label, value))
    return value


def _parse_dry_run(raw: Any) -> bool:
    """Resolve DRY_RUN: env override > yaml > default True. Fail safe to True."""
    env = os.environ.get("GH_SYNC_DRY_RUN")
    if env is not None:
        return env.strip().lower() not in _FALSE_VALUES
    if isinstance(raw, bool):
        return raw
    return True


def _expect_mapping(value: Any, label: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError("%s must be a mapping, got %r" % (label, type(value).__name__))
    return value


def _build_areas(raw: Any, label: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "%s must be a list of strings, got %r" % (label, type(raw).__name__)
        )
    areas: list[str] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, str):
            raise ConfigError(
                "%s entries must be strings, got %r" % (label, value)
            )
        stripped = value.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        areas.append(stripped)
    return tuple(areas)


def _build_release_files(raw: Any, label: str) -> tuple[str, ...]:
    # Like _build_areas, but file paths are case-sensitive: de-duplicate exactly.
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(
            "%s must be a list of strings, got %r" % (label, type(raw).__name__)
        )
    files: list[str] = []
    for value in raw:
        if not isinstance(value, str):
            raise ConfigError(
                "%s entries must be strings, got %r" % (label, value)
            )
        stripped = value.strip()
        if stripped and stripped not in files:
            files.append(stripped)
    return tuple(files)


def _build_repos(raw: Any) -> dict[str, RepoConfig]:
    mapping = _expect_mapping(raw, "repos")
    repos: dict[str, RepoConfig] = {}
    for name, entry in mapping.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("repos keys must be non-empty repo names, got %r" % (name,))
        entry = _expect_mapping(entry, "repos.%s" % name)
        board = entry.get("board")
        if not isinstance(board, str) or not board.strip():
            raise ConfigError("repos.%s.board must be a non-empty string" % name)
        checkout = entry.get("checkout")
        if checkout is not None and not isinstance(checkout, str):
            raise ConfigError("repos.%s.checkout must be a string or null" % name)
        areas = _build_areas(entry.get("areas"), "repos.%s.areas" % name)
        release_files = _build_release_files(
            entry.get("release_files"), "repos.%s.release_files" % name
        )
        repos[name] = RepoConfig(
            board=board.strip(),
            checkout=checkout,
            areas=areas,
            release_files=release_files,
        )
    return repos


def _build_timing(raw: Any) -> TimingConfig:
    mapping = _expect_mapping(raw, "timing")
    defaults = TimingConfig()
    debounce = _as_int(
        mapping.get("debounce_seconds", defaults.debounce_seconds),
        "timing.debounce_seconds",
    )
    reconcile = _as_int(
        mapping.get(
            "reconcile_interval_seconds", defaults.reconcile_interval_seconds
        ),
        "timing.reconcile_interval_seconds",
    )
    review = _as_int(
        mapping.get("review_debounce_seconds", defaults.review_debounce_seconds),
        "timing.review_debounce_seconds",
    )
    return TimingConfig(
        debounce_seconds=debounce,
        reconcile_interval_seconds=reconcile,
        review_debounce_seconds=review,
    )


def _build_verdict_map(raw: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict):
        raise ConfigError(
            "reviews.verdict_map must be a mapping of verdict -> conclusion, "
            "got %r" % (raw,)
        )
    if not raw:
        raise ConfigError(
            "reviews.verdict_map must not be empty; map at least one verdict "
            "to a conclusion"
        )
    pairs = []
    for verdict, conclusion in raw.items():
        if not isinstance(verdict, str) or not verdict.strip():
            raise ConfigError(
                "reviews.verdict_map keys must be non-empty strings, got %r"
                % (verdict,)
            )
        if not isinstance(conclusion, str) or conclusion not in REVIEW_CONCLUSIONS:
            raise ConfigError(
                "reviews.verdict_map[%r] must be one of %s, got %r"
                % (verdict, ", ".join(REVIEW_CONCLUSIONS), conclusion)
            )
        pairs.append((verdict, conclusion))
    return tuple(pairs)


def _build_reviews(
    raw: Any, legacy_value: Optional[int] = None
) -> ReviewsConfig:
    """Parse ``reviews:``.

    ``reviews.coalesce_seconds`` wins over the legacy
    ``timing.review_debounce_seconds`` (still parsed for old configs), which in
    turn wins over the built-in 60 s default.
    """
    mapping = _expect_mapping(raw, "reviews")
    unknown = sorted(set(mapping) - _REVIEW_KEYS)
    if unknown:
        raise ConfigError(
            "unknown reviews config key(s): %s (known: %s)"
            % (", ".join(unknown), ", ".join(sorted(_REVIEW_KEYS)))
        )
    fallback = (
        ReviewsConfig().coalesce_seconds
        if legacy_value is None
        else legacy_value
    )
    coalesce = _as_int(
        mapping.get("coalesce_seconds", fallback),
        "reviews.coalesce_seconds",
    )
    standby = _as_bool(
        mapping.get("standby_comment", ReviewsConfig().standby_comment),
        "reviews.standby_comment",
    )
    commands_enabled = _as_bool(
        mapping.get("commands", ReviewsConfig().commands),
        "reviews.commands",
    )
    raw_mentions = mapping.get(
        "commands_mentions", ReviewsConfig().commands_mentions
    )
    if isinstance(raw_mentions, str):
        raw_mentions = (raw_mentions,)
    if isinstance(raw_mentions, (list, tuple)):
        mentions = tuple(
            str(item).strip() for item in raw_mentions if str(item).strip()
        )
    else:
        raise ConfigError(
            "reviews.commands_mentions must be a list of @handles"
        )
    check_run = _as_bool(
        mapping.get("check_run", ReviewsConfig().check_run),
        "reviews.check_run",
    )
    if "verdict_map" in mapping:
        verdict_map = _build_verdict_map(mapping.get("verdict_map"))
    else:
        verdict_map = DEFAULT_VERDICT_MAP
    return ReviewsConfig(
        coalesce_seconds=coalesce,
        standby_comment=standby,
        commands=commands_enabled,
        commands_mentions=mentions,
        check_run=check_run,
        verdict_map=verdict_map,
        skip=_build_skip(mapping.get("skip")),
    )


def _build_skip(raw: Any) -> SkipReviewConfig:
    """Parse ``reviews.skip`` (the small-PR author opt-out)."""
    mapping = _expect_mapping(raw, "reviews.skip")
    unknown = sorted(set(mapping) - _SKIP_KEYS)
    if unknown:
        raise ConfigError(
            "unknown reviews.skip config key(s): %s (known: %s)"
            % (", ".join(unknown), ", ".join(sorted(_SKIP_KEYS)))
        )
    defaults = SkipReviewConfig()
    enabled = _as_bool(
        mapping.get("enabled", defaults.enabled), "reviews.skip.enabled"
    )
    marker = mapping.get("marker", defaults.marker)
    if not isinstance(marker, str) or not marker.strip():
        raise ConfigError(
            "reviews.skip.marker must be a non-empty string, got %r" % (marker,)
        )
    return SkipReviewConfig(
        enabled=enabled,
        marker=marker.strip(),
        max_changed_lines=_as_int(
            mapping.get("max_changed_lines", defaults.max_changed_lines),
            "reviews.skip.max_changed_lines",
        ),
        max_changed_files=_as_int(
            mapping.get("max_changed_files", defaults.max_changed_files),
            "reviews.skip.max_changed_files",
        ),
    )


def _build_discord(raw: Any) -> DiscordConfig:
    mapping = _expect_mapping(raw, "discord")
    targets = _expect_mapping(mapping.get("targets"), "discord.targets")
    clean: dict[str, str] = {}
    for key, value in targets.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ConfigError("discord.targets entries must be string: string")
        clean[key] = value
    return DiscordConfig(targets=clean)


def _build_bots(raw: Any) -> BotsConfig:
    mapping = _expect_mapping(raw, "bots")
    authors_raw = mapping.get("authors", [])
    if not isinstance(authors_raw, (list, tuple)):
        raise ConfigError("bots.authors must be a list of strings")
    authors = tuple(str(a) for a in authors_raw)
    suffix = mapping.get("suffix_pattern", "*[bot]")
    if not isinstance(suffix, str):
        raise ConfigError("bots.suffix_pattern must be a string")
    return BotsConfig(authors=authors, suffix_pattern=suffix)


def _build_prwatch(raw: Any) -> PrwatchConfig:
    mapping = _expect_mapping(raw, "prwatch")
    author = mapping.get("author")
    if author is not None:
        if not isinstance(author, str):
            raise ConfigError(
                "prwatch.author must be a string or null, got %r" % (author,)
            )
        author = author.strip() or None
    return PrwatchConfig(author=author)


def _build_kanban(raw: Any) -> KanbanConfig:
    mapping = _expect_mapping(raw, "kanban")
    unknown = sorted(set(mapping) - _KANBAN_KEYS)
    if unknown:
        raise ConfigError(
            "unknown kanban config key(s): %s (known: %s)"
            % (", ".join(unknown), ", ".join(sorted(_KANBAN_KEYS)))
        )
    shared = mapping.get("shared_home", "")
    if shared is None:
        shared = ""
    if not isinstance(shared, str):
        raise ConfigError(
            "kanban.shared_home must be a string or null, got %r" % (shared,)
        )
    return KanbanConfig(shared_home=shared)


def _build_prs(raw: Any) -> PrsConfig:
    mapping = _expect_mapping(raw, "prs")
    defaults = PrsConfig()

    def prefixes(key: str, fallback: tuple[str, ...]) -> tuple[str, ...]:
        value = mapping.get(key, list(fallback))
        if not isinstance(value, (list, tuple)):
            raise ConfigError("prs.%s must be a list of strings" % key)
        for entry in value:
            if not isinstance(entry, str):
                raise ConfigError(
                    "prs.%s entries must be strings, got %r" % (key, entry)
                )
        return tuple(value)

    return PrsConfig(
        skip_head_prefixes=prefixes(
            "skip_head_prefixes", defaults.skip_head_prefixes
        ),
        skip_title_prefixes=prefixes(
            "skip_title_prefixes", defaults.skip_title_prefixes
        ),
        release_logins=prefixes("release_logins", defaults.release_logins),
        release_committers=prefixes(
            "release_committers", defaults.release_committers
        ),
        release_files=prefixes("release_files", defaults.release_files),
        ci_hold=_build_ci_hold(mapping.get("ci_hold")),
    )


def _build_ci_hold(raw: Any) -> CiHoldConfig:
    mapping = _expect_mapping(raw, "prs.ci_hold")
    unknown = sorted(set(mapping) - _CI_HOLD_KEYS)
    if unknown:
        raise ConfigError("unknown prs.ci_hold config key(s): %s" % ", ".join(unknown))
    defaults = CiHoldConfig()
    return CiHoldConfig(
        enabled=_as_bool(mapping.get("enabled", defaults.enabled), "prs.ci_hold.enabled"),
        ping=_as_bool(mapping.get("ping", defaults.ping), "prs.ci_hold.ping"),
        recheck_seconds=_as_int(
            mapping.get("recheck_seconds", defaults.recheck_seconds),
            "prs.ci_hold.recheck_seconds",
        ),
    )


def _build_github(raw: Any) -> GitHubConfig:
    mapping = _expect_mapping(raw, "github")
    defaults = GitHubConfig()
    app_id = mapping.get("app_id", defaults.app_id)
    if app_id is not None and (isinstance(app_id, bool) or not isinstance(app_id, int)):
        raise ConfigError("github.app_id must be an integer or null, got %r" % (app_id,))
    key_path = mapping.get("private_key_path", defaults.private_key_path)
    if not isinstance(key_path, str) or not key_path:
        raise ConfigError("github.private_key_path must be a non-empty string")
    api_url = mapping.get("api_url", defaults.api_url)
    if not isinstance(api_url, str) or not api_url.startswith(("http://", "https://")):
        raise ConfigError("github.api_url must be an http(s) URL")
    bot_login = mapping.get("bot_login", defaults.bot_login)
    if bot_login is None:
        bot_login = ""
    elif not isinstance(bot_login, str):
        raise ConfigError(
            "github.bot_login must be a string or null, got %r" % (bot_login,)
        )
    bot_login = bot_login.strip()
    if bot_login.startswith("@"):
        bot_login = bot_login[1:].strip()
    if not bot_login:
        bot_login = ""
    timeout = _as_int(
        mapping.get("timeout_seconds", defaults.timeout_seconds),
        "github.timeout_seconds",
    )
    return GitHubConfig(
        app_id=app_id,
        private_key_path=key_path,
        api_url=api_url.rstrip("/"),
        bot_login=bot_login,
        timeout_seconds=timeout,
    )


def load_config(path: Optional[Any] = None) -> Config:
    """Load and validate the plugin config.

    Resolution order: explicit *path* > ``GH_SYNC_CONFIG`` env >
    ``$HERMES_HOME/gh-kanban-sync/config.yaml``. The repo ships only
    ``config.example.yaml``; an installed plugin reads the per-user copy.
    """
    if path is None:
        env_path = os.environ.get("GH_SYNC_CONFIG")
        path = Path(env_path).expanduser() if env_path else default_config_path()
    else:
        path = Path(path).expanduser()

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            "config file not found: %s\n"
            "copy config.example.yaml to %s (or pass --config PATH / set "
            "GH_SYNC_CONFIG)" % (path, default_config_path())
        )
    except OSError as exc:
        raise ConfigError("cannot read config file %s: %s" % (path, exc.strerror or exc))

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError("invalid YAML in %s: %s" % (path, exc))

    if raw is None:
        raise ConfigError("config file %s is empty" % path)
    if not isinstance(raw, dict):
        raise ConfigError("config file %s must contain a mapping" % path)

    unknown = sorted(set(raw) - _TOP_LEVEL_KEYS)
    if unknown:
        raise ConfigError(
            "unknown top-level config key(s): %s (known: %s)"
            % (", ".join(unknown), ", ".join(sorted(_TOP_LEVEL_KEYS)))
        )

    org = raw.get("org")
    if not isinstance(org, str) or not org.strip():
        raise ConfigError("org must be a non-empty string")

    unmapped_raw = _expect_mapping(raw.get("unmapped_repo"), "unmapped_repo")
    unmapped = UnmappedRepoConfig(
        board=str(unmapped_raw.get("board", "default")),
        approval=bool(unmapped_raw.get("approval", True)),
    )

    state_raw = _expect_mapping(raw.get("state"), "state")
    state_dir = state_raw.get("dir", "")
    if state_dir is None:
        state_dir = ""
    if not isinstance(state_dir, str):
        raise ConfigError("state.dir must be a string, got %r" % (state_dir,))

    timing_raw = _expect_mapping(raw.get("timing"), "timing")
    timing = _build_timing(raw.get("timing"))
    legacy_coalesce = (
        timing.review_debounce_seconds
        if "review_debounce_seconds" in timing_raw
        else None
    )

    label_helper_python = raw.get("label_helper_python", "")
    if label_helper_python is None:
        label_helper_python = ""
    if not isinstance(label_helper_python, str):
        raise ConfigError(
            "label_helper_python must be a string, got %r" % (label_helper_python,)
        )

    return Config(
        org=org.strip(),
        dry_run=_parse_dry_run(raw.get("dry_run")),
        github=_build_github(raw.get("github")),
        repos=_build_repos(raw.get("repos")),
        unmapped_repo=unmapped,
        bots=_build_bots(raw.get("bots")),
        timing=timing,
        reviews=_build_reviews(raw.get("reviews"), legacy_coalesce),
        discord=_build_discord(raw.get("discord")),
        state=StateConfig(dir=state_dir),
        prwatch=_build_prwatch(raw.get("prwatch")),
        prs=_build_prs(raw.get("prs")),
        kanban=_build_kanban(raw.get("kanban")),
        label_helper_python=label_helper_python,
        source_path=path,
    )


def with_overrides(
    config: Config,
    *,
    dry_run: Optional[bool] = None,
    state_dir: Optional[Any] = None,
) -> Config:
    """Return a copy with CLI overrides applied (used by cli.py)."""
    updates = {}
    if dry_run is not None:
        updates["dry_run"] = bool(dry_run)
    if state_dir is not None:
        updates["state_dir_override"] = str(Path(state_dir).expanduser())
    return replace(config, **updates) if updates else config
