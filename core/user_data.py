"""Keep the user's settings and databases out of the way of plugin updates.

KiCad's plugin manager empties the plugin's folder on an update. It spares the
files the package lists in ``keep_on_update``, unless the update fails, and then
reports an error for each folder it could not remove because of them. What is in
``plugins/<package identifier>`` inside KiCad's settings it leaves alone, so that
is where an installed plugin keeps ``settings.json`` and ``jlcpcb/``. A copy the
plugin manager does not look after, such as a git checkout, keeps both beside
its code: nothing deletes them there, and an unfinished branch cannot damage the
installed plugin's data.

An earlier version kept them in the plugin's folder in any case. Its settings are
copied, and its databases move if a single rename does that. Where it takes more,
because of another drive, links, or a setting that leads into the folder, they
stay, and the user is told how to move them.

Nothing here imports wx or pcbnew.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, field
import errno
import filecmp
import logging
import os
from pathlib import Path, PurePath, PureWindowsPath
import re
import sqlite3
from typing import IO, Any, Optional, Union

from .file_lock import NoLocksHere, file_lock, lock_file
from .settings_defaults import SETTINGS_FILENAME, read_settings_file
from .settings_persistence import write_settings_document

PACKAGE_ID = "com.github.bouni.kicad-jlcpcb-tools"
# KiCad names the folder it installs a package in after its identifier.
_INSTALLED_FOLDER = PACKAGE_ID.replace(".", "_")
_DATABASES = "jlcpcb"
_LOCK_TIMEOUT_SECONDS = 5.0
# These record which old archives of rotations the plugin has imported.
_IMPORT_RECORDS = ("global.db", "corrections.db")
_IMPORT_KEY = re.compile("rotation:(.*):rotation", re.DOTALL)
# The name of every parts library ends so.
_PARTS_DATABASE = "parts-fts5.db"
# These settings can name something in the databases' folder.
_PATH_SETTINGS = (
    ("library", "data_path"),
    ("hooks", "pre_script"),
    ("hooks", "post_script"),
)
_OTHER_DRIVE = "KiCad's settings are on another drive"
_NOT_FINISHED = (
    "Moving the settings and databases from {plugin} to {home} is not finished. The "
    "next start tries again. If another program uses them, close it first. ({error})"
)
_STAYS = (
    "Your parts database, corrections and part preferences are still in the plugin's "
    "folder, because {reason}. They work there, but KiCad will say after every update "
    "that it couldn't delete that folder. To stop that, close all KiCad windows and "
    "move the folder\n  {old}\nto\n  {new}\n"
    "Or move it to any place outside the plugin's folder, and choose that as "
    '"Database directory" in the settings. Dragging it to another drive only copies '
    "it, so delete the old folder afterwards. Links that lead into the folder have to "
    "be made again."
)
_LEFT_OVER = (
    "The plugin does not use the folder\n  {old}\nany more, but KiCad will say after "
    "every update that it couldn't delete it. Delete it if there is nothing in it that "
    "you need. An older version of the plugin can have used it since."
)

logger = logging.getLogger(__name__)


def release_databases(held: Optional[IO[bytes]]) -> None:
    """Let the next window move the databases that ``hold_databases`` kept here."""
    if held is not None:
        # Nothing was written to it, and the window has to close in any case.
        with suppress(OSError):
            held.close()


def _real(path: Union[str, Path]) -> Path:
    """Return the file a path leads to, as the settings and the library read it."""
    return Path(os.path.realpath(os.path.expanduser(str(path).strip())))


def _can_be_in(path: Path, folder: Path) -> bool:
    """Whether a path leads to a folder or into it, however it is spelled.

    A network drive that cannot tell its files apart makes this True.
    """
    for parent in (path, *path.parents):
        with suppress(OSError):
            if parent.samefile(folder):
                return True
    return False


def _is_read_only(folder: Path) -> bool:
    """Whether nothing can be added to a folder, or moved out of it.

    Windows has no other way to tell: ``os.access`` allows it for every folder.
    """
    probe = folder / f".jlcpcb-tools-{os.getpid()}"
    try:
        probe.mkdir()
        probe.rmdir()
    except OSError as error:
        return error.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
    return False


def _paths_in(settings: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str, Path]]:
    """Yield a section, a name and a path for each of the settings that hold one."""
    for section, name in _PATH_SETTINGS:
        values = settings.get(section)
        path = values.get(name) if isinstance(values, dict) else None
        if isinstance(path, str) and path.strip():
            yield values, name, _real(path)


def _import_key(archive: Path) -> str:
    """Return the key by which the library records an old archive."""
    return f"rotation:{archive}:rotation"


def _archive(key: object) -> str:
    """Return the path of the archive that a record is about, if it is about one."""
    record = _IMPORT_KEY.fullmatch(key) if isinstance(key, str) else None
    return record[1] if record else ""


def _folders_so_far(records: Iterable[tuple[object, object]]) -> Iterator[PurePath]:
    """Yield the folders a database has been in, by its records of old archives.

    The library looks for rules in its parts database too. The source of that record
    is where it looked, and the key is where that led.
    """
    for key, source in records:
        if str(source).endswith(_PARTS_DATABASE):
            # This reads both kinds of path: the files can come from another computer.
            looked, led = (
                PureWindowsPath(path).parent for path in (source, _archive(key))
            )
            yield looked
            # Else the parts database can be a link itself, to one in any folder.
            if led.name == looked.name:
                yield led


def _way(folder: PurePath, file: PurePath) -> list[str]:
    """Return the steps from a folder to a file, on this computer or another."""
    names = [[os.path.normcase(part) for part in path.parts] for path in (folder, file)]
    shared = len(os.path.commonprefix(names))
    return [os.pardir] * (len(folder.parts) - shared) + list(file.parts[shared:])


def _is_another_file(old: str, new: Path) -> bool:
    """Whether the old file is still there, and the new one is no copy of it."""
    # Parts databases have gigabytes, and none of this name has ever had rules.
    if new.name.endswith(_PARTS_DATABASE):
        return False
    try:
        return os.path.exists(old) and os.path.exists(new) and not filecmp.cmp(old, new)
    except OSError:
        # Only files of the same size are read.
        return False


def _moved_records(
    done: dict[Any, Any], waiting: dict[Any, Any], folder: Path, arrived: bool
) -> tuple[dict[str, str], dict[str, Path]]:
    """Return the records to add to the finished imports, and new paths for others.

    An archive that moves with the database is still at the same place as seen from
    there. What is recorded for its new path already counts more than the old record.
    """
    places = list(_folders_so_far((*done.items(), *waiting.items())))
    known = {
        os.path.dirname(archive)
        for archive in map(_archive, (*done, *waiting))
        if archive.endswith(_PARTS_DATABASE)
    }
    first_look = bool(places) and str(folder) not in known
    if first_look:
        # A link can have led to the folder, and another one to the parts database.
        places += [PureWindowsPath(os.path.realpath(p.as_posix())) for p in places]
    places.insert(0, PureWindowsPath(folder))

    def moved(key: str) -> tuple[str, Path, bool]:
        """Return the old and the new path, and whether it is in the folder."""
        old = _archive(key)
        # The nearest folder counts, for one of them can be inside another.
        way = min((_way(place, PureWindowsPath(old)) for place in places), key=len)
        new = Path(os.path.normpath(folder.joinpath(*way)))
        return old, new, os.pardir not in way

    finished, unfinished, awaited = {}, {}, set()
    for key in filter(_archive, waiting):
        old, new, inside = moved(key)
        if _is_another_file(old, new):
            continue
        if _import_key(new) in done and os.path.exists(old):
            # The library reads it there. It can have found none in the new place.
            continue
        awaited.add(_import_key(new))
        # A missing one is awaited beside the database, once that is there.
        lost = inside and arrived and not os.path.exists(old)
        # The library would not find a record that names a link.
        if (os.path.isfile(new) or lost) and Path(os.path.realpath(new)) == new:
            unfinished[key] = new
    parts = folder / _PARTS_DATABASE
    if first_look and _import_key(parts) not in awaited:
        # The library does not record this folder if its parts database is a link.
        finished[_import_key(parts)] = str(parts)
    for key in filter(_archive, done):
        old, new, inside = moved(key)
        # The library also calls a missing archive finished, as it is in the old folder
        # now. That does not finish one that waits.
        if _import_key(new) in done or _import_key(new) in awaited:
            continue
        # From outside the folder it came along only if the user moved it too. After
        # the first look here, a file there can also be a new one.
        follows = inside or (first_look and os.path.exists(new))
        if follows and not _is_another_file(old, new):
            finished[_import_key(new)] = str(new)
    return finished, unfinished


def follow_moved_archives(database: Path, folder: Path) -> None:
    """Record imports of old archives by their paths with the database in ``folder``.

    By its old path, a finished import would run again and bring back rules the
    user has deleted, and an unfinished one could not finish. This can come before
    the move, for an unfinished one follows only once its archive is there. A
    finished one stays recorded by the old path too, in case nothing moves after
    all, or the user moves it back.

    Raise sqlite3.Error if the records cannot be read, OSError if not written.
    """
    folder = folder.resolve()
    with closing(sqlite3.connect(database)) as con:
        tables = {name for (name,) in con.execute("SELECT name FROM sqlite_master")}
        done, waiting = (
            dict(con.execute(f"SELECT migration_key, source FROM {table}"))
            if table in tables
            else {}
            for table in ("correction_migrations", "correction_migration_state")
        )
        arrived = database.parent.resolve() == folder
        finished, unfinished = _moved_records(done, waiting, folder, arrived)
        updates = [
            (_import_key(new), str(new), key)
            for key, new in unfinished.items()
            if _import_key(new) != key
        ]
        if not finished and not updates:
            return
        try:
            with con:
                con.executemany(
                    "INSERT OR IGNORE INTO correction_migrations VALUES (?, ?)",
                    finished.items(),
                )
                if updates:
                    con.executemany(
                        "UPDATE OR REPLACE correction_migration_state "
                        "SET migration_key=?, source=? WHERE migration_key=?",
                        updates,
                    )
                    con.execute(
                        "DELETE FROM correction_migration_state WHERE migration_key IN "
                        "(SELECT migration_key FROM correction_migrations)"
                    )
        except sqlite3.Error as error:
            raise OSError(f"cannot write to {database}: {error}") from error


@dataclass
class UserData:
    """The user's files: where they belong, and where they are until they get there.

    ``plugin`` is the folder with the plugin's code, ``home`` the one the files
    belong in. The two are the same for a copy that keeps its files beside it.
    """

    plugin: Path
    home: Path
    _error: Optional[OSError] = field(default=None, init=False, compare=False)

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

    def _folder_of(self, name: str) -> Path:
        """Return the plugin's folder only for a file that is still there."""
        waits = os.path.lexists(self.plugin / name) and not (self.home / name).exists()
        return self.plugin if waits else self.home

    @property
    def _left(self) -> list[str]:
        """What is in use in the plugin's folder. Only that needs the lock."""
        names = (SETTINGS_FILENAME, _DATABASES)
        return [name for name in names if self._folder_of(name) == self.plugin]

    @property
    def waiting(self) -> bool:
        """Whether there is something that ``move`` can do."""
        if self.home == self.plugin:
            return False
        try:
            if self.settings != self.home:
                return True
            if self._folder_of(_DATABASES) != self.home:
                return self._reason_to_stay() is None
            return self._redirected_settings() is not None
        except OSError:
            return True

    def _reason_to_stay(self) -> Optional[str]:
        """Return why it takes more than a rename to move the databases, or None.

        Links and settings that lead into the folder, or out of it, would have to
        change at the same moment. All of them work as long as it stays.
        """
        old = self.plugin / _DATABASES
        if any(path.is_symlink() for path in (old, *old.rglob("*"))):
            return "there are links in it"
        for folder in (self.home, self.plugin):
            file = folder / SETTINGS_FILENAME
            for _, name, path in _paths_in(read_settings_file(str(file)) or {}):
                # The folder itself is no choice of the user's: it is the default.
                if path != _real(old) and _can_be_in(path, old):
                    return f'"{name}" in {file} leads into it'
        above = (path for path in (self.home, *self.home.parents) if path.exists())
        home = next(above, self.plugin)
        return _OTHER_DRIVE if old.stat().st_dev != home.stat().st_dev else None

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
        self._error = None
        if self.waiting:
            try:
                with (
                    lock_file(self._lock, "another window of the plugin is using them")
                    if self._left
                    else nullcontext()
                ):
                    self._move_all()
            except OSError as error:
                self._error = error
        return self.hold_databases()

    @property
    def problem(self) -> str:
        """What the user should know about files that ``move`` left behind, or ""."""
        if self.home == self.plugin:
            return ""
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        # Another window can have finished it by now.
        error, reason = self._error if self.waiting else None, None
        # Two mounts can be of one drive, so only trying shows that.
        if error is not None and error.errno == errno.EXDEV:
            reason, error = _OTHER_DRIVE, None
        elif self.databases == old:
            try:
                reason = self._reason_to_stay()
            except OSError as caught:
                error = error or caught
        problems = []
        if error is not None:
            problems.append(
                _NOT_FINISHED.format(plugin=self.plugin, home=self.home, error=error)
            )
        both = os.path.lexists(old) and self.databases != old
        if self._uses(old):
            if reason is not None:
                problems.append(_STAYS.format(reason=reason, old=old, new=new))
        elif reason is not None or (both and _real(old) != _real(new)):
            problems.append(_LEFT_OVER.format(old=old))
        return "\n".join(problems)

    def _uses(self, old: Path) -> bool:
        """Whether something in the databases' old folder is in use."""
        settings = read_settings_file(str(self.settings / SETTINGS_FILENAME)) or {}
        paths = {name: path for _, name, path in _paths_in(settings)}
        if any(_can_be_in(path, old) for path in paths.values()):
            return True
        return self.databases == old and "data_path" not in paths

    def hold_databases(self) -> Optional[IO[bytes]]:
        """Keep other windows from moving the databases until the result is closed.

        Raise TimeoutError while another window is moving them: files opened now
        would be gone in a moment. Raise OSError if one could do that unnoticed.
        """
        if self.plugin.name != _INSTALLED_FOLDER or not self._left:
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
        except NoLocksHere:
            # Then no window can lock it to move them either.
            return None
        except OSError as error:
            if _is_read_only(self.plugin):
                # Nothing can move out of a folder that is read-only.
                return None
            message = (
                f"JLCPCB Tools cannot lock {self._lock} ({error.strerror}). Without "
                "that, another KiCad window could move the settings and databases "
                "while this one uses them. Try again. If that does not help, allow "
                "access to that file and its folder."
            )
            if self.home != self.plugin:
                # A settings file that is home already is newer than the one here.
                message += (
                    f" Or close all KiCad windows, and move {' and '.join(self._left)} "
                    f"from {self.plugin} to {self.home} yourself. Create that folder if "
                    "there is none. Dragging to another drive only copies, so delete "
                    "what is left behind."
                )
            raise OSError(message) from error

    def _move_all(self) -> None:
        """Move the files while no window uses them."""
        self.home.mkdir(parents=True, exist_ok=True)
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        # A plugin installed elsewhere can have the same home.
        with file_lock(
            self.home / (SETTINGS_FILENAME + ".lock"), timeout=_LOCK_TIMEOUT_SECONDS
        ):
            self._move_settings()
            if self.databases == old and self._reason_to_stay() is None:
                # First, so that no stop from here on can bring deleted rules back.
                self._follow_moved_archives(old, new)
                os.rename(old, new)
            self._follow_moved_archives(new, new)
            redirected = self._redirected_settings()
            if redirected is not None:
                for _, name, path in _paths_in(redirected):
                    # The user can have chosen a folder among the databases.
                    if name == "data_path" and _real(new) in path.parents:
                        self._follow_moved_archives(path, path)
                write_settings_document(self.plugin, redirected)

    def _follow_moved_archives(self, databases: Path, folder: Path) -> None:
        """Update the records in databases that are in a folder, or about to go there."""
        for database in [databases / name for name in _IMPORT_RECORDS]:
            if database.is_file():
                try:
                    follow_moved_archives(database, folder)
                except sqlite3.OperationalError as error:
                    raise OSError(f"cannot read {database}: {error}") from error
                except sqlite3.DatabaseError as error:
                    logger.warning("%s is damaged: %s", database, error)

    def _move_settings(self) -> None:
        """Copy the settings; the old file stays for an older version to read."""
        source = self.settings
        settings = read_settings_file(str(source / SETTINGS_FILENAME))
        # The loader sets a damaged file aside, and does so where it finds it.
        if settings is None:
            return
        updated = self._follow_databases(settings, "")
        if source != self.home or updated != settings:
            write_settings_document(self.home, updated)

    def _redirected_settings(self) -> Optional[dict[str, Any]]:
        """Return what the old settings file should say, or None if it does."""
        settings = read_settings_file(str(self.plugin / SETTINGS_FILENAME))
        updated = self.for_older_version(settings) if settings is not None else None
        return updated if updated != settings else None

    def for_older_version(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return settings for the old file, naming the databases' new folder.

        An older version would otherwise start over with empty databases. If it
        already has, those are in the plugin's folder and stay in its use.
        """
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        if os.path.lexists(old) or not new.is_dir():
            return settings
        return self._follow_databases(settings, str(new))

    def for_this_version(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return settings that do not lead to the databases' old folder once it is gone.

        The library would make a new one there, and that would be empty.
        """
        if os.path.lexists(self.plugin / _DATABASES):
            return settings
        return self._follow_databases(settings, "")

    def _follow_databases(
        self, settings: dict[str, Any], default: str
    ) -> dict[str, Any]:
        """Return settings that lead to the databases' new folder, not to the old one.

        ``default`` is for "Database directory", unless the user chose a folder of
        their own. Only a user who moves the old one leaves others to change.
        """
        old, new = self.plugin / _DATABASES, self.home / _DATABASES
        updated = deepcopy(settings)
        library = updated.setdefault("library", {})
        chosen = {name: path for _, name, path in _paths_in(updated)}.get("data_path")
        if isinstance(library, dict) and chosen in (None, _real(old), _real(new)):
            library["data_path"] = default
        if not os.path.lexists(old):
            for values, name, path in _paths_in(updated):
                if _real(old) in path.parents:
                    moved = new / path.relative_to(_real(old))
                    if moved.exists():
                        values[name] = str(moved)
        return updated
