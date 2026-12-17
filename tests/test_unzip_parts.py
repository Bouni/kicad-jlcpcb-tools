"""Regression tests for split database archive combining, validation, and replacement."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import io
from pathlib import Path
import sqlite3
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import pytest

from .wx_harness import load_correction_modules, load_siblings, wx_stubs


@pytest.fixture
def unzip_env() -> Iterator[tuple[ModuleType, ModuleType, ModuleType]]:
    """Load the real unzip_parts and events modules with stubbed wx."""
    stubs = wx_stubs(PostEvent=MagicMock())
    with load_siblings("unzip_parts_tests", ("events", "unzip_parts"), stubs) as loaded:
        yield loaded["unzip_parts"], loaded["events"], stubs["wx"]


def _build_zip_bytes(
    entries: list[tuple[str, bytes]], *, compression: int = ZIP_DEFLATED
) -> bytes:
    """Create an in-memory zip archive containing the given entries."""
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=compression) as zf:
        for name, content in entries:
            zf.writestr(name, content)
    return buffer.getvalue()


def _write_chunks(
    directory: Path, zipfile_name: str, payload: bytes, parts: int
) -> list[Path]:
    """Split payload into numbered chunk files ``<zipfile>.001`` .. ``<zipfile>.NNN``."""
    chunk_size = max(1, (len(payload) + parts - 1) // parts)
    written = []
    for index in range(parts):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        if not chunk and index > 0:
            break
        chunk_path = directory / f"{zipfile_name}.{index + 1:03d}"
        chunk_path.write_bytes(chunk)
        written.append(chunk_path)
    return written


def _build_catalog_bytes(
    tmp_path: Path,
    name: str,
    *,
    stock: int = 1000,
    lcsc: str = "C1",
    empty: bool = False,
    valid_schema: bool = True,
) -> bytes:
    """Build a temporary SQLite parts catalog and return its raw bytes."""
    db_path = tmp_path / f"seed-{name}"
    db_path.unlink(missing_ok=True)
    with contextlib.closing(sqlite3.connect(db_path)) as connection, connection:
        if not valid_schema:
            connection.execute("CREATE TABLE wrong_schema (id INTEGER PRIMARY KEY)")
        else:
            connection.executescript(
                """
                CREATE VIRTUAL TABLE parts USING fts5(
                    "LCSC Part", "MFR.Part", "Package", "Library Type", "Stock",
                    "Manufacturer", "Description", "Price", "First Category",
                    "Second Category", "Solder Joint"
                );
                CREATE TABLE categories ("First Category", "Second Category");
                CREATE TABLE meta (last_update, size, partcount);
                """
            )
            if not empty:
                connection.execute(
                    "INSERT INTO categories VALUES (?, ?)",
                    ("Resistors", "Chip Resistor - Surface Mount"),
                )
                connection.execute("INSERT INTO meta VALUES ('2026-09-10', 1, 1)")
                connection.execute(
                    "INSERT INTO parts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        lcsc,
                        "TEST-1",
                        "0603",
                        "Basic",
                        stock,
                        "Test Manufacturer",
                        "100mW 10kΩ 75V Thick Film Resistor ±1%",
                        "1-:0.10",
                        "Resistors",
                        "Chip Resistor - Surface Mount",
                        2,
                    ),
                )
    data = db_path.read_bytes()
    db_path.unlink()
    return data


def _mock_chunk_server(
    monkeypatch: pytest.MonkeyPatch,
    library_module: ModuleType,
    chunk_file_name: str,
    chunk_prefix: str,
    chunks: list[bytes],
) -> None:
    """Serve count and numbered chunk payloads from Library.download()'s HTTP calls."""

    def fake_get(url: str, *_args: object, **_kwargs: object) -> SimpleNamespace:
        if url.endswith(chunk_file_name):
            return SimpleNamespace(status_code=200, text=str(len(chunks)))
        for idx, payload in enumerate(chunks, 1):
            if url.endswith(f"{chunk_prefix}{idx:03}"):
                return SimpleNamespace(
                    status_code=200,
                    headers={"Content-Length": str(len(payload))},
                    iter_content=lambda chunk_size=4096, data=payload: [
                        data[i : i + chunk_size]
                        for i in range(0, len(data), chunk_size)
                    ],
                )
        return SimpleNamespace(status_code=404, text="", headers={})

    monkeypatch.setattr(library_module.requests, "get", fake_get)


def _split_bytes(payload: bytes, parts: int) -> list[bytes]:
    """Split raw bytes into ``parts`` non-empty segments."""
    chunk_size = max(1, (len(payload) + parts - 1) // parts)
    return [
        payload[i * chunk_size : (i + 1) * chunk_size]
        for i in range(parts)
        if payload[i * chunk_size : (i + 1) * chunk_size]
    ]


def test_combines_chunks_in_numeric_order_and_ignores_unrelated_siblings(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Combine only supplied chunks in order while leaving unrelated files alone."""
    unzip_mod, events_mod, wx_mod = unzip_env
    payload = b"database-content-" * 100
    archive = _build_zip_bytes([("parts-fts5.db", payload)])
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=10)
    assert len(chunks) == 10

    stray_tmp = tmp_path / "parts-fts5.db.zip.tmp"
    stray_tmp.write_bytes(b"stray")
    stale_chunk = tmp_path / "parts-fts5.db.zip.011"
    stale_chunk.write_bytes(b"stale")
    stray_dir = tmp_path / "parts-fts5.db.zip.999"
    stray_dir.mkdir()

    destination = tmp_path / "parts-fts5.db"
    unzip_mod.unzip_parts(object(), chunks, destination)

    assert destination.read_bytes() == payload
    assert not any(chunk.exists() for chunk in chunks)
    assert stray_tmp.read_bytes() == b"stray"
    assert stale_chunk.read_bytes() == b"stale"
    assert stray_dir.is_dir()
    assert [p.name for p in tmp_path.iterdir()] == sorted(
        [
            "parts-fts5.db",
            "parts-fts5.db.zip.011",
            "parts-fts5.db.zip.999",
            "parts-fts5.db.zip.tmp",
        ]
    )

    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert isinstance(posted[0], events_mod.UnzipCombiningStartedEvent)
    assert isinstance(posted[-1], events_mod.UnzipExtractingCompletedEvent)


def test_missing_chunks_raises_without_creating_staging_files(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Fail cleanly when no chunk paths are provided and leave destination untouched."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    destination = tmp_path / "parts-fts5.db"
    destination.write_bytes(b"keep-me")

    with pytest.raises(FileNotFoundError, match="No archive chunks provided"):
        unzip_mod.unzip_parts(object(), [], destination)

    assert destination.read_bytes() == b"keep-me"
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]


def test_corrupt_midstream_extraction_preserves_existing_db_and_cleans_staging(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Keep the live database intact and remove staging dir when CRC fails mid-extract."""
    unzip_mod, events_mod, wx_mod = unzip_env
    existing_db = tmp_path / "parts-fts5.db"
    existing_db.write_bytes(b"original-working-database")

    content = b"A" * (1024 * 1024 + 4096)
    archive = bytearray(
        _build_zip_bytes([("parts-fts5.db", content)], compression=ZIP_STORED)
    )
    payload_offset = archive.index(b"A" * 64)
    archive[payload_offset + len(content) - 1] ^= 0xFF
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", bytes(archive), parts=2)

    with pytest.raises(BadZipFile):
        unzip_mod.unzip_parts(object(), chunks, existing_db)

    assert existing_db.read_bytes() == b"original-working-database"
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]
    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert not any(
        isinstance(ev, events_mod.UnzipExtractingCompletedEvent) for ev in posted
    )


def test_validation_rejection_preserves_existing_db_and_cleans_staging(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Never overwrite destination when validate_candidate rejects the extracted file."""
    unzip_mod, events_mod, wx_mod = unzip_env
    existing_db = tmp_path / "parts-fts5.db"
    existing_db.write_bytes(b"original-working-database")

    archive = _build_zip_bytes([("parts-fts5.db", b"bad-candidate")])
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)

    seen_candidates: list[Path] = []

    def reject(candidate_path: str) -> bool:
        seen_candidates.append(Path(candidate_path))
        assert Path(candidate_path).read_bytes() == b"bad-candidate"
        assert existing_db.read_bytes() == b"original-working-database"
        return False

    with pytest.raises(ValueError, match="failed validation"):
        unzip_mod.unzip_parts(object(), chunks, existing_db, reject)

    assert len(seen_candidates) == 1
    assert existing_db.read_bytes() == b"original-working-database"
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]
    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert not any(
        isinstance(ev, events_mod.UnzipExtractingCompletedEvent) for ev in posted
    )


@pytest.mark.parametrize(
    "entries",
    [
        [("subdir/", b"")],
        [("parts-fts5.db", b"one"), ("extra.db", b"two")],
    ],
)
def test_requires_exactly_one_file_member(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType],
    tmp_path: Path,
    entries: list[tuple[str, bytes]],
) -> None:
    """Reject archives with zero or multiple file members and clean staging."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes(entries)
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)

    with pytest.raises(BadZipFile, match="Expected 1 file in zip archive"):
        unzip_mod.unzip_parts(object(), chunks, tmp_path / "parts-fts5.db")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "wrong_name",
    [
        "basic-parts-fts5.db",
        "../escape.db",
        "/abs.db",
        "sub/parts-fts5.db",
        r"sub\parts-fts5.db",
        "C:parts-fts5.db",
    ],
)
def test_rejects_mismatched_or_unsafe_archive_member_names(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType],
    tmp_path: Path,
    wrong_name: str,
) -> None:
    """Require the single archive file member to match the destination basename."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes([(wrong_name, b"wrong")])
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)
    destination = tmp_path / "parts-fts5.db"
    destination.write_bytes(b"existing")

    with pytest.raises(BadZipFile, match="Expected archive member"):
        unzip_mod.unzip_parts(object(), chunks, destination)

    assert destination.read_bytes() == b"existing"
    assert not (tmp_path.parent / "escape.db").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]


def test_skips_leading_directory_entry(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Skip leading directory entries when the sole file member matches destination."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes(
        [("dir/", b""), ("parts-fts5.db", b"hello")], compression=ZIP_DEFLATED
    )
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)
    destination = tmp_path / "parts-fts5.db"

    unzip_mod.unzip_parts(object(), chunks, destination)

    assert destination.read_bytes() == b"hello"
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]


def test_zero_reported_file_size_does_not_divide_by_zero(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Handle a zero file_size header without raising ZeroDivisionError."""
    unzip_mod, events_mod, wx_mod = unzip_env
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", b"placeholder", parts=1)

    class _ZeroSizeInfo:
        filename = "parts-fts5.db"
        file_size = 0

        def is_dir(self) -> bool:
            return False

    class _ZeroSizeZip:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _ZeroSizeZip:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def infolist(self) -> list[_ZeroSizeInfo]:
            return [_ZeroSizeInfo()]

        def open(self, _info: _ZeroSizeInfo) -> io.BytesIO:
            return io.BytesIO(b"hello")

    monkeypatch.setattr(unzip_mod, "ZipFile", _ZeroSizeZip)
    destination = tmp_path / "parts-fts5.db"
    unzip_mod.unzip_parts(object(), chunks, destination)

    assert destination.read_bytes() == b"hello"
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]
    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert any(
        isinstance(ev, events_mod.UnzipExtractingProgressEvent) and ev.value == 100.0
        for ev in posted
    )


@pytest.mark.parametrize(
    "bad_archive_kind",
    ["zero-byte member", "incompatible schema", "wrong catalog"],
)
def test_library_download_rejects_bad_candidate_preserves_catalogs_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bad_archive_kind: str,
) -> None:
    """Rejected downloads preserve both catalogs, keep stale chunks, and allow retry."""
    with load_correction_modules(names=("events", "unzip_parts")) as modules:
        monkeypatch.setattr(
            modules.library.Library,
            "_start_initial_remote_corrections",
            lambda *_args: None,
        )
        datadir = tmp_path / "data"
        parent = SimpleNamespace(
            settings={
                "library": {
                    "data_path": str(datadir),
                    "selected_library": "current-parts",
                }
            },
            project_path=str(tmp_path / "project"),
        )
        current_bytes = _build_catalog_bytes(
            tmp_path, "current-old.db", stock=111, lcsc="C100"
        )
        basic_bytes = _build_catalog_bytes(tmp_path, "basic.db", stock=222, lcsc="C200")
        datadir.mkdir(parents=True, exist_ok=True)
        current_path = datadir / "current-parts-fts5.db"
        basic_path = datadir / "basic-parts-fts5.db"
        current_path.write_bytes(current_bytes)
        basic_path.write_bytes(basic_bytes)
        stale_chunk = datadir / "current-parts-fts5.db.zip.003"
        stale_chunk.write_bytes(b"stale-older-chunk")

        library = modules.library.Library(parent)
        assert library.state == modules.library.LibraryState.INITIALIZED

        if bad_archive_kind == "zero-byte member":
            bad_zip = _build_zip_bytes([("current-parts-fts5.db", b"")])
        elif bad_archive_kind == "incompatible schema":
            bad_db = _build_catalog_bytes(
                tmp_path, "incompatible.db", valid_schema=False
            )
            bad_zip = _build_zip_bytes([("current-parts-fts5.db", bad_db)])
        else:
            other_db = _build_catalog_bytes(
                tmp_path, "new-basic.db", stock=333, lcsc="C300"
            )
            bad_zip = _build_zip_bytes([("basic-parts-fts5.db", other_db)])

        _mock_chunk_server(
            monkeypatch,
            modules.library,
            "chunk_num_current_parts_fts5.txt",
            "current-parts-fts5.db.zip.",
            _split_bytes(bad_zip, 2),
        )
        assert library.download() is False
        assert current_path.read_bytes() == current_bytes
        assert basic_path.read_bytes() == basic_bytes
        assert stale_chunk.read_bytes() == b"stale-older-chunk"
        assert library.has_usable_parts_catalog() is True
        assert library.get_part_details("C100")["stock"] == 111

        # Retry with a valid 2-chunk update for the selected catalog.
        good_db = _build_catalog_bytes(
            tmp_path, "current-new.db", stock=999, lcsc="C999"
        )
        good_zip = _build_zip_bytes([("current-parts-fts5.db", good_db)])
        _mock_chunk_server(
            monkeypatch,
            modules.library,
            "chunk_num_current_parts_fts5.txt",
            "current-parts-fts5.db.zip.",
            _split_bytes(good_zip, 2),
        )
        assert library.download() is True
        assert current_path.read_bytes() == good_db
        assert basic_path.read_bytes() == basic_bytes
        assert stale_chunk.read_bytes() == b"stale-older-chunk"
        assert not (datadir / "current-parts-fts5.db.zip.001").exists()
        assert not (datadir / "current-parts-fts5.db.zip.002").exists()
        assert library.has_usable_parts_catalog() is True
        assert library.get_part_details("C999")["stock"] == 999


def test_library_download_accepts_intentionally_empty_valid_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An intentionally empty catalog with valid schema replaces the existing catalog."""
    with load_correction_modules(names=("events", "unzip_parts")) as modules:
        monkeypatch.setattr(
            modules.library.Library,
            "_start_initial_remote_corrections",
            lambda *_args: None,
        )
        datadir = tmp_path / "data"
        parent = SimpleNamespace(
            settings={
                "library": {
                    "data_path": str(datadir),
                    "selected_library": "current-parts",
                }
            },
            project_path=str(tmp_path / "project"),
        )
        datadir.mkdir(parents=True, exist_ok=True)
        current_path = datadir / "current-parts-fts5.db"
        current_path.write_bytes(
            _build_catalog_bytes(tmp_path, "populated.db", stock=111, lcsc="C100")
        )
        library = modules.library.Library(parent)

        empty_valid_db = _build_catalog_bytes(tmp_path, "empty.db", empty=True)
        empty_zip = _build_zip_bytes([("current-parts-fts5.db", empty_valid_db)])
        _mock_chunk_server(
            monkeypatch,
            modules.library,
            "chunk_num_current_parts_fts5.txt",
            "current-parts-fts5.db.zip.",
            _split_bytes(empty_zip, 2),
        )
        assert library.download() is True
        assert current_path.read_bytes() == empty_valid_db
        assert library.has_usable_parts_catalog() is True
        assert library.get_part_details("C100") == {}
