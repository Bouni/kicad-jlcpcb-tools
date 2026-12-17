#!/bin/env python3
"""Module for unziping and merging split db zip file."""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from zipfile import BadZipFile, ZipFile

import wx  # pylint: disable=import-error

from .events import (
    UnzipCombiningProgressEvent,
    UnzipCombiningStartedEvent,
    UnzipExtractingCompletedEvent,
    UnzipExtractingProgressEvent,
    UnzipExtractingStartedEvent,
)


def _split_chunk_files(path, zipfile: str) -> list[str]:
    """Return numerically ordered chunk filenames matching ``<zipfile>.<digits>``."""
    prefix = f"{zipfile}."
    chunks = []
    for name in os.listdir(path):
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :]
        if not (suffix.isascii() and suffix.isdigit()):
            continue
        if not os.path.isfile(os.path.join(path, name)):
            continue
        chunks.append((int(suffix), name))
    chunks.sort()
    return [name for _index, name in chunks]


def _validated_member_name(filename: str) -> str:
    """Require a plain root-level archive member filename."""
    if (
        not filename
        or filename in {".", ".."}
        or any(character in filename for character in "/\\:")
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
    ):
        raise ValueError(
            f"Archive member must have a safe root-level name: {filename!r}"
        )
    return filename


def unzip_parts(parent, path, zipfile: str) -> None:
    """Unzip and merge split zip file."""
    logger = logging.getLogger(__name__)
    split_files = _split_chunk_files(path, zipfile)
    if not split_files:
        raise FileNotFoundError(
            f"No split archive chunks found for '{zipfile}' in '{path}'"
        )

    logger.debug("Combine zip chunks")
    wx.PostEvent(parent, UnzipCombiningStartedEvent())
    db_zip_file = os.path.join(path, zipfile)

    try:
        with open(db_zip_file, "wb") as db:
            for i, split_file_name in enumerate(split_files, 1):
                split_path = os.path.join(path, split_file_name)
                with open(split_path, "rb") as split_file:
                    while file_data := split_file.read(1024 * 1024):
                        db.write(file_data)

                os.unlink(split_path)
                progress = 100 / len(split_files) * i
                wx.PostEvent(parent, UnzipCombiningProgressEvent(value=progress))

        with ZipFile(db_zip_file, "r") as zf:
            logger.debug("Extract zip file")
            wx.PostEvent(parent, UnzipExtractingStartedEvent())
            file_members = [info for info in zf.infolist() if not info.is_dir()]
            if not file_members:
                raise BadZipFile("Zip archive contains no files")
            file_info = file_members[0]
            member_name = _validated_member_name(file_info.filename)
            target_path = os.path.join(path, member_name)
            file_size = file_info.file_size

            temp_path = ""
            try:
                with (
                    zf.open(file_info) as source,
                    tempfile.NamedTemporaryFile(
                        mode="wb",
                        dir=path,
                        prefix=f".{member_name}.",
                        suffix=".tmp",
                        delete=False,
                    ) as target,
                ):
                    temp_path = target.name
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        target.write(chunk)
                        progress = (
                            min(100.0, target.tell() / file_size * 100)
                            if file_size > 0
                            else 100.0
                        )
                        wx.PostEvent(
                            parent, UnzipExtractingProgressEvent(value=progress)
                        )
                os.replace(temp_path, target_path)
                temp_path = ""
            finally:
                if temp_path:
                    with contextlib.suppress(OSError):
                        os.unlink(temp_path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(db_zip_file)

    wx.PostEvent(parent, UnzipExtractingCompletedEvent())
