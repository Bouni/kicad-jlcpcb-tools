"""Tests for reading the plugin's VERSION file."""

from pathlib import Path

import pytest

from core import plugin_version


@pytest.fixture
def version_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the reader at a VERSION file of the test's own."""
    path = tmp_path / "VERSION"
    monkeypatch.setattr(plugin_version, "_VERSION_FILE", str(path))
    return path


def test_the_version_is_the_file_without_its_newline(version_file: Path) -> None:
    """PCM builds write their tag and a newline."""
    version_file.write_text("nightly-2026-12-18\n", encoding="utf-8")
    assert plugin_version.plugin_version() == "nightly-2026-12-18"


def test_a_missing_file_is_an_unknown_version(version_file: Path) -> None:
    """The plugin still loads without one."""
    assert plugin_version.plugin_version() == "unknown"


def test_a_file_that_is_not_utf8_is_an_unknown_version(version_file: Path) -> None:
    """Windows PowerShell 5 writes UTF-16 with a byte-order mark."""
    version_file.write_bytes("1.2.3".encode("utf-16"))
    assert plugin_version.plugin_version() == "unknown"


def test_the_repository_reads_its_own_file() -> None:
    """A git checkout carries a VERSION file of its own."""
    root = Path(__file__).resolve().parents[1]
    expected = (root / "VERSION").read_text(encoding="utf-8").strip()
    assert plugin_version.plugin_version() == expected
