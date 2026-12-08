from __future__ import annotations

from pathlib import Path

import pytest

from gh_kanban_sync import checkruns
from gh_kanban_sync.config import (
    DEFAULT_VERDICT_MAP,
    ConfigError,
    ReviewsConfig,
    default_config_path,
    load_config,
    with_overrides,
)


def test_loads_shipped_config(shipped_config):
    assert shipped_config.org == "example-org"
    assert shipped_config.github.app_id is None
    assert shipped_config.github.api_url == "https://api.github.com"
    assert shipped_config.unmapped_repo.board == "default"
    assert shipped_config.unmapped_repo.approval is True


def test_github_bot_login_is_normalised_and_defaults_empty(
    tmp_path, shipped_config
):
    path = tmp_path / "bot-login.yaml"
    path.write_text(
        "org: example-org\n"
        "github:\n"
        "  app_id: 1\n"
        '  bot_login: "@example-app[bot]"\n',
        encoding="utf-8",
    )

    assert load_config(path).github.bot_login == "example-app[bot]"
    assert shipped_config.github.bot_login == ""


def test_board_and_checkout_map(shipped_config):
    expected = {
        "sur9e": "sur9e",
        "sur9e-landing": "sur9e",
        "hermes-finance": "hermes-finance",
        "hermes-mock-review": "mock-review",
        "example-org": "example-org",
    }
    for repo, board in expected.items():
        assert shipped_config.board_for(repo) == board
    assert shipped_config.board_for("not-a-repo") is None
    assert shipped_config.checkout_for("sur9e-landing") is None
    assert str(shipped_config.checkout_for("sur9e")).endswith("projects/sur9e")


def test_is_bot(shipped_config):
    for author in (
        "dependabot[bot]",
        "release-please[bot]",
        "coderabbitai[bot]",
        "renovate[bot]",
        "Renovate[Bot]",
    ):
        assert shipped_config.is_bot(author) is True, author
    assert shipped_config.is_bot("octocat") is False
    assert shipped_config.is_bot("") is False


def test_dry_run_defaults_true(shipped_config):
    assert shipped_config.dry_run is True


@pytest.mark.parametrize("value", ["0", "false", "NO", "off", " Off "])
def test_dry_run_env_can_enable_live(config_path, monkeypatch, value):
    monkeypatch.setenv("GH_SYNC_DRY_RUN", value)
    assert load_config(config_path).dry_run is False


def test_dry_run_env_unknown_value_is_safe(config_path, monkeypatch):
    monkeypatch.setenv("GH_SYNC_DRY_RUN", "banana")
    assert load_config(config_path).dry_run is True


def test_unknown_top_level_key_is_an_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("org: example-org\nsurprise: true\n", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "surprise" in str(excinfo.value)


def test_bad_yaml_is_an_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("org: [unterminated\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_org_is_an_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("dry_run: true\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_invalid_debounce_is_an_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        "org: example-org\ntiming:\n  debounce_seconds: 0\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "debounce_seconds" in str(excinfo.value)


def test_state_dir_env_override(config_path, monkeypatch, tmp_path):
    target = tmp_path / "custom-state"
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(target))
    assert load_config(config_path).state_dir == target


def test_installation_id_env(config_path, monkeypatch):
    monkeypatch.setenv("GH_SYNC_INSTALLATION_ID", "99")
    assert load_config(config_path).installation_id == 99
    monkeypatch.setenv("GH_SYNC_INSTALLATION_ID", "nope")
    with pytest.raises(ConfigError):
        load_config(config_path).installation_id


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "does-not-exist.yaml")


def test_state_dir_defaults_to_hermes_home(tmp_path, monkeypatch, make_hermes_home):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = tmp_path / "cfg.yaml"
    path.write_text("org: example-org\n", encoding="utf-8")

    config = load_config(path)

    assert config.state.dir == ""
    assert config.state_dir == home / "gh-kanban-sync"


def test_state_dir_precedence(tmp_path, monkeypatch, make_hermes_home):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = tmp_path / "cfg.yaml"
    path.write_text(
        "org: example-org\nstate:\n  dir: %s\n" % (tmp_path / "explicit"),
        encoding="utf-8",
    )

    assert load_config(path).state_dir == tmp_path / "explicit"

    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "env-state"))
    config = load_config(path)
    assert config.state_dir == tmp_path / "env-state"

    overridden = with_overrides(config, state_dir=tmp_path / "cli-state")
    assert overridden.state_dir == tmp_path / "cli-state"


def test_default_path_is_hermes_home_plugin_dir(
    tmp_path, monkeypatch, make_hermes_home
):
    from gh_kanban_sync.config import default_config_path

    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))

    expected = home / "gh-kanban-sync" / "config.yaml"
    assert default_config_path() == expected

    expected.parent.mkdir(parents=True)
    expected.write_text("org: example-org\n", encoding="utf-8")
    assert load_config().org == "example-org"


def test_default_path_falls_back_from_profile_home(
    tmp_path, monkeypatch, make_hermes_home
):
    profile = make_hermes_home("profiles/triager")
    monkeypatch.setenv("HERMES_HOME", str(profile))

    assert default_config_path() == tmp_path / "gh-kanban-sync" / "config.yaml"

    own = profile / "gh-kanban-sync" / "config.yaml"
    own.parent.mkdir(parents=True)
    own.write_text("org: example-org\n", encoding="utf-8")
    assert default_config_path() == own

    plain = make_hermes_home("plain-home")
    monkeypatch.setenv("HERMES_HOME", str(plain))
    assert default_config_path() == plain / "gh-kanban-sync" / "config.yaml"


def test_gh_sync_config_env_beats_default(tmp_path, monkeypatch, make_hermes_home):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))
    default = home / "gh-kanban-sync" / "config.yaml"
    default.parent.mkdir(parents=True)
    default.write_text("org: default-org\n", encoding="utf-8")

    explicit = tmp_path / "env.yaml"
    explicit.write_text("org: env-org\n", encoding="utf-8")
    monkeypatch.setenv("GH_SYNC_CONFIG", str(explicit))

    assert load_config().org == "env-org"


def test_explicit_path_beats_env_and_default(
    tmp_path, monkeypatch, make_hermes_home
):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))
    default = home / "gh-kanban-sync" / "config.yaml"
    default.parent.mkdir(parents=True)
    default.write_text("org: default-org\n", encoding="utf-8")

    env_file = tmp_path / "env.yaml"
    env_file.write_text("org: env-org\n", encoding="utf-8")
    monkeypatch.setenv("GH_SYNC_CONFIG", str(env_file))

    explicit = tmp_path / "flag.yaml"
    explicit.write_text("org: flag-org\n", encoding="utf-8")

    assert load_config(explicit).org == "flag-org"


def test_missing_default_names_example_and_destination(
    tmp_path, monkeypatch, make_hermes_home
):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))

    with pytest.raises(ConfigError) as excinfo:
        load_config()

    message = str(excinfo.value)
    assert "config.example.yaml" in message
    assert str(home / "gh-kanban-sync" / "config.yaml") in message


def test_shipped_example_loads_and_validates(repo_root):
    config = load_config(repo_root / "config.example.yaml")

    assert config.org == "example-org"
    assert config.prwatch.author is None
    assert config.dry_run is True
    assert config.github.app_id is None
    assert config.github.private_key_path.endswith("github-app.pem")
    assert config.repos == {}
    assert config.unmapped_repo.board == "default"
    assert config.discord.targets == {"dev": "#dev", "logs": "#logs"}
    assert config.state.dir == ""
    assert config.reviews.coalesce_seconds == 60
    assert config.reviews.check_run is True
    assert config.reviews.standby_comment is True
    assert config.reviews.commands is True
    assert config.reviews.commands_mentions == ()
    assert config.reviews.verdict_map == DEFAULT_VERDICT_MAP
    assert config.timing.review_debounce_seconds == 600
    assert config.kanban.shared_home == ""


def test_prwatch_author_is_read(tmp_path):
    path = tmp_path / "prwatch.yaml"
    path.write_text(
        "org: example-org\nprwatch:\n  author: octocat\n", encoding="utf-8"
    )

    assert load_config(path).prwatch.author == "octocat"


def test_prwatch_author_is_stripped(tmp_path):
    path = tmp_path / "prwatch.yaml"
    path.write_text(
        "org: example-org\nprwatch:\n  author: '  octocat  '\n", encoding="utf-8"
    )

    assert load_config(path).prwatch.author == "octocat"


def test_prwatch_author_absent_is_none(tmp_path):
    path = tmp_path / "no-prwatch.yaml"
    path.write_text("org: example-org\n", encoding="utf-8")

    assert load_config(path).prwatch.author is None


def test_prwatch_author_null_is_none(tmp_path):
    path = tmp_path / "null-prwatch.yaml"
    path.write_text(
        "org: example-org\nprwatch:\n  author: null\n", encoding="utf-8"
    )

    assert load_config(path).prwatch.author is None


def test_prwatch_author_blank_is_none(tmp_path):
    path = tmp_path / "blank-prwatch.yaml"
    path.write_text(
        "org: example-org\nprwatch:\n  author: '   '\n", encoding="utf-8"
    )

    assert load_config(path).prwatch.author is None


@pytest.mark.parametrize("value", ["[octocat]", "42", "true"])
def test_prwatch_author_non_string_is_an_error(tmp_path, value):
    path = tmp_path / "bad-prwatch.yaml"
    path.write_text(
        "org: example-org\nprwatch:\n  author: %s\n" % value, encoding="utf-8"
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "prwatch.author must be a string or null" in str(excinfo.value)


def test_prs_defaults_apply_when_section_absent(tmp_path):
    path = tmp_path / "no-prs.yaml"
    path.write_text("org: example-org\n", encoding="utf-8")

    config = load_config(path)

    assert config.prs.skip_head_prefixes == ("release-please--",)
    assert config.prs.skip_title_prefixes == (
        "chore(main): release",
        "chore: release",
    )


def test_is_release_pr_title_prefix_requires_a_version(shipped_config):
    def pr(title, head_ref):
        return {"title": title, "head": {"ref": head_ref}}

    assert (
        shipped_config.is_release_pr(
            pr("chore: release notes typo", "docs/release-notes-typo")
        )
        is False
    )
    assert shipped_config.is_release_pr(pr("Add thing", "feat/x")) is False
    assert (
        shipped_config.is_release_pr(
            pr("chore(main): release 0.5.1", "feat/x")
        )
        is True
    )
    assert (
        shipped_config.is_release_pr(pr("chore: release v1.2.3", "feat/x")) is True
    )
    assert (
        shipped_config.is_release_pr(
            pr("chore: release v1.2.3-rc.1", "feat/x")
        )
        is True
    )
    assert (
        shipped_config.is_release_pr(
            pr("Add thing", "release-please--branches--main")
        )
        is True
    )


def test_prs_empty_lists_disable_the_skips(tmp_path):
    path = tmp_path / "empty-prs.yaml"
    path.write_text(
        "org: example-org\n"
        "prs:\n"
        "  skip_head_prefixes: []\n"
        "  skip_title_prefixes: []\n",
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.prs.skip_head_prefixes == ()
    assert config.prs.skip_title_prefixes == ()


@pytest.mark.parametrize(
    "body",
    [
        "prs:\n  skip_head_prefixes: nope\n",
        "prs:\n  skip_title_prefixes: 42\n",
        "prs:\n  skip_head_prefixes: [1]\n",
    ],
)
def test_prs_bad_types_are_an_error(tmp_path, body):
    path = tmp_path / "bad-prs.yaml"
    path.write_text("org: example-org\n" + body, encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "prs." in str(excinfo.value)


def test_repo_ships_no_live_config(repo_root):
    assert not (repo_root / "config.yaml").exists()


def _reviews_config(tmp_path, name, body):
    path = tmp_path / name
    path.write_text("org: example-org\n" + body, encoding="utf-8")
    return load_config(path)


def test_reviews_coalesce_seconds_parses(tmp_path):
    default = _reviews_config(tmp_path, "default-reviews.yaml", "")
    assert default.reviews.coalesce_seconds == 60

    explicit = _reviews_config(
        tmp_path,
        "explicit-reviews.yaml",
        "reviews:\n  coalesce_seconds: 15\n",
    )
    assert explicit.reviews.coalesce_seconds == 15


def test_legacy_timing_review_debounce_seconds_still_parses(tmp_path):
    config = _reviews_config(
        tmp_path,
        "legacy-reviews.yaml",
        "timing:\n  review_debounce_seconds: 600\n",
    )

    assert config.reviews.coalesce_seconds == 600
    assert config.timing.review_debounce_seconds == 600


def test_reviews_key_wins_over_legacy_timing(tmp_path):
    config = _reviews_config(
        tmp_path,
        "both-reviews.yaml",
        "timing:\n  review_debounce_seconds: 600\n"
        "reviews:\n  coalesce_seconds: 30\n",
    )

    assert config.reviews.coalesce_seconds == 30
    assert config.timing.review_debounce_seconds == 600


@pytest.mark.parametrize("value", ['"60"', "0", "-5", "true"])
def test_reviews_coalesce_seconds_rejects_non_integer(tmp_path, value):
    path = tmp_path / "bad-reviews.yaml"
    path.write_text(
        "org: example-org\nreviews:\n  coalesce_seconds: %s\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "reviews.coalesce_seconds" in str(excinfo.value)


def test_reviews_standby_comment_defaults_on(tmp_path):
    config = _reviews_config(tmp_path, "default-standby.yaml", "")
    assert config.reviews.standby_comment is True


def test_reviews_standby_comment_parses_false(tmp_path):
    config = _reviews_config(
        tmp_path,
        "standby-off.yaml",
        "reviews:\n  standby_comment: false\n",
    )
    assert config.reviews.standby_comment is False


@pytest.mark.parametrize("value", ['"yes"', "1", "null"])
def test_reviews_standby_comment_rejects_non_boolean(tmp_path, value):
    path = tmp_path / "bad-standby.yaml"
    path.write_text(
        "org: example-org\nreviews:\n  standby_comment: %s\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "reviews.standby_comment" in str(excinfo.value)


def test_legacy_only_config_equals_default_reviews(tmp_path):
    config = _reviews_config(tmp_path, "legacy-only.yaml", "")

    assert config.reviews == ReviewsConfig()
    assert config.reviews.coalesce_seconds == 60
    assert config.reviews.check_run is True
    assert config.reviews.standby_comment is True
    assert config.reviews.commands is True
    assert config.reviews.commands_mentions == ()
    assert config.reviews.verdict_map == DEFAULT_VERDICT_MAP


def test_unknown_reviews_key_is_an_error(tmp_path):
    path = tmp_path / "unknown-reviews.yaml"
    path.write_text(
        "org: example-org\nreviews:\n  surprise: true\n", encoding="utf-8"
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)

    message = str(excinfo.value)
    assert "surprise" in message
    assert "reviews" in message
    assert "check_run" in message
    assert "coalesce_seconds" in message
    assert "commands" in message
    assert "commands_mentions" in message
    assert "standby_comment" in message
    assert "verdict_map" in message


def test_reviews_check_run_parses_false(tmp_path):
    config = _reviews_config(
        tmp_path,
        "check-run-off.yaml",
        "reviews:\n  check_run: false\n",
    )

    assert config.reviews.check_run is False


@pytest.mark.parametrize("value", ['"yes"', "1", "null"])
def test_reviews_check_run_rejects_non_boolean(tmp_path, value):
    path = tmp_path / "bad-check-run.yaml"
    path.write_text(
        "org: example-org\nreviews:\n  check_run: %s\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "reviews.check_run" in str(excinfo.value)


def test_reviews_verdict_map_override_preserves_order(tmp_path):
    config = _reviews_config(
        tmp_path,
        "verdict-map.yaml",
        "reviews:\n"
        "  verdict_map:\n"
        "    blocked: failure\n"
        "    ship: neutral\n",
    )

    assert config.reviews.verdict_map == (
        ("blocked", "failure"),
        ("ship", "neutral"),
    )


def test_reviews_verdict_map_names_the_bad_value(tmp_path):
    path = tmp_path / "bad-verdict-map.yaml"
    path.write_text(
        "org: example-org\nreviews:\n  verdict_map:\n    ship: bogus\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "reviews.verdict_map" in str(excinfo.value)
    assert "bogus" in str(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        "reviews:\n  verdict_map:\n    ship: bogus\n",
        "reviews:\n  verdict_map: [ship, success]\n",
        "reviews:\n  verdict_map: {}\n",
        "reviews:\n  verdict_map:\n    42: success\n",
    ],
)
def test_reviews_verdict_map_bad_values_are_an_error(tmp_path, body):
    path = tmp_path / "bad-verdict-map.yaml"
    path.write_text("org: example-org\n" + body, encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "reviews.verdict_map" in str(excinfo.value)


def test_default_verdict_map_matches_checkruns_table(tmp_path):
    config = _reviews_config(tmp_path, "default-verdict-map.yaml", "")

    assert dict(config.reviews.verdict_map) == {
        verdict: conclusion.conclusion
        for verdict, conclusion in checkruns._VERDICTS.items()
    }


# -- kanban.shared_home ----------------------------------------------------
def _kanban_config(tmp_path, body):
    path = tmp_path / "kanban.yaml"
    path.write_text("org: example-org\n" + body, encoding="utf-8")
    return load_config(path)


def test_kanban_shared_home_defaults_to_the_profile_home(
    tmp_path, monkeypatch, make_hermes_home
):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))

    config = _kanban_config(tmp_path, "")

    assert config.kanban.shared_home == ""
    assert config.shared_kanban_home is None
    assert config.kanban_home == home
    assert config.kanban_status() == "kanban: profile=%s" % home


def test_kanban_shared_home_is_kept_raw_and_expanded_lazily(
    tmp_path, monkeypatch, make_hermes_home
):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))

    config = _kanban_config(
        tmp_path, 'kanban:\n  shared_home: "~/shared-kanban"\n'
    )

    expanded = Path("~/shared-kanban").expanduser()
    assert config.kanban.shared_home == "~/shared-kanban"
    assert config.shared_kanban_home == expanded
    assert config.kanban_home == expanded
    assert config.kanban_status() == "kanban: shared=%s" % expanded


@pytest.mark.parametrize("value", ["null", '""'])
def test_kanban_empty_shared_home_means_unset(
    tmp_path, monkeypatch, make_hermes_home, value
):
    home = make_hermes_home()
    monkeypatch.setenv("HERMES_HOME", str(home))

    config = _kanban_config(
        tmp_path, "kanban:\n  shared_home: %s\n" % value
    )

    assert config.kanban.shared_home == ""
    assert config.shared_kanban_home is None
    assert config.kanban_home == home


@pytest.mark.parametrize("value", ["42", "true", "[a, b]", "{a: b}"])
def test_kanban_shared_home_rejects_non_strings(tmp_path, value):
    path = tmp_path / "bad-kanban.yaml"
    path.write_text(
        "org: example-org\nkanban:\n  shared_home: %s\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "kanban.shared_home" in str(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        "kanban:\n  surprise: true\n",
        "kanban:\n  shared_home: ~/x\n  surprise: true\n",
        "kanban: [a, b]\n",
    ],
)
def test_kanban_unknown_or_malformed_section_is_an_error(tmp_path, body):
    path = tmp_path / "bad-kanban.yaml"
    path.write_text("org: example-org\n" + body, encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    message = str(excinfo.value)
    assert "kanban" in message


def test_repo_areas_are_parsed_and_normalised(tmp_path):
    path = tmp_path / "areas.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo:\n"
        "    board: sample-board\n"
        '    checkout: "~/projects/sample-repo"\n'
        '    areas: [" sync ", "", "Sync", "budgets", "ui"]\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.repos["sample-repo"].areas == ("sync", "budgets", "ui")
    assert config.areas_for("sample-repo") == ("sync", "budgets", "ui")
    assert config.areas_for("not-a-repo") == ()


def test_repo_areas_default_to_empty(shipped_config):
    assert shipped_config.repos["sur9e"].areas == ()
    assert shipped_config.areas_for("sur9e") == ()


@pytest.mark.parametrize("value", ["sync", "42", "true", "{a: b}"])
def test_repo_areas_rejects_non_lists(tmp_path, value):
    path = tmp_path / "bad-areas.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo: {board: sample-board, areas: %s}\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "repos.sample-repo.areas" in str(excinfo.value)


@pytest.mark.parametrize("value", ["[1]", "[sync, 2]", "[true]"])
def test_repo_areas_rejects_non_string_entries(tmp_path, value):
    path = tmp_path / "bad-areas.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo: {board: sample-board, areas: %s}\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "repos.sample-repo.areas entries must be strings" in str(
        excinfo.value
    )


RELEASE_FILES_DEFAULT = (
    "CHANGELOG.md",
    ".release-please-manifest.json",
    "plugin.yaml",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
)


def test_prs_release_files_default_is_exact_paths_only(shipped_config):
    assert shipped_config.prs.release_files == RELEASE_FILES_DEFAULT
    assert not any("*" in path for path in shipped_config.prs.release_files)


def test_shipped_example_release_files_match_the_default(repo_root):
    config = load_config(repo_root / "config.example.yaml")

    assert config.prs.release_files == RELEASE_FILES_DEFAULT


def test_prs_release_committers_default_is_web_flow(shipped_config):
    assert shipped_config.prs.release_committers == ("web-flow",)


def test_shipped_example_release_committers_match_the_default(repo_root):
    config = load_config(repo_root / "config.example.yaml")

    assert config.prs.release_committers == ("web-flow",)


def test_prs_release_committers_parses_a_custom_list(tmp_path):
    path = tmp_path / "release-committers.yaml"
    path.write_text(
        "org: example-org\n"
        "prs:\n"
        '  release_committers: ["web-flow", "release-committer[bot]"]\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.prs.release_committers == ("web-flow", "release-committer[bot]")


def test_prs_release_committers_rejects_non_string_entries(tmp_path):
    path = tmp_path / "release-committers.yaml"
    path.write_text(
        "org: example-org\n"
        "prs:\n"
        "  release_committers: [web-flow, 7]\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)

    assert "prs.release_committers entries must be strings" in str(excinfo.value)


def test_repo_release_files_extend_the_default_for_that_repo_only(tmp_path):
    path = tmp_path / "release-files.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo:\n"
        "    board: sample-board\n"
        '    release_files: ["mockreview/__init__.py", " docs/x.md ", '
        '"mockreview/__init__.py", "MockReview/__init__.py", "CHANGELOG.md"]\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.repos["sample-repo"].release_files == (
        "mockreview/__init__.py",
        "docs/x.md",
        "MockReview/__init__.py",
        "CHANGELOG.md",
    )
    assert config.release_files_for("sample-repo") == RELEASE_FILES_DEFAULT + (
        "mockreview/__init__.py",
        "docs/x.md",
        "MockReview/__init__.py",
    )
    assert config.release_files_for("not-a-repo") == RELEASE_FILES_DEFAULT


def test_repo_release_files_default_to_empty(shipped_config):
    assert shipped_config.repos["sur9e"].release_files == ()
    assert shipped_config.release_files_for("sur9e") == RELEASE_FILES_DEFAULT


@pytest.mark.parametrize("value", ["sync", "42", "true", "{a: b}"])
def test_repo_release_files_rejects_non_lists(tmp_path, value):
    path = tmp_path / "bad-release-files.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo: {board: sample-board, release_files: %s}\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "repos.sample-repo.release_files" in str(excinfo.value)


@pytest.mark.parametrize("value", ["[1]", "[docs/x.md, 2]", "[true]"])
def test_repo_release_files_rejects_non_string_entries(tmp_path, value):
    path = tmp_path / "bad-release-files.yaml"
    path.write_text(
        "org: example-org\n"
        "repos:\n"
        "  sample-repo: {board: sample-board, release_files: %s}\n" % value,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "repos.sample-repo.release_files entries must be strings" in str(
        excinfo.value
    )


def test_label_helper_python_is_kept_verbatim(tmp_path):
    path = tmp_path / "label-python.yaml"
    path.write_text(
        "org: example-org\n"
        'label_helper_python: "~/x/python3"\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.label_helper_python == "~/x/python3"


def test_label_helper_python_rejects_non_strings(tmp_path):
    path = tmp_path / "bad-label-python.yaml"
    path.write_text(
        "org: example-org\n"
        "label_helper_python: 42\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "label_helper_python" in str(excinfo.value)


# -- shared state dir: profile workers must use the root state ------------
def _write_root_config(tmp_path, text="org: example-org\n"):
    path = tmp_path / "gh-kanban-sync" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_profile_state_dir_follows_kanban_shared_home(
    tmp_path, monkeypatch, make_hermes_home
):
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    _write_root_config(
        tmp_path,
        "org: example-org\nkanban:\n  shared_home: %s\n" % tmp_path,
    )

    config = load_config()

    assert config.state_dir == tmp_path / "gh-kanban-sync"


def test_profile_state_dir_falls_back_to_the_root_config_home(
    tmp_path, monkeypatch, make_hermes_home
):
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    root_config = _write_root_config(tmp_path)

    config = load_config()

    assert config.source_path == root_config
    assert config.state_dir == tmp_path / "gh-kanban-sync"


def test_profile_state_dir_precedence_still_honours_config_env_and_cli(
    tmp_path, monkeypatch, make_hermes_home
):
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    _write_root_config(
        tmp_path,
        "org: example-org\n"
        "state:\n  dir: %s\n"
        "kanban:\n  shared_home: %s\n"
        % (tmp_path / "explicit", tmp_path / "shared"),
    )

    config = load_config()
    assert config.state_dir == tmp_path / "explicit"

    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(tmp_path / "env-state"))
    assert load_config().state_dir == tmp_path / "env-state"

    overridden = with_overrides(load_config(), state_dir=tmp_path / "cli-state")
    assert overridden.state_dir == tmp_path / "cli-state"


def test_root_daemon_state_dir_default_is_unchanged(
    tmp_path, monkeypatch, make_hermes_home
):
    root = make_hermes_home("hermes")
    monkeypatch.setenv("HERMES_HOME", str(root))
    _write_root_config(root)

    assert load_config().state_dir == root / "gh-kanban-sync"

    monkeypatch.delenv("HERMES_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    native = tmp_path / ".hermes"
    _write_root_config(native)

    assert load_config().state_dir == native / "gh-kanban-sync"


def test_profile_with_its_own_config_keeps_state_inside_the_profile(
    tmp_path, monkeypatch, make_hermes_home
):
    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    own = _write_root_config(profile)
    _write_root_config(tmp_path, "org: other-org\n")

    config = load_config()

    assert config.source_path == own
    assert config.state_dir == profile / "gh-kanban-sync"


def _sync_events(state_dir):
    import json

    path = Path(state_dir) / "sync.log"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_build_context_warns_once_about_a_stray_profile_state(
    tmp_path, monkeypatch, make_hermes_home
):
    from gh_kanban_sync.context import build_context
    from tests.fakes import RecorderRunner

    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    _write_root_config(tmp_path)
    stray = profile / "gh-kanban-sync" / "state.db"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("", encoding="utf-8")

    config = load_config()
    ctx = build_context(config, runner=RecorderRunner())
    try:
        pass
    finally:
        ctx.close()

    assert config.state_dir == tmp_path / "gh-kanban-sync"
    events = [
        event
        for event in _sync_events(config.state_dir)
        if event.get("event") == "config.stray_profile_state"
    ]
    assert len(events) == 1
    assert events[0]["level"] == "WARNING"
    assert str(stray) in events[0]["msg"]
    assert str(config.state_dir / "state.db") in events[0]["msg"]
    assert stray.exists()


def test_build_context_does_not_warn_when_the_state_is_the_profile_state(
    tmp_path, monkeypatch, make_hermes_home
):
    from gh_kanban_sync.context import build_context
    from tests.fakes import RecorderRunner

    profile = make_hermes_home("profiles/reviewer")
    monkeypatch.setenv("HERMES_HOME", str(profile))
    _write_root_config(profile)
    (profile / "gh-kanban-sync" / "state.db").write_text("", encoding="utf-8")

    config = load_config()
    ctx = build_context(config, runner=RecorderRunner())
    try:
        pass
    finally:
        ctx.close()

    assert config.state_dir == profile / "gh-kanban-sync"
    events = [
        event
        for event in _sync_events(config.state_dir)
        if event.get("event") == "config.stray_profile_state"
    ]
    assert events == []


def test_build_context_does_not_warn_for_the_root_daemon(
    tmp_path, monkeypatch, make_hermes_home
):
    from gh_kanban_sync.context import build_context
    from tests.fakes import RecorderRunner

    root = make_hermes_home("hermes")
    monkeypatch.setenv("HERMES_HOME", str(root))
    _write_root_config(root)
    (root / "gh-kanban-sync" / "state.db").write_text("", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(elsewhere))

    config = load_config()
    ctx = build_context(config, runner=RecorderRunner())
    try:
        pass
    finally:
        ctx.close()

    events = [
        event
        for event in _sync_events(elsewhere)
        if event.get("event") == "config.stray_profile_state"
    ]
    assert events == []


def test_build_context_does_not_warn_when_hermes_home_is_unset_and_native(
    tmp_path, monkeypatch
):
    from gh_kanban_sync.context import build_context
    from tests.fakes import RecorderRunner

    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    native = tmp_path / ".hermes"
    _write_root_config(native)
    (native / "gh-kanban-sync" / "state.db").write_text("", encoding="utf-8")
    elsewhere = tmp_path / "native-elsewhere"
    monkeypatch.setenv("GH_SYNC_STATE_DIR", str(elsewhere))

    config = load_config()
    ctx = build_context(config, runner=RecorderRunner())
    try:
        pass
    finally:
        ctx.close()

    events = [
        event
        for event in _sync_events(elsewhere)
        if event.get("event") == "config.stray_profile_state"
    ]
    assert events == []
