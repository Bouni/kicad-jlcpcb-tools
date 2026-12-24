"""Keep the user's settings and databases out of the way of plugin updates.

KiCad's plugin manager empties the plugin's folder on an update. It spares the
files the package lists in ``keep_on_update``, unless the update fails, and then
reports an error for each folder it could not remove because of them. What is in
``plugins/<package identifier>`` inside KiCad's settings it leaves alone, so that
is where an installed plugin keeps ``settings.json`` and ``jlcpcb/``. A copy the
plugin manager does not look after, such as a git checkout, keeps both beside
its code: nothing deletes them there, and an unfinished branch cannot damage the
installed plugin's data.

Nothing here imports wx or pcbnew.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Optional, Union

from .file_lock import file_lock
from .settings_defaults import SETTINGS_FILENAME, read_settings_file
from .settings_persistence import write_settings_document

PACKAGE_ID = "com.github.bouni.kicad-jlcpcb-tools"
# KiCad names the folder it installs a package in after its identifier.
_INSTALLED_FOLDER = PACKAGE_ID.replace(".", "_")
_DATABASES = "jlcpcb"
_COPY_PREFIX = _DATABASES + ".copy-"
# Only a folder with this file in it is an unfinished copy, and can be deleted.
_COPY_MARKER = ".unfinished-copy-of-jlcpcb-tools"
_LOCK_TIMEOUT_SECONDS = 5.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UserData:
    """The user's files: where they belong, and where they are until they get there.

    ``plugin`` is the folder with the plugin's code, ``home`` the one the files
    belong in. The two are the same for a copy that keeps its files beside it.
    """

    plugin: Path
    home: Path

    @classmethod
    def find(
        cls,
        plugin_path: Union[str, os.PathLike[str]],
        kicad_settings: Callable[[], str],
    ) -> UserData:
        """Return where a plugin's files belong; ask KiCad only if it installed it.

        ``kicad_settings`` returns KiCad's settings folder, or "" if it has none
        to give, which leaves the files in the plugin's folder.
        """
        plugin = Path(plugin_path)
        settings = kicad_settings() if plugin.name == _INSTALLED_FOLDER else ""
        home = Path(settings) / "plugins" / PACKAGE_ID if settings else plugin
        return cls(plugin, home)

    @property
    def settings(self) -> Path:
        """The folder to load and save ``settings.json`` in."""
        return self._folder_of(SETTINGS_FILENAME)

    @property
    def databases(self) -> Path:
        """The folder for the databases, unless the user chose another."""
        return self._folder_of(_DATABASES) / _DATABASES

    @property
    def waiting(self) -> bool:
        """Whether there is something left to do for ``move``."""
        if any(
            self._folder_of(name) != self.home
            for name in (SETTINGS_FILENAME, _DATABASES)
        ):
            return True
        try:
            return self._outdated_old_settings() is not None
        except OSError:
            return True

    def _folder_of(self, name: str) -> Path:
        """Return the plugin's folder only for a file that has yet to move.

        That includes a link to a drive that is not there at the moment.
        """
        waits = os.path.lexists(self.plugin / name) and not (self.home / name).exists()
        return self.plugin if waits else self.home

    def move(self) -> None:
        """Move the files home. What cannot move stays in use where it is.

        The next start tries again. Raise TimeoutError while another KiCad is
        moving them: files opened now would be gone, or old, in a moment.
        """
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            with file_lock(
                self.home / (SETTINGS_FILENAME + ".lock"),
                timeout=_LOCK_TIMEOUT_SECONDS,
                timeout_message=(
                    "Another KiCad window is moving the settings and databases of "
                    "JLCPCB Tools. Try again in a minute."
                ),
            ):
                self._move_settings()
                self._move_databases()
                self._update_old_settings()
        except TimeoutError:
            raise
        except OSError as error:
            logger.warning(
                "Could not move everything from %s to %s: %s",
                self.plugin,
                self.home,
                error,
            )

    def _move_settings(self) -> None:
        """Copy the settings; the old file stays for an older version to read."""
        if (self.home / SETTINGS_FILENAME).exists():
            return
        settings = read_settings_file(str(self.plugin / SETTINGS_FILENAME))
        # The loader sets a damaged file aside, and does so where it finds it.
        if settings is not None:
            self._set_default_folder(settings, "")
            write_settings_document(self.home, settings)

    def _move_databases(self) -> None:
        """Move the databases, leaving no folder for KiCad to complain about."""
        source, target = self.plugin / _DATABASES, self.home / _DATABASES
        if not source.is_dir() or target.exists():
            return
        try:
            if source.is_symlink():
                # The user's link. A relative one would lead nowhere from here.
                os.symlink(source.resolve(), target, target_is_directory=True)
                source.unlink()
            else:
                self._free_links(source)
                os.rename(source, target)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            self._copy_databases(source, target)

    @staticmethod
    def _links_in(folder: Path) -> list[Path]:
        """Return the links in a folder, at any depth."""
        return [path for path in folder.rglob("*") if path.is_symlink()]

    def _free_links(self, folder: Path) -> None:
        """Make the links in a folder lead to the same files after it has moved.

        That takes a full path to a file elsewhere, and a relative one to a file
        that moves along. Where no link can be made, as for most users of
        Windows, raise OSError and leave the old one: the folder cannot move.
        """
        inside = Path(os.path.realpath(folder))
        for link in self._links_in(folder):
            file = Path(os.path.realpath(link))
            moves_along = inside in (file, *file.parents)
            if os.path.isabs(os.readlink(link)) != moves_along:
                continue
            leads_to = str(file)
            if moves_along:
                leads_to = os.path.relpath(file, os.path.realpath(link.parent))
            with tempfile.TemporaryDirectory(dir=link.parent) as made:
                new = os.path.join(made, link.name)
                os.symlink(leads_to, new, target_is_directory=file.is_dir())
                os.replace(new, link)

    def _copy_databases(self, source: Path, target: Path) -> None:
        """Move the databases to another drive, using the copy once it is whole.

        Any other folder here can be one the user chose for databases. So each
        folder this makes has a new name, and only those are deleted.
        """
        for leftover in target.parent.glob(_COPY_PREFIX + "*"):
            if (leftover / _COPY_MARKER).is_file():
                shutil.rmtree(leftover, ignore_errors=True)
        copying = Path(tempfile.mkdtemp(prefix=_COPY_PREFIX, dir=target.parent))
        copy = copying / _DATABASES
        try:
            (copying / _COPY_MARKER).touch()
            for link in self._links_in(source)[:1]:
                # If this is not allowed, find out before copying gigabytes.
                os.symlink(os.readlink(link), copying / "link")
            # A link stays one: the user shares or backs up the file it leads to.
            shutil.copytree(source, copy, symlinks=True)
            os.rename(copy, target)
            try:
                # An update does not spare this name, so KiCad clears what is left.
                old = tempfile.mkdtemp(prefix=_DATABASES + ".old-", dir=source.parent)
                try:
                    os.rename(source, os.path.join(old, _DATABASES))
                except OSError:
                    os.rmdir(old)
                    raise
            except OSError:
                # Still open somewhere. Drop the copy, so that the next start retries.
                os.rename(target, copy)
                raise
        finally:
            shutil.rmtree(copying, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)

    def _update_old_settings(self) -> None:
        """Tell an older version, which reads the old file, about the new folder."""
        settings = self._outdated_old_settings()
        if settings is not None:
            write_settings_document(self.plugin, settings)

    def _outdated_old_settings(self) -> Optional[dict[str, Any]]:
        """Return what the old settings file should say, or None if it does.

        An older version would otherwise start over with empty databases. If it
        already has, those are in the plugin's folder and stay in its use.
        """
        target = self.home / _DATABASES
        if os.path.lexists(self.plugin / _DATABASES) or not target.is_dir():
            return None
        settings = read_settings_file(str(self.plugin / SETTINGS_FILENAME))
        updated = deepcopy(settings)
        if updated is not None:
            self._set_default_folder(updated, str(target))
        return updated if updated != settings else None

    def _set_default_folder(self, settings: dict[str, Any], value: str) -> None:
        """Set "Database directory", unless the user chose a folder of their own."""
        library = settings.setdefault("library", {})
        if not isinstance(library, dict):
            return
        chosen = library.get("data_path")
        if isinstance(chosen, str) and chosen.strip():
            own = (self.plugin / _DATABASES, self.home / _DATABASES)
            folder = Path(os.path.expanduser(chosen.strip())).resolve()
            if folder not in [path.resolve() for path in own]:
                return
        library["data_path"] = value
