"""Safety utilities for KiCad schematic operations.

Provides lockfile detection, automatic project schematic resolution,
hierarchical sheet discovery, atomic file write/backup operations, and
zipped backups of a project's schematics.
"""

from collections.abc import Callable, Collection, Iterator
import contextlib
import errno
import glob
import json
import logging
import os
import re
import shutil
import stat
from typing import IO, Any, Optional
import uuid
import zipfile

logger = logging.getLogger(__name__)

# A KiCad full-line comment, or a bracket, quoted string or atom.
_SEXPR_TOKEN_RX = re.compile(
    r'(?P<comment>^[ \t\0]*\#[^\r\n]*)|\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+',
    re.MULTILINE,
)

# KiCad writes "Sheetfile" and still reads the older "Sheet file".
_SHEET_FILE_PROPERTIES = ("sheetfile", "sheet file")

# Folder inside a project's jlcpcb folder that holds pre-write backups
SCHEMATIC_BACKUP_DIR = "schematic-backups"


class SchematicLockedError(RuntimeError):
    """Raised when KiCad has a lock on schematics that are about to be written.

    `locks` holds every locked schematic path with its lockfile contents.
    """

    def __init__(self, locks: list[tuple[str, dict[str, Any]]]) -> None:
        self.locks = locks
        described = [
            (
                os.path.basename(path),
                f"{info.get('username') or 'unknown user'}@"
                f"{info.get('hostname') or 'unknown host'}",
                get_schematic_lock_path(path),
            )
            for path, info in locks
        ]
        if len(described) == 1:
            name, owner, lock_path = described[0]
            message = (
                f"Schematic file '{name}' is locked by {owner}. It is open in the "
                "Schematic Editor, or KiCad quit without removing its lock file:\n"
                f"{lock_path}"
            )
        else:
            message = (
                f"{len(described)} schematic files are locked. Each is open in a "
                "Schematic Editor, or KiCad quit without removing its lock file:\n"
                + "\n".join(
                    f"'{name}' by {owner}: {lock_path}"
                    for name, owner, lock_path in described
                )
            )
        super().__init__(message)


def get_schematic_lock_path(schematic_path: str) -> str:
    """Return the expected lockfile path for a schematic file.

    KiCad creates '~<basename>.lck' alongside the open file.
    """
    directory = os.path.dirname(os.path.abspath(schematic_path))
    basename = os.path.basename(schematic_path)
    return os.path.join(directory, f"~{basename}.lck")


def check_schematic_lock(
    schematic_path: str,
) -> Optional[dict[str, Any]]:  # noqa: UP045
    """Check if a schematic file is currently locked by KiCad / eeschema.

    KiCad 7.0.6 through 10 mark an open schematic with a lockfile holding only
    the owner's username and hostname. KiCad keeps no OS lock on that file and
    records no process ID, so a lockfile left behind by a crash cannot be told
    apart from a live session; any lockfile counts as a lock. KiCad 7.0.0 to
    7.0.5 kept their locks in KiCad's own lock directory, which this does not
    check.

    Args:
        schematic_path: Path to the .kicad_sch file.

    Returns:
        A dict containing lock info (e.g. {'username': '...', 'hostname': '...'})
        if locked, or None if no lockfile exists.

    """
    lock_path = get_schematic_lock_path(schematic_path)
    if not os.path.exists(lock_path):
        return None

    try:
        with open(lock_path, encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
            return {"raw": str(data)}
    except (ValueError, OSError) as exc:
        logger.warning(
            "Lockfile '%s' exists but could not be parsed as JSON: %s",
            lock_path,
            exc,
        )
        return {"raw": "active_lock", "error": str(exc)}


def _lock_location(schematic_path: str) -> str:
    """Return the lockfile path of a schematic with its directory resolved.

    Two names for one directory hold one lock file; two names for one
    schematic in different directories, such as a symlink and its target,
    hold two.
    """
    directory, name = os.path.split(get_schematic_lock_path(schematic_path))
    return os.path.join(os.path.realpath(directory), name)


def assert_schematics_not_locked(
    schematic_paths: list[str],
    approved: Collection[str] = (),
) -> None:
    """Verify that none of the given schematics are locked.

    Args:
        schematic_paths: Schematics that are about to be written.
        approved: Paths reported by an earlier SchematicLockedError whose
            locks the user has chosen to write past. Each approves the lock
            file beside that path only: a lock beside another name of the
            same schematic, or one taken since, is still reported.

    Raises:
        SchematicLockedError: Naming every schematic with an unapproved lock.

    """
    approved_locks = {_lock_location(p) for p in approved}
    locks = []
    checked: set[str] = set()
    for path in schematic_paths:
        # KiCad names the lock after the path it opened, so a schematic reached
        # through a symlink may be locked beside the link or beside its target.
        for candidate in dict.fromkeys((path, os.path.realpath(path))):
            location = _lock_location(candidate)
            if location in checked or location in approved_locks:
                continue
            checked.add(location)
            lock_info = check_schematic_lock(candidate)
            if lock_info is not None:
                locks.append((candidate, lock_info))
    if locks:
        raise SchematicLockedError(locks)


def matching_project_names(
    manager: Any, project_path: str, board_project: object
) -> list[str]:
    """Return the names of the project files in the folder that KiCad has loaded as `board_project`.

    SWIG exposes a PROJECT only as an opaque handle, so the project of the
    open board is found by comparing that handle with the one the settings
    manager holds for each .kicad_pro in the folder.
    """
    return [
        os.path.splitext(os.path.basename(path))[0]
        for path in sorted(glob.glob(os.path.join(project_path, "*.kicad_pro")))
        if manager.GetProject(path) == board_project
    ]


def authenticated_project_name(
    pcbnew: Any, project_path: Optional[str]
) -> Optional[str]:
    """Return the name of the project KiCad has loaded for the open board.

    Pcbnew normally loads the project named after the board, but a board
    saved under another name belongs to the project that loaded it, and
    KiCad opens and locks that project's schematic. None when the API is
    not there, the board has no project, or the folder holds more than one
    matching project file; callers then fall back to the board's name.
    """
    get_manager = getattr(pcbnew, "GetSettingsManager", None)
    get_board = getattr(pcbnew, "GetBoard", None)
    if get_manager is None or get_board is None or not project_path:
        return None
    get_project = getattr(get_board(), "GetProject", None)
    board_project = get_project() if get_project is not None else None
    if board_project is None:
        return None
    names = matching_project_names(get_manager(), project_path, board_project)
    return names[0] if len(names) == 1 else None


def _project_name_for(
    board_filename: Optional[str], project_name: Optional[str]
) -> str:
    """Return the project's name, or the board's when the project is not known."""
    if project_name:
        return project_name
    return os.path.splitext(os.path.basename(board_filename or ""))[0]


def resolve_project_schematics(
    project_path: Optional[str],
    board_filename: Optional[str],
    project_name: Optional[str] = None,
) -> list[str]:
    """Return the top-level schematics of the board's KiCad project.

    The project is `project_name` when the caller could identify it (see
    authenticated_project_name), otherwise the one named after the board,
    which is what pcbnew loads. KiCad 10 lists the project's top-level
    sheets in its .kicad_pro, and eeschema loads every one of them: a
    listed file that is missing is replaced by `<project>.kicad_sch` when
    that exists, or else skipped. Projects without the list have one root,
    named after the project. Any other schematic in the directory may
    belong to a different board, so it is left for the user to choose.

    Args:
        project_path: Directory containing the KiCad project.
        board_filename: Filename or full path of the PCB file (e.g. 'board.kicad_pcb').
        project_name: Name of the loaded project, when known.

    Returns:
        Absolute paths of the existing top-level schematics, in project
        order; empty if none is found.

    """
    if not project_path or not os.path.isdir(project_path):
        return []
    project_name = _project_name_for(board_filename, project_name)
    if not project_name:
        return []

    default_root = f"{project_name}.kicad_sch"
    try:
        with open(
            os.path.join(project_path, f"{project_name}.kicad_pro"), encoding="utf-8"
        ) as f:
            listed = json.load(f)["schematic"]["top_level_sheets"]
    except (OSError, ValueError, KeyError, TypeError):
        listed = []
    file_names = [
        sheet["filename"]
        for sheet in (listed if isinstance(listed, list) else [])
        if isinstance(sheet, dict) and isinstance(sheet.get("filename"), str)
    ]

    roots: list[str] = []
    for file_name in file_names or [default_root]:
        path = os.path.join(project_path, file_name)
        if not os.path.isfile(path):
            path = os.path.join(project_path, default_root)
        if not os.path.isfile(path):
            if file_names:
                logger.warning(
                    "Top-level sheet '%s' listed in %s.kicad_pro does not exist",
                    file_name,
                    project_name,
                )
            continue
        path = os.path.abspath(path)
        if path not in roots:
            roots.append(path)
    return roots


def project_schematic_path(
    project_path: Optional[str],
    board_filename: Optional[str],
    project_name: Optional[str] = None,
) -> Optional[str]:
    """Return the path of the schematic KiCad opens with the board's project.

    The project manager always opens `<project>.kicad_sch`, and eeschema
    locks that file, whether or not it is listed as a top-level sheet and
    whether or not it exists yet. Its lock therefore has to be checked
    before any sheet of the project is written. The project is
    `project_name` when known, otherwise the one named after the board.
    """
    project_name = _project_name_for(board_filename, project_name)
    if not project_path or not project_name:
        return None
    return os.path.normpath(os.path.join(project_path, f"{project_name}.kicad_sch"))


def assert_schematics_writable(schematic_paths: list[str]) -> None:
    """Refuse, as KiCad does, to write a schematic that cannot be saved.

    KiCad will not save a read-only schematic, so exporting to one would
    leave a file KiCad cannot update. The file itself must be writable and
    so must its folder, where the new contents are written.

    Raises:
        PermissionError: Naming the first schematic that cannot be written.

    """
    for path in schematic_paths:
        name = os.path.basename(path)
        target = os.path.realpath(path)
        if os.path.exists(target) and not os.access(target, os.W_OK):
            raise PermissionError(f"Schematic file '{name}' is read-only: {target}")
        folder = os.path.dirname(target)
        if not os.access(folder, os.W_OK):
            raise PermissionError(
                f"The folder of '{name}' does not allow writing: {folder}"
            )


def _sheet_file_names(content: str) -> list[str]:
    """Return the file names of the hierarchical sheets placed in a schematic.

    Only the Sheetfile property of a `(sheet ...)` form names a sheet file;
    a symbol can carry a custom property with the same name.
    """
    # The head atom and the quoted arguments of each list still open
    heads: list[Optional[str]] = []  # noqa: UP045
    strings: list[list[str]] = []
    names: list[str] = []
    for match in _SEXPR_TOKEN_RX.finditer(content):
        if match.group("comment") is not None:
            continue
        token = match.group()
        if token == "(":
            heads.append(None)
            strings.append([])
        elif token == ")":
            if not heads:
                continue
            head = heads.pop()
            args = strings.pop()
            if (
                head == "property"
                and heads[-1:] == ["sheet"]
                and len(args) >= 2
                and args[0].lower() in _SHEET_FILE_PROPERTIES
            ):
                names.append(args[1])
        elif heads and heads[-1] is None:
            heads[-1] = token
        elif heads and heads[-1] == "property" and token.startswith('"'):
            strings[-1].append(re.sub(r"\\(.)", r"\1", token[1:-1]))
    return names


def collect_schematic_hierarchy(root_sch_path: str) -> list[str]:
    """Recursively collect all schematic files in a project hierarchy.

    Sheet file paths are resolved against the directory of the schematic
    that references them, as KiCad does. Symlinks are kept rather than
    resolved: KiCad names its lock file after the path it opened and looks
    for sub-sheets beside it, so a schematic opened through a link is locked
    beside the link, and its sub-sheets live beside the link. One file
    reached under two paths is walked under each, since a sub-sheet named
    with `..` can lead somewhere else from each of them.

    Args:
        root_sch_path: Absolute path to the root .kicad_sch file.

    Returns:
        List of absolute, normalized paths to all discovered schematic
        files as they are reached, ordered depth-first starting with the
        root. Two paths may name one file.

    Raises:
        FileNotFoundError: If a referenced sheet file does not exist, so an
            export can stop before it writes any sheet.
        ValueError: If a sheet is not UTF-8 text or not a KiCad schematic.
        OSError: If a schematic in the hierarchy cannot be read.

    """
    discovered: list[str] = []
    visited: set[str] = set()
    # A sheet reached again under the same real file and real directory
    # while it is still being walked is taken as a loop, through a sheet
    # that uses an ancestor or through a directory link to a parent.
    ancestors: set[tuple[str, str]] = set()

    def _traverse(current_path: str) -> None:
        opened = os.path.normpath(os.path.abspath(current_path))
        base_dir = os.path.dirname(opened)
        real = (os.path.realpath(base_dir), os.path.realpath(opened))
        if opened in visited or real in ancestors:
            return
        visited.add(opened)
        discovered.append(opened)

        # KiCad writes UTF-8 and cannot load anything else; refusing such a
        # file here keeps the export from writing any sheet before failing.
        try:
            with open(opened, encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Sheet file '{os.path.basename(opened)}' is not UTF-8 text: "
                f"{exc.reason} at byte {exc.start}"
            ) from exc
        if not content.lstrip("\ufeff \t\r\n").startswith("(kicad_sch"):
            raise ValueError(
                f"Sheet file '{os.path.basename(opened)}' is not a KiCad schematic: "
                f"{opened}"
            )

        ancestors.add(real)
        for name in _sheet_file_names(content):
            sheet_subpath = name.strip()
            if not sheet_subpath:
                continue
            child_path = os.path.normpath(os.path.join(base_dir, sheet_subpath))
            if not os.path.isfile(child_path):
                raise FileNotFoundError(
                    f"Sheet file '{sheet_subpath}' used in "
                    f"'{os.path.basename(opened)}' does not exist: {child_path}"
                )
            _traverse(child_path)
        ancestors.discard(real)

    _traverse(root_sch_path)
    return discovered


def _copy_mode_and_times(source: str, target: str) -> None:
    """Copy permission bits and access/modification times, but not file flags.

    shutil.copystat also copies flags such as macOS's immutable flag, which
    would leave a temporary file that can be neither renamed nor removed.
    """
    shutil.copymode(source, target)
    source_stat = os.stat(source)
    os.utime(target, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))


def _temporary_path(path: str) -> str:
    """Return a fresh name, beside path, for the file that will replace it."""
    directory, name = os.path.split(path)
    return os.path.join(directory, f".{name}.{uuid.uuid4().hex}.tmp")


@contextlib.contextmanager
def _replacing(
    path: str,
    metadata_source: str,
    copy_metadata: Callable[[str, str], object] = shutil.copymode,
    **open_args: Any,
) -> Iterator[IO[Any]]:
    """Yield a file whose contents replace `path` once the block completes.

    The file is written beside `path` (so the final rename stays on one
    filesystem), synced, given `metadata_source`'s permissions (or whatever
    `copy_metadata` copies) when that file exists, and then renamed over
    `path`. If anything but the metadata copy fails, `path` is untouched.

    The metadata copy is best effort: a failure is logged and the file still
    replaces `path`, because its contents are what must not be lost and a
    filesystem that refuses permission or time changes should not block an
    export that never needed them.

    It is created with mode 0o666 so the kernel applies the umask:
    tempfile.mkstemp would force 0o600, and reading the umask with os.umask
    changes it for the whole process while worker threads may create files.
    """
    temp_path = _temporary_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(temp_path, flags, 0o666)
    try:
        with os.fdopen(fd, **open_args) as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(metadata_source):
            try:
                copy_metadata(metadata_source, temp_path)
            except OSError as exc:
                logger.warning(
                    "Could not copy file metadata from '%s' to '%s': %s",
                    metadata_source,
                    path,
                    exc,
                )
        os.replace(temp_path, path)
    except BaseException:
        # A read-only mode copied onto the file would block its removal on Windows.
        with contextlib.suppress(OSError):
            os.chmod(temp_path, stat.S_IREAD | stat.S_IWRITE)
        with contextlib.suppress(OSError):
            os.remove(temp_path)
        raise


def atomic_write_schematic(
    path: str,
    content: str,
    backup_root: Optional[str] = None,  # noqa: UP045
) -> None:
    """Atomically write content to a schematic file, safely creating a backup.

    Args:
        path: Path to the target schematic file. A symlink is followed, as
            KiCad follows it when it saves: the file it points to is
            replaced and the link is kept.
        content: The text content to write, with its line endings preserved.
        backup_root: Project folder whose backup folder holds the backup,
            or None or empty to keep it beside the schematic.

    An existing target is first copied to its backup, and is not replaced
    unless that backup is complete. Without backup_root the backup is
    `<path>_old`, beside the file itself rather than a link to it; with
    one it is at schematic_backup_path(path, backup_root).

    Raises:
        OSError: If backing up, writing or replacing fails.

    """
    abs_path = os.path.realpath(path)

    # 1. Back up the existing file; an earlier backup stays until this one is whole
    if os.path.exists(abs_path):
        with open(abs_path, "rb") as original:
            previous = original.read()
        if not backup_root:
            backup_path = f"{abs_path}_old"
        else:
            backup_path = schematic_backup_path(abs_path, backup_root)
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
        # The backup also keeps the original's modification time
        with _replacing(
            backup_path, abs_path, _copy_mode_and_times, mode="wb"
        ) as backup:
            backup.write(previous)

    # 2. Write the new content beside the target and rename it into place
    with _replacing(abs_path, abs_path, mode="w", encoding="utf-8", newline="") as f:
        f.write(content)


def _path_parts(path: str) -> list[str]:
    """Split a path at this platform's own separators only.

    A backslash is an ordinary character in a POSIX file name, so it does
    not split a name there.
    """
    separators = "".join(re.escape(sep) for sep in (os.sep, os.altsep) if sep)
    return [part for part in re.split(f"[{separators}]", path) if part]


def _backup_member_name(path: str, project_path: str) -> str:
    """Name a sheet inside a backup by its place in the project.

    A sheet outside the project folder, such as one shared through `..`,
    goes under `outside-project/` with its absolute path, so no member name
    climbs out of the folder the backup is extracted into. A backup is read
    on any platform, so a backslash within a file name is written as
    `%5C` rather than left for an extractor to take as a separator.
    """
    try:
        parts = _path_parts(os.path.relpath(path, project_path))
    except ValueError:  # Another drive on Windows
        parts = [os.pardir]
    if parts[:1] == [os.pardir]:
        drive, tail = os.path.splitdrive(os.path.abspath(path))
        parts = [
            "outside-project",
            *_path_parts(drive.replace(":", "")),
            *_path_parts(tail),
        ]
    return "/".join(part.replace("\\", "%5C") for part in parts)


def schematic_backup_path(path: str, project_path: str) -> str:
    """Return where the plugin backs up a schematic before writing it.

    Backups live under `<project_path>/jlcpcb/schematic-backups`, named by
    where the file really lives (links resolved) relative to the project,
    with `_old` appended so KiCad does not list them as schematics. A file
    outside the project goes under `outside-project/`, as in a zip backup.
    """
    member = _backup_member_name(os.path.realpath(path), os.path.realpath(project_path))
    return (
        os.path.join(project_path, "jlcpcb", SCHEMATIC_BACKUP_DIR, *member.split("/"))
        + "_old"
    )


def _ignores_case(folder: str) -> bool:
    """Tell whether folder's filesystem treats names that differ in case as one."""
    swapped = os.path.join(os.path.dirname(folder), os.path.basename(folder).swapcase())
    try:
        return swapped != folder and os.path.samefile(folder, swapped)
    except OSError:
        return False


def _backup_destination(backup: str) -> str:
    """Return where a backup lands once links in its folders are followed.

    The file itself is not followed: the write replaces a link there.
    """
    folder, name = os.path.split(backup)
    return os.path.normcase(os.path.join(os.path.realpath(folder), name))


def assert_distinct_schematic_backups(paths: list[str], project_path: str) -> None:
    """Refuse two different sheets whose backups would collide.

    An in-project copy of `outside-project/<path>` maps to the same backup
    as the outside sheet at `<path>`, so a save of either would replace the
    other's recovery copy. A sheet in a folder named after another sheet's
    backup, such as `power.kicad_sch_old/child.kicad_sch` beside
    `power.kicad_sch`, has its backup in a folder at the other's backup
    name: the other's write cannot replace that folder, and a link there
    it would replace, cutting the first sheet off from its backup.

    Run it over every sheet of the hierarchy, those left unchanged
    included, since their backups must survive the save. Aliases of one
    file, through links or letter case, are one sheet. Backups are compared
    where they would really land: links in the backup folders are followed,
    and letter case is ignored when the backup folder's filesystem ignores
    it.

    Raises:
        ValueError: Naming the two sheets and the backup they would share,
            or the backup that would replace another's backup folder.

    """
    backups = os.path.join(project_path, "jlcpcb", SCHEMATIC_BACKUP_DIR)
    fold_case = _ignores_case(backups)

    def landing(backup: str) -> str:
        destination = _backup_destination(backup)
        return destination.lower() if fold_case else destination

    owners: dict[str, tuple[str, object]] = {}
    folders: dict[str, str] = {}
    for path in paths:
        named = schematic_backup_path(path, project_path)
        backup = landing(named)
        folder = os.path.dirname(named)
        while len(folder) > len(backups):
            folders.setdefault(landing(folder), path)
            folder = os.path.dirname(folder)
        file_stat = os.stat(path)
        identity: object = (
            (file_stat.st_dev, file_stat.st_ino)
            if file_stat.st_ino
            else os.path.normcase(os.path.realpath(path))
        )
        owner = owners.setdefault(backup, (path, identity))
        if owner[1] != identity:
            raise ValueError(
                f"Sheets '{owner[0]}' and '{path}' would be backed up to the "
                f"same file '{schematic_backup_path(path, project_path)}'"
            )
    for backup, (path, _identity) in owners.items():
        if backup in folders:
            raise ValueError(
                f"Sheet '{path}' would be backed up to "
                f"'{schematic_backup_path(path, project_path)}', the folder that "
                f"holds the backup of '{folders[backup]}'"
            )


def prepare_schematic_backups(paths: list[str], project_path: str) -> None:
    """Create the backup folders of the schematics about to be written.

    Run before the first write, as the output folders are made before any
    output, so a backup folder that cannot be made or written stops the
    export before any sheet changes.

    Each backup's temporary file is also created and removed under the name
    the write will use, so a name or path too long for the filesystem fails
    here rather than after other sheets have changed.

    Once every folder exists, a backup whose name is taken by a folder,
    which the write cannot replace, fails too. A link there is accepted:
    the write replaces the link, not what it points to.

    Raises:
        OSError: If a backup folder cannot be created, or naming the first
            schematic whose temporary backup file cannot be created.
        IsADirectoryError: Naming the first schematic whose backup would
            replace a folder.
        PermissionError: Naming the first schematic whose backup folder
            does not allow writing.

    """
    backups = []
    for path in paths:
        backup = schematic_backup_path(os.path.realpath(path), project_path)
        backups.append((path, backup))
        folder = os.path.dirname(backup)
        os.makedirs(folder, exist_ok=True)
        if not os.access(folder, os.W_OK):
            raise PermissionError(
                f"The backup folder of '{os.path.basename(path)}' does not allow "
                f"writing: {folder}"
            )
        probe = _temporary_path(backup)
        try:
            os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
        except OSError as error:
            raise OSError(
                error.errno,
                f"The backup of '{os.path.basename(path)}' cannot be written: "
                f"{error.strerror}",
                probe,
            ) from error
        os.remove(probe)
    for path, backup in backups:
        if os.path.isdir(backup) and not os.path.islink(backup):
            raise IsADirectoryError(
                errno.EISDIR,
                f"The backup of '{os.path.basename(path)}' would replace the folder",
                backup,
            )


def backup_schematics(
    project_path: str,
    board_filename: str,
    zip_name: str,
    *,
    project_name: Optional[str] = None,  # noqa: UP045
    approved_locks: Collection[str] = (),
) -> Optional[str]:  # noqa: UP045
    """Zip every schematic sheet of the board's project into its jlcpcb folder.

    The sheets are each top-level schematic of the project, as
    resolve_project_schematics finds them, and every sheet below it. They
    are stored under their paths relative to the project folder. As
    before an export, nothing is read into the backup while KiCad has a
    lock on any sheet, or on the project's own schematic, other than
    approved_locks: a file open in the Schematic Editor may lack its
    unsaved edits.

    The zip is written beside its final name and renamed into place, so a
    backup is either complete or absent. A backup that already exists when
    this is called is not replaced, which lets a caller keep a one-time
    backup under a fixed name. The check is not atomic: another process
    that creates the same name meanwhile has its file replaced.

    Args:
        project_path: Directory containing the KiCad project.
        board_filename: Filename or full path of the PCB file.
        zip_name: File name of the backup, ending in `.zip`, to create
            directly inside `<project_path>/jlcpcb`. Separators, drive
            and stream colons, and control characters are refused.
        project_name: Name of the loaded project, when known.
        approved_locks: Paths reported by an earlier SchematicLockedError
            whose locks the user has chosen to back up past.

    Returns:
        The path of the new backup, or None when the project has no
        schematic to back up.

    Raises:
        ValueError: If zip_name is not a plain file name ending in `.zip`,
            a sheet is not a KiCad schematic, or two sheets would be stored
            under one name.
        FileExistsError: If a backup named zip_name already exists.
        SchematicLockedError: Naming every schematic with an unapproved lock.
        OSError: If a sheet cannot be read or the backup cannot be written.

    """
    if not re.fullmatch(r"[^\\/:\x00-\x1f\x7f]+\.zip", zip_name, re.IGNORECASE):
        raise ValueError(f"Backup name {zip_name!r} is not a plain .zip file name")
    zip_path = os.path.join(project_path, "jlcpcb", zip_name)
    if os.path.lexists(zip_path):
        raise FileExistsError(f"Schematic backup already exists: {zip_path}")

    roots = resolve_project_schematics(project_path, board_filename, project_name)
    if not roots:
        return None
    sheets = list(
        dict.fromkeys(
            sheet for root in roots for sheet in collect_schematic_hierarchy(root)
        )
    )
    members: dict[str, str] = {}
    for sheet in sheets:
        name = _backup_member_name(sheet, project_path)
        if name in members:
            # An extractor would keep only one of the two
            raise ValueError(
                f"Sheets '{members[name]}' and '{sheet}' would be backed up "
                f"under the same name '{name}'"
            )
        members[name] = sheet
    lock_paths = list(sheets)
    own_schematic = project_schematic_path(project_path, board_filename, project_name)
    if own_schematic and own_schematic not in lock_paths:
        lock_paths.append(own_schematic)
    assert_schematics_not_locked(lock_paths, approved_locks)

    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    with (
        _replacing(zip_path, zip_path, mode="wb") as f,
        zipfile.ZipFile(
            f, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False
        ) as archive,
    ):
        for name, sheet in members.items():
            archive.write(sheet, name)
    return zip_path
