"""Check unattended correction selection against real saved databases."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from tests.wx_harness import load_correction_modules


@pytest.fixture
def modules() -> Iterator[SimpleNamespace]:
    """Load storage and matching code without starting the editor."""
    with load_correction_modules() as loaded:
        yield loaded


def _create(path: Path, statements: str) -> None:
    """Write a previous session's SQLite tables."""
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(statements)


def test_project_corrections_take_precedence_on_reopen(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """The table's presence selects local rules even before it has any rows."""
    project = tmp_path / "project.db"
    fallback = tmp_path / "global.db"
    load = modules.library.load_generation_corrections
    _create(
        fallback,
        """
        CREATE TABLE correction (regex, rotation, offset_x, offset_y);
        INSERT INTO correction VALUES ('SOT-23', 180, 0, 0);
        """,
    )
    _create(project, "CREATE TABLE metadata (key, value);")
    original = fallback.read_bytes()
    assert load(project, fallback) == (modules.data.Correction("SOT-23", 180, (0, 0)),)
    assert fallback.read_bytes() == original
    _create(project, "CREATE TABLE correction (regex, rotation, offset_x, offset_y);")
    assert load(project, fallback) == ()
    _create(
        project,
        """
        INSERT INTO correction VALUES ('SOT-23', 90, 0, -1);
        CREATE TABLE lcsc_correction (lcsc, rotation, offset_x, offset_y);
        INSERT INTO lcsc_correction VALUES (' c123 ', -90, 0.25, 0);
        """,
    )
    before = project.read_bytes()
    expected = (
        modules.data.Correction("SOT-23", 90, (0, -1)),
        modules.data.LcscCorrection("C123", -90, (0.25, 0)),
    )
    assert load(project, fallback) == expected
    assert load(project, no_corrections=True) == expected
    assert project.read_bytes() == before


def test_missing_rules_require_an_explicit_choice(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """A missing global database must never be created as an empty ruleset."""
    project = tmp_path / "jlcpcb" / "project.db"
    missing = tmp_path / "global.db"
    load = modules.library.load_generation_corrections
    with pytest.raises(ValueError, match="--no-corrections"):
        load(project)
    with pytest.raises(modules.data.CorrectionDataError, match="global.db"):
        load(project, missing)
    assert load(project, no_corrections=True) == ()
    assert not list(tmp_path.iterdir())


def test_broken_project_never_falls_back(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Refuse an unknown scope or broken local row even with a usable fallback."""
    project = tmp_path / "project.db"
    fallback = tmp_path / "global.db"
    load = modules.library.load_generation_corrections
    _create(fallback, "CREATE TABLE correction (regex, rotation, offset_x, offset_y);")
    _create(
        project,
        """
        CREATE TABLE correction (regex, rotation, offset_x, offset_y);
        INSERT INTO correction VALUES ('SOT-23', '47u', 0, 0);
        """,
    )
    with pytest.raises(modules.data.CorrectionDataError, match="47u"):
        load(project, fallback)
    project.write_bytes(b"unreadable project")
    with pytest.raises(modules.data.CorrectionDataError, match="correction scope"):
        load(project, no_corrections=True)


def test_unfinished_global_migration_blocks_export(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Pending transfers need repair in the GUI before CI can use the database."""
    fallback = tmp_path / "global.db"
    _create(
        fallback,
        """
        CREATE TABLE correction (regex, rotation, offset_x, offset_y);
        CREATE TABLE correction_migration_state (migration_key, source, status, message);
        INSERT INTO correction_migration_state
        VALUES ('rotation', 'old.db', 'pending', 'Missing custom corrections');
        """,
    )
    with pytest.raises(modules.data.CorrectionDataError, match="Missing custom"):
        modules.library.load_generation_corrections(tmp_path / "project.db", fallback)
