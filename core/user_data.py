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
from contextlib import closing, suppress
from copy import deepcopy
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import tempfile
from typing import IO, Any, Optional, Union

from .file_lock import file_lock, lock_file
from .settings_defaults import SETTINGS_FILENAME, read_settings_file
from .settings_persistence import write_settings_document

PACKAGE_ID = "com.github.bouni.kicad-jlcpcb-tools"
# KiCad names the folder it installs a package in after its identifier.
_INSTALLED_FOLDER = PACKAGE_ID.replace(".", "_")
_DATABASES = "jlcpcb"
_COPY_PREFIX = _DATABASES + ".copy-"
# A folder of the prefix above can be deleted only with this file in it. With the
# file in the old and the new databases, the new ones are a copy not in use yet.
_COPY_MARKER = ".unfinished-copy-of-jlcpcb-tools"
_LOCK_TIMEOUT_SECONDS = 5.0
# These record which old archives of rotations the plugin has imported.
_IMPORT_RECORDS = ("global.db", "corrections.db")
_IMPORT_KEY = re.compile("rotation:(.*):rotation", re.DOTALL)
# These settings can name something in the databases' folder.
_DATABASE_DIRECTORY = ("library", "data_path")
_PATH_SETTINGS = (
    _DATABASE_DIRECTORY,
    ("hooks", "pre_script"),
    ("hooks", "post_script"),
)

logger = logging.getLogger(__name__)


def release_databases(held: Optional[IO[bytes]]) -> None:
    """Let the next window move the databases that ``hold_databases`` kept here."""
    if held is not None:
        # The user can have deleted the folder in the meantime.
        with suppress(OSError):
            held.close()


def _end_of_databases(parts: tuple[str, ...]) -> Optional[int]:
    """Return how many parts of a path lead to the databases of an installed plugin.

    None if it does not lead there. This knows the folder before and after the move.
    """
    for end in range(2, len(parts) + 1):
        plugin, databases = parts[end - 2 : end]
        if plugin in (_INSTALLED_FOLDER, PACKAGE_ID) and databases == _DATABASES:
            return end
    return None


def _new_place(path: str, folder: Path) -> Optional[Path]:
    """Return where a file in the databases' old folder is once they are in another.

    None for a file that is there already, and unless the old one is an installed
    plugin's. Only then does the path itself say which part of it was the folder.
    """
    if folder in Path(path).parents:
        return None
    # This reads both kinds of path: the files can come from another computer.
    parts = PureWindowsPath(path).parts
    end = _end_of_databases(parts)
    return folder.joinpath(*parts[end:]) if end else None


def follow_moved_archives(database: Path, folder: Path) -> None:
    """Record imports of old archives by the paths in the databases' new folder.

    By its old path, a finished import would run again and bring back rules the
    user has deleted, and an unfinished one could not finish. This can come before
    the move, for an unfinished one follows only once its archive is there. A
    finished one stays recorded by the old path too, in case nothing moves after
    all, or the user moves it back.

    ``folder`` can also be one inside the databases' folder, which moves with it.
    Raise sqlite3.Error if the records cannot be read, OSError if not written.
    """
    folder = Path(*folder.parts[: _end_of_databases(folder.parts)]).resolve()

    def new_record(key: object) -> Optional[tuple[str, str]]:
        """Return the key and the path of an archive in the new folder."""
        record = _IMPORT_KEY.fullmatch(key) if isinstance(key, str) else None
        path = _new_place(record[1], folder) if record else None
        return (f"rotation:{path}:rotation", str(path)) if path else None

    with closing(sqlite3.connect(database)) as con:
        tables = {name for (name,) in con.execute("SELECT name FROM sqlite_master")}
        done, waiting = (
            [key for (key,) in con.execute(f"SELECT migration_key FROM {table}")]
            if table in tables
            else []
            for table in ("correction_migrations", "correction_migration_state")
        )
        finished = {record for key in done if (record := new_record(key))}
        finished = {record for record in finished if record[0] not in done}
        unfinished = [
            (*record, key)
            for key in waiting
            if (record := new_record(key)) and os.path.exists(record[1])
        ]
        if not finished and not unfinished:
            return
        try:
            with con:
                con.executemany(
                    "INSERT OR IGNORE INTO correction_migrations VALUES (?, ?)",
                    finished,
                )
                if waiting:
                    con.executemany(
                        "UPDATE OR REPLACE correction_migration_state "
                        "SET migration_key=?, source=? WHERE migration_key=?",
                        unfinished,
                    )
                    # Finished in one of the folders is finished.
                    con.execute(
                        "DELETE FROM correction_migration_state WHERE migration_key IN "
                        "(SELECT migration_key FROM correction_migrations)"
                    )
        except sqlite3.Error as error:
            raise OSError(f"cannot write to {database}: {error}") from error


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
        if self.home == self.plugin:
            return False
        if self._is_marked(self.home) or any(
            self._folder_of(name) != self.home
            for name in (SETTINGS_FILENAME, _DATABASES)
        ):
            return True
        try:
            return any(
                self._outdated_settings(folder) is not None
                for folder in (self.home, self.plugin)
            )
        except OSError:
            return True

    def _folder_of(self, name: str) -> Path:
        """Return the plugin's folder only for a file that has yet to move.

        That includes a link to a drive that is not there at the moment.
        """
        moved = (self.home / name).exists() and not (
            name == _DATABASES and self._cut_off
        )
        waits = os.path.lexists(self.plugin / name) and not moved
        return self.plugin if waits else self.home

    @staticmethod
    def _is_marked(folder: Path) -> bool:
        """Whether the databases in a folder are part of an unfinished copy."""
        return (folder / _DATABASES / _COPY_MARKER).exists()

    @property
    def _cut_off(self) -> bool:
        """Whether a move ended between its copy and the removal of the original."""
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        return (
            self._is_marked(self.plugin)
            and self._is_marked(self.home)
            # The user can have made one a link to the other since. And another
            # window can finish the move at any time, so this must not fail then.
            and os.path.realpath(old) != os.path.realpath(new)
        )

    @property
    def _lock(self) -> Path:
        """The file that says whether a window uses the databases, or moves them.

        Every window of this plugin finds it, even if KiCad does not tell it where
        the databases belong. An update clears the plugin's folder, so it is beside
        it. KiCad takes no notice of it there.
        """
        return self.plugin.with_name(f".{self.plugin.name}.lock")

    def move(self) -> Optional[IO[bytes]]:
        """Move the files home. What cannot move stays in use where it is.

        The next start tries again. Return what ``hold_databases`` does, to keep
        until the window closes. No other window moves anything until then: this
        one could not read its databases any more.
        """
        if self.waiting:
            try:
                with lock_file(
                    self._lock, "another window of the plugin is using them"
                ):
                    self._move_all()
            except OSError as error:
                logger.warning(
                    "Could not move everything from %s to %s: %s",
                    self.plugin,
                    self.home,
                    error,
                )
        return self.hold_databases()

    def hold_databases(self) -> Optional[IO[bytes]]:
        """Keep other windows from moving the databases until the result is closed.

        Raise TimeoutError while another window is moving them: files opened now
        would be gone, or old, in a moment.
        """
        moves = self.home == self.plugin or self.waiting
        if self.plugin.name != _INSTALLED_FOLDER or not moves:
            return None
        try:
            return lock_file(
                self._lock,
                "Another KiCad window is moving the settings and databases of JLCPCB "
                "Tools. Try again in a minute.",
                shared=True,
                timeout=_LOCK_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise
        except OSError:
            # Then no window can lock it to move them either.
            return None

    def _move_all(self) -> None:
        """Move the files while no window uses them."""
        self.home.mkdir(parents=True, exist_ok=True)
        # A plugin installed elsewhere can have the same home.
        with file_lock(
            self.home / (SETTINGS_FILENAME + ".lock"), timeout=_LOCK_TIMEOUT_SECONDS
        ):
            self._move_settings()
            self._move_databases()
            self._follow_moved_archives(self.home / _DATABASES)
            self._update_settings()

    def _follow_moved_archives(self, databases: Path) -> None:
        """Update the records in databases that are home, or about to go there."""
        settings = read_settings_file(str(self.home / SETTINGS_FILENAME)) or {}
        chosen = self._place_in_old_folder(settings, *_DATABASE_DIRECTORY)
        folders = {databases, databases / (chosen or "")}
        for database in [
            folder / name for folder in folders for name in _IMPORT_RECORDS
        ]:
            if database.is_file():
                try:
                    follow_moved_archives(database, self.home / _DATABASES)
                except sqlite3.OperationalError as error:
                    raise OSError(f"cannot read {database}: {error}") from error
                except sqlite3.DatabaseError as error:
                    logger.warning("%s is damaged: %s", database, error)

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
        for leftover in self.home.glob(_COPY_PREFIX + "*"):
            if (leftover / _COPY_MARKER).is_file():
                self._discard_copy(leftover)
        if self._cut_off:
            # Only the old folder has been in use since, by an older version.
            unused = self._new_copy_folder()
            os.rename(target, unused / _DATABASES)
            self._discard_copy(unused)
        elif self._is_marked(self.home):
            (target / _COPY_MARKER).unlink()
        if not source.is_dir() or target.exists():
            return
        if self._is_marked(self.plugin):
            # An earlier copy was cut off before it was whole.
            (source / _COPY_MARKER).unlink()
        try:
            if source.is_symlink():
                # The user's link. A relative one would lead nowhere from here.
                os.symlink(source.resolve(), target, target_is_directory=True)
                source.unlink()
            else:
                # First, so that no stop from here on can bring deleted rules back.
                self._follow_moved_archives(source)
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
            path = Path(os.readlink(link))
            if os.path.isabs(path):
                # It can enter the folder and leave it again, through another link.
                way = [Path(os.path.realpath(part)) for part in (path, *path.parents)]
                lasts = not any(inside in (part, *part.parents) for part in way)
            else:
                lasts = ".." not in path.parts
            if lasts:
                continue
            file = Path(os.path.realpath(link))
            leads_to = str(file)
            if inside in (file, *file.parents):
                leads_to = os.path.relpath(file, os.path.realpath(link.parent))
            with tempfile.TemporaryDirectory(dir=link.parent) as made:
                new = os.path.join(made, link.name)
                os.symlink(leads_to, new, target_is_directory=file.is_dir())
                os.replace(new, link)

    def _new_copy_folder(self) -> Path:
        """Make a folder for an unfinished copy.

        Any folder that is here already can be one the user chose for databases.
        So this has a new name, and only a folder made here is ever deleted.
        """
        folder = Path(tempfile.mkdtemp(prefix=_COPY_PREFIX, dir=self.home))
        (folder / _COPY_MARKER).touch()
        return folder

    @staticmethod
    def _discard_copy(folder: Path) -> None:
        """Delete an unfinished copy, and what marks it as one only at the end."""
        shutil.rmtree(folder / _DATABASES, ignore_errors=True)
        if not (folder / _DATABASES).exists():
            shutil.rmtree(folder, ignore_errors=True)

    def _copy_databases(self, source: Path, target: Path) -> None:
        """Move the databases to another drive, using the copy once it is whole."""
        copying = self._new_copy_folder()
        copy = copying / _DATABASES
        try:
            for link in self._links_in(source)[:1]:
                # If this is not allowed, find out before copying gigabytes.
                os.symlink(os.readlink(link), copying / "link")
            (source / _COPY_MARKER).touch()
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
            if self._is_marked(self.plugin) and not self._is_marked(self.home):
                (source / _COPY_MARKER).unlink()
            self._discard_copy(copying)
        (target / _COPY_MARKER).unlink()
        shutil.rmtree(old, ignore_errors=True)

    def _update_settings(self) -> None:
        """Name the new folder in the settings, also in those of an older version."""
        for folder in (self.home, self.plugin):
            settings = self._outdated_settings(folder)
            if settings is not None:
                write_settings_document(folder, settings)

    def _outdated_settings(self, folder: Path) -> Optional[dict[str, Any]]:
        """Return what a folder's settings file should say, or None if it does."""
        settings = read_settings_file(str(folder / SETTINGS_FILENAME))
        if settings is None:
            return None
        if folder == self.home:
            updated = self._follow_databases(settings)
        else:
            updated = self.for_older_version(settings)
        return updated if updated != settings else None

    def for_older_version(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return settings for the old file, naming the databases' new folder.

        An older version would otherwise start over with empty databases. If it
        already has, those are in the plugin's folder and stay in its use.
        """
        updated = self._follow_databases(settings)
        if self._databases_have_moved:
            self._set_default_folder(updated, str(self.home / _DATABASES))
        return updated

    @property
    def _databases_have_moved(self) -> bool:
        """Whether the new folder is the only one."""
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        return not os.path.lexists(old) and new.is_dir()

    def _follow_databases(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return settings without paths into the old folder, once that has moved."""
        updated = deepcopy(settings)
        if self._databases_have_moved:
            for section, name in _PATH_SETTINGS:
                place = self._place_in_old_folder(settings, section, name)
                if place is not None:
                    updated[section][name] = str(self.home / _DATABASES / place)
        return updated

    def _place_in_old_folder(
        self, settings: dict[str, Any], section: str, name: str
    ) -> Optional[Path]:
        """Return the way from the databases' old folder to what a setting names.

        None if that is not in there.
        """
        values = settings.get(section)
        path = values.get(name) if isinstance(values, dict) else None
        if not isinstance(path, str) or not path.strip():
            return None
        file = Path(os.path.realpath(os.path.expanduser(path.strip())))
        old = os.path.realpath(self.plugin / _DATABASES)
        return file.relative_to(old) if Path(old) in (file, *file.parents) else None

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
