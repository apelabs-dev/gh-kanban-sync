"""Non-live proof that throwaway homes are removed on success and failure."""

from __future__ import annotations

import pytest

from tests.disposable_home import disposable_home


def test_disposable_home_is_removed_after_success(tmp_path):
    home = tmp_path / "hermes-home"
    with disposable_home(home) as created:
        assert created == home
        assert home.is_dir()
        (home / "sentinel").write_text("x", encoding="utf-8")
    assert not home.exists()


def test_disposable_home_is_removed_when_body_raises(tmp_path):
    home = tmp_path / "hermes-home"
    with pytest.raises(RuntimeError):
        with disposable_home(home):
            assert home.is_dir()
            raise RuntimeError("boom")
    assert not home.exists()
