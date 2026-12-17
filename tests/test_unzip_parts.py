"""Regression tests for split database archive combining and atomic extraction."""

from __future__ import annotations

from collections.abc import Iterator
import io
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import pytest

from .wx_harness import load_siblings, wx_stubs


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


def test_combines_chunks_in_numeric_order_and_ignores_non_chunk_siblings(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Combine numeric chunks while ignoring stray sibling files and directories."""
    unzip_mod, events_mod, wx_mod = unzip_env
    payload = b"database-content-" * 100
    archive = _build_zip_bytes([("parts-fts5.db", payload)])
    # Use 10 chunks so lexicographic vs numeric ordering differs (e.g., 10 vs 2).
    chunks = _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=10)
    assert len(chunks) == 10

    stray_tmp = tmp_path / "parts-fts5.db.zip.tmp"
    stray_tmp.write_bytes(b"stray")
    stray_nested_digits = tmp_path / "parts-fts5.db.zip.backup.001"
    stray_nested_digits.write_bytes(b"backup")
    stray_dir = tmp_path / "parts-fts5.db.zip.999"
    stray_dir.mkdir()

    parent = object()
    unzip_mod.unzip_parts(parent, str(tmp_path), "parts-fts5.db.zip")

    assert (tmp_path / "parts-fts5.db").read_bytes() == payload
    assert not (tmp_path / "parts-fts5.db.zip").exists()
    assert not any(chunk.exists() for chunk in chunks)
    assert stray_tmp.read_bytes() == b"stray"
    assert stray_nested_digits.read_bytes() == b"backup"
    assert stray_dir.is_dir()

    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert isinstance(posted[0], events_mod.UnzipCombiningStartedEvent)
    assert isinstance(posted[-1], events_mod.UnzipExtractingCompletedEvent)


def test_missing_chunks_raises_without_creating_combined_zip(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Fail cleanly when no numeric chunk files exist and leave no empty zip behind."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    (tmp_path / "parts-fts5.db.zip.tmp").write_bytes(b"not a chunk")

    with pytest.raises(FileNotFoundError, match="No split archive chunks"):
        unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert not (tmp_path / "parts-fts5.db.zip").exists()


def test_corrupt_midstream_extraction_preserves_existing_db_and_cleans_temp_files(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Keep the live database intact and remove staging files when CRC fails mid-extract."""
    unzip_mod, events_mod, wx_mod = unzip_env
    existing_db = tmp_path / "parts-fts5.db"
    existing_db.write_bytes(b"original-working-database")

    # Exceed the 1 MiB read chunk so the first write completes before the bad CRC
    # at EOF raises BadZipFile during extraction.
    content = b"A" * (1024 * 1024 + 4096)
    archive = bytearray(
        _build_zip_bytes([("parts-fts5.db", content)], compression=ZIP_STORED)
    )
    # Flip a byte near the end of the stored payload (before the central directory).
    payload_offset = archive.index(b"A" * 64)
    archive[payload_offset + len(content) - 1] ^= 0xFF
    _write_chunks(tmp_path, "parts-fts5.db.zip", bytes(archive), parts=2)

    with pytest.raises(BadZipFile):
        unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert existing_db.read_bytes() == b"original-working-database"
    assert not (tmp_path / "parts-fts5.db.zip").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["parts-fts5.db"]
    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert not any(
        isinstance(ev, events_mod.UnzipExtractingCompletedEvent) for ev in posted
    )


def test_empty_archive_raises_bad_zip_and_cleans_up(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Reject empty or directory-only archives and delete the combined zip."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes([("subdir/", b"")])
    _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)

    with pytest.raises(BadZipFile, match="contains no files"):
        unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert not (tmp_path / "parts-fts5.db.zip").exists()


@pytest.mark.parametrize(
    "unsafe_name",
    ["../escape.db", "/abs.db", "sub/parts.db", r"sub\parts.db", "C:drive.db", ".."],
)
def test_rejects_unsafe_archive_member_names(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType],
    tmp_path: Path,
    unsafe_name: str,
) -> None:
    """Refuse zip members that escape or nest below the target directory."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes([(unsafe_name, b"evil")])
    _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)

    with pytest.raises(ValueError, match="safe root-level name"):
        unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert not (tmp_path / "parts-fts5.db.zip").exists()
    assert not (tmp_path.parent / "escape.db").exists()


def test_skips_leading_directory_entry(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType], tmp_path: Path
) -> None:
    """Skip leading directory entries and extract the first file member."""
    unzip_mod, _events_mod, _wx_mod = unzip_env
    archive = _build_zip_bytes(
        [("dir/", b""), ("parts-fts5.db", b"hello")], compression=ZIP_DEFLATED
    )
    _write_chunks(tmp_path, "parts-fts5.db.zip", archive, parts=1)

    unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert (tmp_path / "parts-fts5.db").read_bytes() == b"hello"
    assert not (tmp_path / "parts-fts5.db.zip").exists()


def test_zero_reported_file_size_does_not_divide_by_zero(
    unzip_env: tuple[ModuleType, ModuleType, ModuleType],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Handle a zero file_size header without raising ZeroDivisionError."""
    unzip_mod, events_mod, wx_mod = unzip_env
    _write_chunks(tmp_path, "parts-fts5.db.zip", b"placeholder", parts=1)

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
    unzip_mod.unzip_parts(object(), str(tmp_path), "parts-fts5.db.zip")

    assert (tmp_path / "parts-fts5.db").read_bytes() == b"hello"
    assert not (tmp_path / "parts-fts5.db.zip").exists()
    posted = [call.args[1] for call in wx_mod.PostEvent.call_args_list]
    assert any(
        isinstance(ev, events_mod.UnzipExtractingProgressEvent) and ev.value == 100.0
        for ev in posted
    )
