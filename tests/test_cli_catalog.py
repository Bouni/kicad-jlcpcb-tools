"""Verify offline CLI catalog downloads and read-only lookups with real SQLite."""

from collections.abc import Iterator
from contextlib import closing
from functools import partial
import gzip
from io import BytesIO
from pathlib import Path
import sqlite3
from types import ModuleType
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import requests
from urllib3.response import HTTPResponse

from .test_stock_download_lifecycle import seed_catalog
from .wx_harness import load_siblings


@pytest.fixture
def catalog() -> Iterator[ModuleType]:
    """Load the production catalog operations without GUI dependencies."""
    with load_siblings("_cli_catalog", ("parts_catalog",), {}) as modules:
        yield modules["parts_catalog"]


def _archive(name: str, contents: bytes) -> bytes:
    """Use the same single-member ZIP format as the catalog publisher."""
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(name, contents)
    return stream.getvalue()


def _serve(monkeypatch: pytest.MonkeyPatch, payloads: list[bytes]) -> list[str]:
    """Supply the manifest and successive segments through requests' real reader."""
    urls = []
    replies = iter(payloads)

    def get(
        url: str, *, allow_redirects: bool, stream: bool, timeout: int
    ) -> requests.Response:
        assert allow_redirects and timeout > 0
        assert stream == bool(urls)
        urls.append(url)
        data = next(replies, None)
        response = requests.Response()
        response.status_code = 503 if data is None else 200
        response.raw = BytesIO(data or b"")
        response.headers["Content-Length"] = str(len(data or b""))
        return response

    monkeypatch.setattr(requests, "get", get)
    return urls


def test_chunk_lengths_follow_http_encoding(catalog: ModuleType) -> None:
    """Requests yields decoded ZIP bytes, even if GitHub serves them with gzip."""
    payload = b"PK" + bytes(1024)
    wire = gzip.compress(payload)
    response = requests.Response()
    response.headers.update(
        {"Content-Length": str(len(wire)), "Content-Encoding": "gzip"}
    )
    response.raw = HTTPResponse(
        body=BytesIO(wire), headers=response.headers, preload_content=False
    )
    destination = BytesIO()
    catalog.write_chunk(response, destination)
    assert destination.getvalue() == payload

    response = requests.Response()
    response.headers["Content-Length"] = str(len(payload))
    response.raw = BytesIO(payload[:-1])
    with pytest.raises(OSError, match="Incomplete"):
        catalog.write_chunk(response, BytesIO())


def test_install_and_read_two_chunks(
    catalog: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Select the requested library, replace exactly one file and reopen offline."""
    path = tmp_path / "source.db"
    seed_catalog(path, lcsc="C12345")
    name = "basic-parts-fts5.db"
    archive = _archive(name, path.read_bytes())
    urls = _serve(monkeypatch, [b"2\n", archive[:137], archive[137:]])
    cache = tmp_path / "cache #1"
    cache.mkdir()
    seed_catalog(cache / name, lcsc="C99999")
    installed = catalog.download_catalog("basic-preferred", cache)
    assert installed == cache / name
    assert list(cache.iterdir()) == [installed]
    assert urls == [
        catalog.CATALOG_URL + "chunk_num_basic_parts_fts5.txt",
        catalog.CATALOG_URL + name + ".zip.001",
        catalog.CATALOG_URL + name + ".zip.002",
    ]
    with catalog.open_catalog(installed) as lookup:
        assert lookup("C99999") == {}
        assert lookup(" c12345 ")["manufacturer"] == "Test Manufacturer"
        assert lookup("C12345")["part_no"] == "TEST-1"
        assert lookup("C1234") == {}
        assert lookup("invalid") == {}
    assert installed.read_bytes() == path.read_bytes()
    with pytest.raises(RuntimeError, match="C12345") as closed:
        lookup("C12345")
    assert isinstance(closed.value.__cause__, sqlite3.ProgrammingError)


@pytest.mark.parametrize("table", ["rotation", "Rotation"])
def test_refresh_preserves_legacy_rotations(
    catalog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """An older catalog may be the only copy of the user's placement rules."""
    path = tmp_path / "current-parts-fts5.db"
    seed_catalog(path)
    replacement = _archive(path.name, path.read_bytes())
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(f"CREATE TABLE {table} (footprint, degrees)")
        con.execute("INSERT INTO rotation VALUES ('SOT-23', 90)")
    before = path.read_bytes()
    _serve(monkeypatch, [b"1", replacement])
    with pytest.raises(ValueError, match="rotation"):
        catalog.download_catalog("current-parts", tmp_path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("truncated", [True, False])
def test_refresh_repairs_damaged_cache(
    catalog: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    truncated: bool,
) -> None:
    """Retain the damaged file for recovery and publish a searchable replacement."""
    path = tmp_path / "current-parts-fts5.db"
    seed_catalog(path, lcsc="C12345")
    valid = path.read_bytes()
    damaged = valid[:512] if truncated else b"not a database"
    path.write_bytes(damaged)
    _serve(monkeypatch, [b"1", _archive(path.name, valid)])

    assert catalog.download_catalog("current-parts", tmp_path) == path
    with catalog.open_catalog(path) as lookup:
        assert lookup("C12345")["part_no"] == "TEST-1"
    (backup,) = tmp_path.glob("*.damaged")
    assert backup.read_bytes() == damaged
    assert str(path) in caplog.text and str(backup) in caplog.text


def test_failed_download_leaves_damaged_cache_alone(
    catalog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate the replacement before touching damaged data."""
    path = tmp_path / "current-parts-fts5.db"
    path.write_bytes(b"damaged")
    _serve(monkeypatch, [b"1", b"not a ZIP"])
    with pytest.raises(ValueError, match="archive"):
        catalog.download_catalog("current-parts", tmp_path)
    assert path.read_bytes() == b"damaged"
    assert list(tmp_path.iterdir()) == [path]


def test_locked_cache_is_not_treated_as_corrupt(
    catalog: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse to replace a catalog whose legacy rules are temporarily inaccessible."""
    path = tmp_path / "current-parts-fts5.db"
    seed_catalog(path)
    before = path.read_bytes()
    _serve(monkeypatch, [b"1", _archive(path.name, before)])
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0))
        with pytest.raises(RuntimeError, match="current-parts-fts5.db.*locked"):
            catalog.download_catalog("current-parts", tmp_path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("payloads", "error"),
    [
        ([b"0"], ValueError),
        ([b"1"], OSError),
        ([b"1", b"not a ZIP"], ValueError),
        ([b"1", _archive("../other.db", b"unrelated")], ValueError),
        ([b"1", _archive("current-parts-fts5.db", b"broken")], sqlite3.DatabaseError),
    ],
)
def test_failed_refresh_preserves_last_download(
    catalog: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payloads: list[bytes],
    error: type[Exception],
) -> None:
    """Even successful HTTP transfers need a valid ZIP and a searchable catalog."""
    original = tmp_path / "cache" / "current-parts-fts5.db"
    seed_catalog(original)
    before = original.read_bytes()
    _serve(monkeypatch, payloads)
    with pytest.raises(error):
        catalog.download_catalog("current-parts", original.parent)
    assert original.read_bytes() == before
    assert set(tmp_path.rglob("*")) == {original.parent, original}


def test_explicit_catalog_must_exist_and_be_searchable(
    catalog: ModuleType, tmp_path: Path
) -> None:
    """Reject a missing file and a SQLite database that lost a required table."""
    path = tmp_path / "parts.db"
    with pytest.raises(sqlite3.OperationalError), catalog.open_catalog(path):
        pytest.fail("Missing catalog was accepted")
    assert not path.exists()
    seed_catalog(path)
    with closing(sqlite3.connect(path)) as con:
        con.execute("DROP TABLE categories")
    with pytest.raises(sqlite3.DatabaseError), catalog.open_catalog(path):
        pytest.fail("Incomplete catalog was accepted")


def test_catalog_requires_a_working_search_index(
    catalog: ModuleType, tmp_path: Path
) -> None:
    """FTS5 can read a content row even when its search index is empty."""
    path = tmp_path / "parts.db"
    seed_catalog(path, lcsc="C12345")
    with closing(sqlite3.connect(path)) as con:
        con.executescript(
            """CREATE TABLE source AS SELECT * FROM parts;
            DROP TABLE parts;
            CREATE VIRTUAL TABLE parts USING fts5(
                "LCSC Part", "MFR.Part", "Package", "Library Type", "Stock",
                "Manufacturer", "Description", "Price", "First Category",
                "Second Category", "Solder Joint", content=source, tokenize="trigram"
            );"""
        )
    with (
        pytest.raises(sqlite3.DatabaseError, match="index"),
        catalog.open_catalog(path),
    ):
        pytest.fail("Catalog without a working search index was accepted")
