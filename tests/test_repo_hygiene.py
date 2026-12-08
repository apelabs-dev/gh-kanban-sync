"""The shipped tree must not carry org-specific or per-box strings.

Forbidden literals are assembled from parts so this file cannot match itself.
The same grep is run manually during release verification.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

# Assembled at runtime on purpose.
FORBIDDEN_LITERALS = (
    "/" + "Users" + "/",
    "apel" + "abs",
    "5603" + "662",
)
SNOWFLAKE_RE = re.compile(r"(?<!\d)" + r"\d{17,20}" + r"(?!\d)")
SKIP_DIRS = {".git", "__pycache__", ".dispatch", ".pytest_cache", "dist"}
TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".yaml",
    ".yml",
    ".toml",
    ".json",
    ".sh",
    ".plist",
    ".txt",
    ".cfg",
    ".ini",
}


def _iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.endswith(".egg-info")
        ]
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            if os.path.splitext(filename)[1] not in TEXT_SUFFIXES and \
                    filename not in {"LICENSE", ".gitignore"}:
                continue
            yield path


def _read(path):
    with open(path, "rb") as handle:
        return handle.read().decode("utf-8", errors="ignore")


def test_no_org_specific_or_per_box_strings(repo_root):
    violations = []
    for path in _iter_files(str(repo_root)):
        text = _read(path)
        relpath = os.path.relpath(path, str(repo_root))
        for literal in FORBIDDEN_LITERALS:
            if literal in text:
                violations.append("%s: %r" % (relpath, literal))
        match = SNOWFLAKE_RE.search(text)
        if match:
            violations.append("%s: snowflake-like %r" % (relpath, match.group(0)))

    assert violations == [], "forbidden strings in the distributable tree:\n" + \
        "\n".join(violations)


def test_readme_documents_capability_fallbacks(repo_root):
    readme = (repo_root / "README.md").read_text(encoding="utf-8")

    assert "## Requires" in readme
    assert "HERMES_WEBHOOK_EVENT_TYPE" in readme
    assert "reopen" in readme
    assert "link-ref" in readme
    # The capability override must be documented too.
    assert "GH_SYNC_CAPABILITIES" in readme


def test_shipped_tree_has_no_runnable_config(repo_root):
    assert not (repo_root / "config.yaml").exists()
    assert (repo_root / "config.example.yaml").exists()


def test_no_dispatch_evidence_is_tracked(repo_root):
    """Internal work notes must never be part of a distributable archive.

    ``.dispatch/`` is gitignored, but a force-added file would still ship in
    ``git archive`` / a catalog install. Ask git directly instead of trusting
    the ignore file.
    """
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not available")

    probe = subprocess.run(
        [git, "rev-parse", "--is-inside-work-tree"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        pytest.skip("not a git checkout")

    tracked = subprocess.run(
        [git, "ls-files", "--", ".dispatch"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked.returncode == 0, tracked.stderr
    assert tracked.stdout.strip() == "", (
        ".dispatch files must not be tracked (they ship in git archive):\n"
        + tracked.stdout
    )
