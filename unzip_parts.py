#!/bin/env python3
"""Module for unziping and merging split db zip file."""

from __future__ import annotations

from collections.abc import Callable, Sequence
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


def unzip_parts(
    parent,
    chunk_paths: Sequence[str | os.PathLike[str]],
    destination_path: str | os.PathLike[str],
    validate_candidate: Callable[[str], bool] | None = None,
) -> None:
    """Combine ordered chunk files, validate the extracted catalog, and swap it in."""
    logger = logging.getLogger(__name__)
    destination = os.fspath(destination_path)
    expected_name = os.path.basename(destination)
    chunks = [os.fspath(chunk) for chunk in chunk_paths]
    if not chunks:
        raise FileNotFoundError(f"No archive chunks provided for '{expected_name}'")

    logger.debug("Combine zip chunks")
    wx.PostEvent(parent, UnzipCombiningStartedEvent())
    target_dir = os.path.dirname(os.path.abspath(destination))

    with tempfile.TemporaryDirectory(
        dir=target_dir, prefix=f".{expected_name}."
    ) as staging_dir:
        db_zip_file = os.path.join(staging_dir, f"{expected_name}.zip")
        with open(db_zip_file, "wb") as db:
            for i, split_path in enumerate(chunks, 1):
                with open(split_path, "rb") as split_file:
                    while file_data := split_file.read(1024 * 1024):
                        db.write(file_data)

                os.unlink(split_path)
                progress = 100 / len(chunks) * i
                wx.PostEvent(parent, UnzipCombiningProgressEvent(value=progress))

        staged_path = os.path.join(staging_dir, expected_name)
        with ZipFile(db_zip_file, "r") as zf:
            logger.debug("Extract zip file")
            wx.PostEvent(parent, UnzipExtractingStartedEvent())
            file_members = [info for info in zf.infolist() if not info.is_dir()]
            if len(file_members) != 1:
                raise BadZipFile(
                    f"Expected 1 file in zip archive, found {len(file_members)}"
                )
            file_info = file_members[0]
            if file_info.filename != expected_name:
                raise BadZipFile(
                    f"Expected archive member {expected_name!r}, "
                    f"got {file_info.filename!r}"
                )
            file_size = file_info.file_size
            with (
                zf.open(file_info) as source,
                open(staged_path, "wb") as target,
            ):
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    target.write(chunk)
                    progress = (
                        min(100.0, target.tell() / file_size * 100)
                        if file_size > 0
                        else 100.0
                    )
                    wx.PostEvent(parent, UnzipExtractingProgressEvent(value=progress))

        if validate_candidate is not None and not validate_candidate(staged_path):
            raise ValueError(f"Extracted database failed validation: {expected_name}")

        os.replace(staged_path, destination)

    wx.PostEvent(parent, UnzipExtractingCompletedEvent())
