"""Read and download a parts catalog without starting KiCad or a GUI worker."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
import logging
from pathlib import Path, PurePath
import shutil
import sqlite3
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, BinaryIO, Optional
from zipfile import BadZipFile, ZipFile

import requests

from .dblib import LIBRARY_CONFIGS
from .lcsc import Lcsc
from .partselector_columns import DB_FIELDS

CATALOG_URL = "https://bouni.github.io/kicad-jlcpcb-tools/"


def sqlite_file_uri(path: PurePath) -> str:
    """Keep UNC hosts in SQLite's path while retaining pathlib's escaping."""
    uri = path.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        return "file:////" + uri[len("file://") :]
    return uri


def validate_catalog(con: sqlite3.Connection, *, check_integrity: bool = True) -> None:
    """Require the searchable parts and categories tables, including selector fields."""
    if check_integrity and con.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
        raise sqlite3.DatabaseError("Parts catalog failed SQLite integrity check")
    fields = ", ".join(
        f'parts."{field}"' for field in [*DB_FIELDS, "Second Category", "Solder Joint"]
    )
    first = con.execute(f"SELECT {fields} FROM parts LIMIT 1").fetchone()
    number = str(first[0]) if first else "C1"
    phrase = '"' + number.replace('"', '""') + '"'
    found = con.execute(
        'SELECT 1 FROM parts WHERE parts MATCH ? AND "LCSC Part" = ? LIMIT 1',
        (phrase, number),
    ).fetchone()
    # Trigram indexes cannot match a search term shorter than three characters.
    if first and len(number) >= 3 and not found:
        raise sqlite3.DatabaseError("Parts catalog search index is incomplete")
    con.execute(
        'SELECT categories."First Category", categories."Second Category" '
        "FROM categories LIMIT 1"
    ).fetchone()


def part_details(con: sqlite3.Connection, part: Lcsc) -> dict[str, Any]:
    """Confirm the exact part number among the catalog's FTS5 matches."""
    cursor = con.cursor()
    cursor.row_factory = sqlite3.Row
    cursor.execute(
        """SELECT "LCSC Part" AS lcsc, "Stock" AS stock, "Library Type" AS type,
            "MFR.Part" AS part_no, "Manufacturer" AS manufacturer,
            "Description" AS description, "Package" AS package,
            "First Category" AS category, "Second Category" AS subcategory,
            "Price" AS price
            FROM parts WHERE parts MATCH ?""",
        (f'"{part}"',),
    )
    return next((dict(row) for row in cursor if Lcsc.parse(row["lcsc"]) == part), {})


@contextmanager
def open_catalog(path: Path) -> Iterator[Callable[[str], dict[str, Any]]]:
    """Use one validated, read-only catalog snapshot throughout an export."""
    uri = sqlite_file_uri(path.resolve()) + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        con.execute("BEGIN")
        validate_catalog(con)

        def lookup(code: str) -> dict[str, Any]:
            """Treat a malformed or missing number as an unlisted part."""
            part = Lcsc.parse(code)
            try:
                return part_details(con, part) if part else {}
            except (sqlite3.Error, OSError) as error:
                # The editor can continue with missing supplier data. A catalog
                # explicitly selected for a release must remain readable.
                raise RuntimeError(
                    f"Cannot read {code} from {path}: {error}"
                ) from error

        yield lookup


def catalog_file(name: str, *, stream: bool = False) -> requests.Response:
    """Request the manifest or one ZIP segment from the catalog publisher."""
    url = CATALOG_URL + name
    response = requests.get(url, allow_redirects=True, stream=stream, timeout=300)
    if response.status_code != requests.codes.ok:
        response.close()
        raise OSError(f"HTTP {response.status_code} fetching {url}")
    return response


def _protect_existing_catalog(path: Path) -> None:
    """Keep possible legacy rotation rules safe when refreshing a damaged cache."""
    try:
        path.stat()
    except FileNotFoundError:
        return
    uri = sqlite_file_uri(path.resolve()) + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as con:
            rotations = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rotation' COLLATE NOCASE"
            ).fetchone()
            if rotations and con.execute("SELECT 1 FROM rotation LIMIT 1").fetchone():
                raise ValueError(
                    f"{path} contains legacy rotation rules. Use a separate catalog directory."
                )
    except sqlite3.DatabaseError as error:
        # Python before 3.11 exposes only SQLite's message. Never treat a
        # temporary lock or an I/O failure as evidence of corruption.
        if getattr(error, "sqlite_errorname", str(error)) not in {
            "SQLITE_CORRUPT",
            "SQLITE_NOTADB",
            "database disk image is malformed",
            "file is not a database",
        }:
            raise RuntimeError(f"Cannot inspect catalog {path}: {error}") from error
        with (
            path.open("rb") as source,
            NamedTemporaryFile(
                dir=path.parent, prefix=f"{path.name}.", suffix=".damaged", delete=False
            ) as backup,
        ):
            shutil.copyfileobj(source, backup)
        logging.getLogger(__name__).warning(
            "Preserved damaged catalog %s (%s) at %s", path, error, backup.name
        )


def write_chunk(
    response: requests.Response,
    target: BinaryIO,
    progress: Optional[Callable[[float], None]] = None,  # noqa: UP045
) -> None:
    """Stream one segment to an individual file or append it to the combined ZIP."""
    size = int(response.headers.get("Content-Length", 0))
    # GitHub can gzip even a ZIP segment. Content-Length counts wire bytes,
    # whereas iter_content yields the decoded segment to write to disk.
    encoded = response.headers.get("Content-Encoding")
    written = 0
    received = 0
    for data in response.iter_content(chunk_size=65536):
        written += target.write(data)
        received = response.raw.tell() if encoded else written
        if size and progress:
            progress(100 * received / size)
    if not written or (size and received != size):
        raise OSError("Incomplete parts catalog segment")


def download_catalog(library: str, directory: Path) -> Path:
    """Publish only the requested, fully extracted and validated database."""
    config = LIBRARY_CONFIGS.get(library)
    if config is None:
        raise ValueError(f"Unknown parts library: {library}")
    destination = directory / config.name
    count = int(catalog_file(config.chunk_file_name).text)
    if count < 1:
        raise ValueError("Invalid parts catalog segment count")
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".jlcpcb-catalog-", dir=directory) as scratch:
        archive = Path(scratch) / "catalog.zip"
        staged = Path(scratch) / config.name
        with archive.open("wb") as target:
            for index in range(1, count + 1):
                with catalog_file(
                    f"{config.name}.zip.{index:03}", stream=True
                ) as response:
                    write_chunk(response, target)
        try:
            with ZipFile(archive) as source:
                if source.namelist() != [config.name]:
                    raise ValueError(
                        f"Expected only {config.name} in the catalog archive"
                    )
                with source.open(config.name) as member, staged.open("wb") as target:
                    shutil.copyfileobj(member, target)
        except BadZipFile as exc:
            raise ValueError(f"Damaged parts catalog archive: {exc}") from exc
        with open_catalog(staged):
            pass
        _protect_existing_catalog(destination)
        staged.replace(destination)
    return destination
