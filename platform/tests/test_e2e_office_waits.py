"""The sandbox document reader is configured explicitly, and a missing reader fails before any wait."""

import pytest

from e2e.conftest import _viewer_reader


def test_explicit_viewer_reader_must_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("AILAB_VIEWER_READER_PATH", str(tmp_path / "missing.mjs"))
    with pytest.raises(RuntimeError, match="viewer reader is missing"):
        _viewer_reader(tmp_path, "mock")
