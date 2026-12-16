"""Unit tests for schematic_safety module."""

import errno
import json
import os
from pathlib import Path
import re
import socket
import stat
import types
import zipfile

import pytest

import schematic_safety
from schematic_safety import (
    SchematicLockedError,
    assert_distinct_schematic_backups,
    assert_schematics_not_locked,
    assert_schematics_writable,
    atomic_write_schematic,
    authenticated_project_name,
    backup_schematics,
    check_schematic_lock,
    collect_schematic_hierarchy,
    get_schematic_lock_path,
    prepare_schematic_backups,
    project_schematic_path,
    resolve_project_schematics,
    schematic_backup_path,
)


def test_lock_path_format() -> None:
    """Verify lock file path convention matches KiCad '~<basename>.lck'."""
    path = "/path/to/project/main.kicad_sch"
    expected = "/path/to/project/~main.kicad_sch.lck"
    assert get_schematic_lock_path(path) == expected


def test_check_schematic_lock_no_file(tmp_path: Path) -> None:
    """When no lockfile exists, check_schematic_lock returns None."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("(kicad_sch)\n", encoding="utf-8")
    assert check_schematic_lock(str(sch)) is None


@pytest.mark.parametrize(
    "hostname",
    [socket.gethostname(), socket.gethostname().split(".")[0], "other-machine"],
    ids=["this-host", "this-host-short-name", "other-host"],
)
def test_kicad_lockfile_counts_as_locked(tmp_path: Path, hostname: str) -> None:
    """KiCad's lockfile blocks export whichever host wrote it.

    KiCad writes only the owner's username and hostname (wx drops everything
    after the first dot of the hostname), holds no OS lock on the file and
    records no process ID, so nothing shows that its session has ended.
    """
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("(kicad_sch)\n", encoding="utf-8")
    record = {"hostname": hostname, "username": "alice"}
    (tmp_path / "~test.kicad_sch.lck").write_text(
        json.dumps(record, separators=(",", ":")), encoding="utf-8"
    )

    assert check_schematic_lock(str(sch)) == record
    with pytest.raises(
        SchematicLockedError, match=f"locked by alice@{re.escape(hostname)}"
    ):
        assert_schematics_not_locked([str(sch)])


def test_unreadable_lockfile_counts_as_locked(tmp_path: Path) -> None:
    """A lockfile that is not KiCad's JSON still blocks export."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("(kicad_sch)\n", encoding="utf-8")
    (tmp_path / "~test.kicad_sch.lck").write_bytes(b"\xff\xfe not json")

    assert check_schematic_lock(str(sch)) is not None
    with pytest.raises(SchematicLockedError, match="unknown user@unknown host"):
        assert_schematics_not_locked([str(sch)])


def test_lock_error_names_the_lockfile(tmp_path: Path) -> None:
    """The error names the lockfile, which a crash may have left behind."""
    sch = tmp_path / "test.kicad_sch"
    error = SchematicLockedError([(str(sch), {"username": "alice", "hostname": "mac"})])

    assert "locked by alice@mac" in str(error)
    assert str(error).endswith(str(tmp_path / "~test.kicad_sch.lck"))


def _lock(sch: Path, username: str) -> None:
    """Write the lockfile KiCad writes for an open schematic."""
    (sch.parent / f"~{sch.name}.lck").write_text(
        json.dumps({"hostname": "mac", "username": username}), encoding="utf-8"
    )


def test_every_locked_schematic_is_reported(tmp_path: Path) -> None:
    """One error names every locked schematic, not just the first."""
    first, free, second = (tmp_path / f"{n}.kicad_sch" for n in ("a", "b", "c"))
    _lock(first, "alice")
    _lock(second, "bob")

    with pytest.raises(SchematicLockedError) as raised:
        assert_schematics_not_locked([str(first), str(free), str(second)])

    assert [path for path, _info in raised.value.locks] == [str(first), str(second)]
    message = str(raised.value)
    assert message.startswith("2 schematic files are locked.")
    assert f"'a.kicad_sch' by alice@mac: {tmp_path / '~a.kicad_sch.lck'}" in message
    assert f"'c.kicad_sch' by bob@mac: {tmp_path / '~c.kicad_sch.lck'}" in message


def test_approved_locks_are_not_reported_again(tmp_path: Path) -> None:
    """Only locks the user has not already approved are reported."""
    first, second = (str(tmp_path / f"{n}.kicad_sch") for n in ("a", "b"))
    _lock(tmp_path / "a.kicad_sch", "alice")
    _lock(tmp_path / "b.kicad_sch", "bob")

    with pytest.raises(SchematicLockedError) as raised:
        assert_schematics_not_locked([first, second], approved=[first])
    assert [path for path, _info in raised.value.locks] == [second]

    assert_schematics_not_locked([first, second], approved=[first, second])


def _project(tmp_path: Path, name: str, *top_level_sheets: str) -> None:
    """Write a KiCad 10 project file listing the given top-level sheets."""
    sheets = [
        {"filename": file_name, "name": Path(file_name).stem, "uuid": f"uuid-{index}"}
        for index, file_name in enumerate(top_level_sheets)
    ]
    (tmp_path / f"{name}.kicad_pro").write_text(
        json.dumps(
            {
                "meta": {"filename": f"{name}.kicad_pro"},
                "schematic": {"top_level_sheets": sheets},
            }
        ),
        encoding="utf-8",
    )


def _schematics(tmp_path: Path, *names: str) -> list[str]:
    """Create empty schematics and return their absolute paths."""
    paths = []
    for name in names:
        (tmp_path / name).write_text("(kicad_sch)\n", encoding="utf-8")
        paths.append(str(tmp_path / name))
    return paths


def test_resolve_project_schematics_without_a_sheet_list(tmp_path: Path) -> None:
    """A project without a top-level sheet list has <board_stem>.kicad_sch as root."""
    assert resolve_project_schematics(str(tmp_path), "my_project.kicad_pcb") == []

    expected = _schematics(tmp_path, "my_project.kicad_sch")
    assert resolve_project_schematics(str(tmp_path), "my_project.kicad_pcb") == expected

    _project(tmp_path, "my_project")  # KiCad 7 to 9 files have no list
    assert resolve_project_schematics(str(tmp_path), "my_project.kicad_pcb") == expected


def test_resolve_project_schematics_ignores_another_boards_schematic(
    tmp_path: Path,
) -> None:
    """A lone schematic named for another board is not taken as this board's."""
    _schematics(tmp_path, "board_a.kicad_sch")

    assert resolve_project_schematics(str(tmp_path), "board_b.kicad_pcb") == []


def test_resolve_project_schematics_reads_every_top_level_sheet(tmp_path: Path) -> None:
    """Every top-level sheet the KiCad 10 project lists is a root, in its order."""
    expected = _schematics(tmp_path, "board.kicad_sch", "power.kicad_sch")
    _project(tmp_path, "board", "board.kicad_sch", "power.kicad_sch")

    assert resolve_project_schematics(str(tmp_path), "board.kicad_pcb") == expected


def test_resolve_project_schematics_follows_the_project_not_the_file_name(
    tmp_path: Path,
) -> None:
    """The project's listed root wins over an unlisted <board_stem>.kicad_sch."""
    listed, _orphan = _schematics(tmp_path, "main.kicad_sch", "board.kicad_sch")
    _project(tmp_path, "board", "main.kicad_sch")

    assert resolve_project_schematics(str(tmp_path), "board.kicad_pcb") == [listed]


def test_resolve_project_schematics_handles_missing_sheets_like_kicad(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A missing listed sheet becomes <project>.kicad_sch if that exists, else is skipped."""
    (root,) = _schematics(tmp_path, "board.kicad_sch")
    _project(tmp_path, "board", "template.kicad_sch")
    assert resolve_project_schematics(str(tmp_path), "board.kicad_pcb") == [root]

    (tmp_path / "board.kicad_sch").unlink()
    (power,) = _schematics(tmp_path, "power.kicad_sch")
    _project(tmp_path, "board", "gone.kicad_sch", "power.kicad_sch")
    assert resolve_project_schematics(str(tmp_path), "board.kicad_pcb") == [power]
    assert (
        "Top-level sheet 'gone.kicad_sch' listed in board.kicad_pro does not exist"
        in (caplog.messages)
    )


def test_resolve_project_schematics_survives_a_damaged_project_file(
    tmp_path: Path,
) -> None:
    """An unreadable project file falls back to <board_stem>.kicad_sch."""
    expected = _schematics(tmp_path, "board.kicad_sch")
    (tmp_path / "board.kicad_pro").write_text("{not json", encoding="utf-8")

    assert resolve_project_schematics(str(tmp_path), "board.kicad_pcb") == expected


def test_collect_schematic_hierarchy(tmp_path: Path) -> None:
    """Recursively collects all subsheets referenced via Sheetfile."""
    root = tmp_path / "root.kicad_sch"
    sub1 = tmp_path / "sub1.kicad_sch"
    sub2 = tmp_path / "sub2.kicad_sch"

    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "sub1.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    sub1.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "sub2.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    sub2.write_text("(kicad_sch)\n", encoding="utf-8")

    hierarchy = collect_schematic_hierarchy(str(root))
    assert hierarchy == [
        str(root),
        str(sub1),
        str(sub2),
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_write_schematic(tmp_path: Path) -> None:
    """Creates backup file and atomically replaces destination, preserving mode."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")
    sch.chmod(0o640)
    os.utime(sch, (1_000_000_000, 1_000_000_000))

    atomic_write_schematic(str(sch), "new content\n")

    assert sch.read_text(encoding="utf-8") == "new content\n"
    backup = tmp_path / "test.kicad_sch_old"
    assert backup.read_text(encoding="utf-8") == "original content\n"
    assert stat.S_IMODE(sch.stat().st_mode) == 0o640
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640
    assert backup.stat().st_mtime == 1_000_000_000
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "test.kicad_sch",
        "test.kicad_sch_old",
    ]


def test_atomic_write_schematic_backs_up_into_the_project_jlcpcb_folder(
    tmp_path: Path,
) -> None:
    """With a project folder the backup mirrors the sheet's place under jlcpcb."""
    project = tmp_path / "project"
    sheets = project / "sheets"
    sheets.mkdir(parents=True)
    root = project / "board.kicad_sch"
    child = sheets / "power.kicad_sch"
    shared = tmp_path / "shared.kicad_sch"
    for path in (root, child, shared):
        path.write_text(f"original {path.name}\n", encoding="utf-8")

    for path in (root, child, shared):
        atomic_write_schematic(str(path), "new content\n", str(project))

    backups = project / "jlcpcb" / "schematic-backups"
    assert schematic_backup_path(str(root), str(project)) == str(
        backups / "board.kicad_sch_old"
    )
    assert (backups / "board.kicad_sch_old").read_text(encoding="utf-8") == (
        "original board.kicad_sch\n"
    )
    assert (backups / "sheets" / "power.kicad_sch_old").read_text(
        encoding="utf-8"
    ) == "original power.kicad_sch\n"
    outside = Path(schematic_backup_path(str(shared), str(project)))
    assert outside.is_relative_to(backups / "outside-project")
    assert outside.read_text(encoding="utf-8") == "original shared.kicad_sch\n"
    assert not list(tmp_path.glob("*_old"))
    assert sorted(p.name for p in project.iterdir()) == [
        "board.kicad_sch",
        "jlcpcb",
        "sheets",
    ]
    assert sorted(p.name for p in sheets.iterdir()) == ["power.kicad_sch"]


def test_atomic_write_schematic_without_a_project_keeps_the_backup_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty project folder never sends the backup to the working directory."""
    sheet = tmp_path / "sheets" / "board.kicad_sch"
    sheet.parent.mkdir()
    sheet.write_text("original\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    atomic_write_schematic(str(sheet), "new content\n", "")

    assert (sheet.parent / "board.kicad_sch_old").read_text(encoding="utf-8") == (
        "original\n"
    )
    assert not (tmp_path / "jlcpcb").exists()


def test_metadata_copy_failure_is_logged_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A filesystem refusing chmod leaves the new contents in place and says so."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")

    def refuse_chmod(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse_chmod)
    atomic_write_schematic(str(sch), "new content\n")

    assert sch.read_text(encoding="utf-8") == "new content\n"
    backup = tmp_path / "test.kicad_sch_old"
    assert backup.read_text(encoding="utf-8") == "original content\n"
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 2
    assert f"to '{backup}'" in warned[0]
    assert f"to '{sch}'" in warned[1]
    assert all("Operation not permitted" in message for message in warned)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "test.kicad_sch",
        "test.kicad_sch_old",
    ]


@pytest.mark.skipif(
    not hasattr(os, "chflags") or not hasattr(stat, "UF_IMMUTABLE"),
    reason="BSD file flags",
)
def test_locked_file_leaves_no_temporary_files(tmp_path: Path) -> None:
    """A schematic locked in Finder fails to write and leaves nothing behind."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")
    os.chflags(sch, stat.UF_IMMUTABLE)
    try:
        with pytest.raises(PermissionError):
            atomic_write_schematic(str(sch), "new content\n")
        leftovers = [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    finally:
        for path in tmp_path.iterdir():
            os.chflags(path, 0)

    assert leftovers == []
    assert sch.read_text(encoding="utf-8") == "original content\n"


def test_failed_replace_removes_a_read_only_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup still removes a temp file that took the schematic's read-only mode.

    Windows refuses to replace a read-only target or to delete a read-only
    file; both are simulated here.
    """
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")
    sch.chmod(0o444)

    def refuse_replace(_source: str, _target: str) -> None:
        raise PermissionError(errno.EACCES, "Access is denied")

    remove = os.remove

    def windows_remove(path: str) -> None:
        if not os.access(path, os.W_OK):
            raise PermissionError(errno.EACCES, "Access is denied", path)
        remove(path)

    monkeypatch.setattr(os, "replace", refuse_replace)
    monkeypatch.setattr(os, "remove", windows_remove)
    try:
        with pytest.raises(PermissionError):
            atomic_write_schematic(str(sch), "new content\n")
    finally:
        sch.chmod(0o644)

    assert [p.name for p in tmp_path.iterdir()] == ["test.kicad_sch"]


def test_failed_backup_leaves_schematic_unchanged(tmp_path: Path) -> None:
    """The schematic is not replaced when its backup cannot be written."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")
    # A backup file cannot be renamed over a directory.
    (tmp_path / "test.kicad_sch_old").mkdir()

    with pytest.raises(OSError):
        atomic_write_schematic(str(sch), "new content\n")

    assert sch.read_text(encoding="utf-8") == "original content\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "test.kicad_sch",
        "test.kicad_sch_old",
    ]


def test_interrupted_backup_keeps_the_previous_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup that fails part-way leaves the earlier backup and the schematic."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("original content\n", encoding="utf-8")
    backup = tmp_path / "test.kicad_sch_old"
    backup.write_text("previous backup\n", encoding="utf-8")

    def disk_full(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", disk_full)
    with pytest.raises(OSError, match="No space left on device"):
        atomic_write_schematic(str(sch), "new content\n")

    assert backup.read_text(encoding="utf-8") == "previous backup\n"
    assert sch.read_text(encoding="utf-8") == "original content\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "test.kicad_sch",
        "test.kicad_sch_old",
    ]


def test_collect_schematic_hierarchy_cyclic(tmp_path: Path) -> None:
    """Cyclic subsheet references terminate safely and deduplicate."""
    root = tmp_path / "root.kicad_sch"
    sub = tmp_path / "sub.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "sub.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    sub.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "root.kicad_sch"))\n)\n',
        encoding="utf-8",
    )

    hierarchy = collect_schematic_hierarchy(str(root))
    assert hierarchy == [str(root), str(sub.resolve())]


def test_collect_schematic_hierarchy_missing_file(tmp_path: Path) -> None:
    """A reference to a missing subsheet stops the walk and names the sheet."""
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "nonexistent.kicad_sch"))\n)\n',
        encoding="utf-8",
    )

    with pytest.raises(
        FileNotFoundError,
        match="Sheet file 'nonexistent.kicad_sch' used in 'root.kicad_sch'",
    ):
        collect_schematic_hierarchy(str(root))


def test_collect_schematic_hierarchy_ignores_symbol_sheetfile_fields(
    tmp_path: Path,
) -> None:
    """A symbol's custom Sheetfile property does not name a sheet."""
    root = tmp_path / "root.kicad_sch"
    sub = tmp_path / "sub.kicad_sch"
    root.write_text(
        "(kicad_sch\n"
        '  (symbol (lib_id "Device:R") (property "Sheetfile" "notes.kicad_sch"))\n'
        '  (sheet (property "Sheetname" "Sub") (property "Sheetfile" "sub.kicad_sch"))\n'
        ")\n",
        encoding="utf-8",
    )
    sub.write_text("(kicad_sch)\n", encoding="utf-8")

    assert collect_schematic_hierarchy(str(root)) == [
        str(root),
        str(sub),
    ]


def test_collect_schematic_hierarchy_reads_the_older_sheet_file_name(
    tmp_path: Path,
) -> None:
    """Sheets saved with the older "Sheet file" property name are found."""
    root = tmp_path / "root.kicad_sch"
    sub = tmp_path / "sub.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheet file" "sub.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    sub.write_text("(kicad_sch)\n", encoding="utf-8")

    assert collect_schematic_hierarchy(str(root)) == [
        str(root),
        str(sub),
    ]


def test_collect_schematic_hierarchy_nested_folders(tmp_path: Path) -> None:
    """Sheet paths resolve against the folder of the sheet that uses them."""
    root = tmp_path / "root.kicad_sch"
    power = tmp_path / "blocks" / "power.kicad_sch"
    regulator = tmp_path / "blocks" / "regulator.kicad_sch"
    power.parent.mkdir()
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "blocks/power.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    power.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "regulator.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    regulator.write_text("(kicad_sch)\n", encoding="utf-8")

    assert collect_schematic_hierarchy(str(root)) == [
        str(root),
        str(power),
        str(regulator),
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_atomic_write_schematic_new_file_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new file gets the umask's default mode without os.umask being called.

    os.umask changes the mask for the whole process, including worker threads.
    """

    def process_wide_umask(mask: int) -> int:
        raise AssertionError("os.umask changes the mask for every thread")

    set_umask = os.umask
    previous = set_umask(0o027)
    monkeypatch.setattr(os, "umask", process_wide_umask)
    sch = tmp_path / "new_sch.kicad_sch"
    try:
        atomic_write_schematic(str(sch), "new file\n")
    finally:
        set_umask(previous)

    assert sch.read_text(encoding="utf-8") == "new file\n"
    assert stat.S_IMODE(sch.stat().st_mode) == 0o640


def _symlinked_schematic(
    tmp_path: Path, content: str = "(kicad_sch)\n"
) -> tuple[Path, Path]:
    """Create `shared/real.kicad_sch` and the link `project/board.kicad_sch` to it."""
    target = tmp_path / "shared" / "real.kicad_sch"
    alias = tmp_path / "project" / "board.kicad_sch"
    target.parent.mkdir()
    alias.parent.mkdir()
    target.write_text(content, encoding="utf-8")
    alias.symlink_to(target)
    return target, alias


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_lock_beside_a_symlinked_schematic_is_found(tmp_path: Path) -> None:
    """KiCad names its lock after the path it opened, which may be a link."""
    _target, alias = _symlinked_schematic(tmp_path)
    _lock(alias, "alice")

    with pytest.raises(
        SchematicLockedError, match="'board.kicad_sch' is locked"
    ) as raised:
        assert_schematics_not_locked([str(alias)])
    assert [path for path, _info in raised.value.locks] == [str(alias)]

    assert_schematics_not_locked([str(alias)], approved=[str(alias)])


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_lock_beside_the_target_of_a_symlinked_schematic_is_found(
    tmp_path: Path,
) -> None:
    """A session that opened the target has locked the file the link would write."""
    target, alias = _symlinked_schematic(tmp_path)
    _lock(target, "bob")

    with pytest.raises(
        SchematicLockedError, match="'real.kicad_sch' is locked by bob"
    ) as raised:
        assert_schematics_not_locked([str(alias)])
    reported = [path for path, _info in raised.value.locks]
    assert reported == [str(target.resolve())]

    assert_schematics_not_locked([str(alias)], approved=reported)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_collect_schematic_hierarchy_keeps_the_opened_path(tmp_path: Path) -> None:
    """Sub-sheets resolve beside the sheet as opened, through a link, as in KiCad."""
    _target, alias = _symlinked_schematic(
        tmp_path,
        '(kicad_sch\n  (sheet (property "Sheetfile" "child.kicad_sch"))\n)\n',
    )
    child = alias.parent / "child.kicad_sch"
    child.write_text("(kicad_sch)\n", encoding="utf-8")

    assert collect_schematic_hierarchy(str(alias)) == [str(alias), str(child)]

    # A child beside the link's target is not the child KiCad would load.
    child.rename(tmp_path / "shared" / "child.kicad_sch")
    with pytest.raises(FileNotFoundError, match="Sheet file 'child.kicad_sch'"):
        collect_schematic_hierarchy(str(alias))


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_collect_schematic_hierarchy_ends_a_directory_link_loop(
    tmp_path: Path,
) -> None:
    """A sheet reached again through a directory link is the same sheet."""
    root = tmp_path / "root.kicad_sch"
    (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "loop/root.kicad_sch"))\n)\n',
        encoding="utf-8",
    )

    assert collect_schematic_hierarchy(str(root)) == [str(root)]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_atomic_write_schematic_writes_the_target_of_a_link(tmp_path: Path) -> None:
    """Like KiCad, the export writes through a link; the backup sits by the target."""
    target, alias = _symlinked_schematic(tmp_path, "original content\n")

    atomic_write_schematic(str(alias), "new content\n")

    assert alias.is_symlink()
    assert target.read_text(encoding="utf-8") == "new content\n"
    backup = target.parent / "real.kicad_sch_old"
    assert backup.read_text(encoding="utf-8") == "original content\n"
    assert sorted(p.name for p in alias.parent.iterdir()) == ["board.kicad_sch"]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("first_beside", ["link", "target"])
def test_approving_one_lock_does_not_approve_the_other_name(
    tmp_path: Path, first_beside: str
) -> None:
    """A lock appearing beside the other name after the prompt is still reported."""
    target, alias = _symlinked_schematic(tmp_path)
    first, second = (alias, target) if first_beside == "link" else (target, alias)
    _lock(first, "alice")

    with pytest.raises(SchematicLockedError) as raised:
        assert_schematics_not_locked([str(alias)])
    approved = [path for path, _info in raised.value.locks]
    assert [Path(path).name for path in approved] == [first.name]

    _lock(second, "bob")
    with pytest.raises(
        SchematicLockedError, match=f"'{second.name}' is locked by bob"
    ) as raised:
        assert_schematics_not_locked([str(alias)], approved=approved)
    newly = [path for path, _info in raised.value.locks]
    assert [Path(path).name for path in newly] == [second.name]

    assert_schematics_not_locked([str(alias)], approved=approved + newly)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_collect_schematic_hierarchy_keeps_each_directory_alias_context(
    tmp_path: Path,
) -> None:
    """A sheet under two directory links resolves ../child beside each link."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "sub.kicad_sch").write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "../child.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "block").symlink_to(shared, target_is_directory=True)
        (tmp_path / name / "child.kicad_sch").write_text(
            "(kicad_sch)\n", encoding="utf-8"
        )
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        "(kicad_sch\n"
        '  (sheet (property "Sheetfile" "a/block/sub.kicad_sch"))\n'
        '  (sheet (property "Sheetfile" "b/block/sub.kicad_sch"))\n'
        ")\n",
        encoding="utf-8",
    )

    assert collect_schematic_hierarchy(str(root)) == [
        str(root),
        str(tmp_path / "a" / "block" / "sub.kicad_sch"),
        str(tmp_path / "a" / "child.kicad_sch"),
        str(tmp_path / "b" / "block" / "sub.kicad_sch"),
        str(tmp_path / "b" / "child.kicad_sch"),
    ]


def test_collect_schematic_hierarchy_rejects_a_sheet_that_is_not_utf8(
    tmp_path: Path,
) -> None:
    """A sheet KiCad could not have written is refused before anything is written."""
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "child.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    (tmp_path / "child.kicad_sch").write_bytes(b"(kicad_sch \xb5)\n")

    with pytest.raises(ValueError, match="Sheet file 'child.kicad_sch' is not UTF-8"):
        collect_schematic_hierarchy(str(root))


def test_collect_schematic_hierarchy_rejects_a_sheet_that_is_not_a_schematic(
    tmp_path: Path,
) -> None:
    """An empty or foreign file where a sheet should be stops the walk."""
    root = tmp_path / "root.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "child.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    (tmp_path / "child.kicad_sch").write_text("", encoding="utf-8")

    with pytest.raises(
        ValueError, match="Sheet file 'child.kicad_sch' is not a KiCad schematic"
    ):
        collect_schematic_hierarchy(str(root))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_read_only_schematics_are_refused_before_any_write(tmp_path: Path) -> None:
    """Like KiCad, the export refuses a schematic it could not save."""
    sch = tmp_path / "test.kicad_sch"
    sch.write_text("(kicad_sch)\n", encoding="utf-8")
    assert_schematics_writable([str(sch)])

    sch.chmod(0o444)
    with pytest.raises(PermissionError, match="'test.kicad_sch' is read-only"):
        assert_schematics_writable([str(sch)])
    sch.chmod(0o644)

    folder = tmp_path / "locked"
    folder.mkdir()
    inner = folder / "inner.kicad_sch"
    inner.write_text("(kicad_sch)\n", encoding="utf-8")
    folder.chmod(0o555)
    try:
        with pytest.raises(PermissionError, match="folder of 'inner.kicad_sch'"):
            assert_schematics_writable([str(inner)])
    finally:
        folder.chmod(0o755)


def _pcbnew_with_projects(
    board_project: object, loaded: dict[str, object]
) -> types.SimpleNamespace:
    """Return a pcbnew stand-in whose settings manager knows the given projects."""
    return types.SimpleNamespace(
        GetBoard=lambda: types.SimpleNamespace(GetProject=lambda: board_project),
        GetSettingsManager=lambda: types.SimpleNamespace(
            GetProject=lambda path: loaded.get(Path(path).name)
        ),
    )


def test_authenticated_project_name_follows_the_loaded_project(tmp_path: Path) -> None:
    """A board saved under another name still belongs to its loaded project."""
    project = object()
    for name in ("realproject.kicad_pro", "foreign.kicad_pro"):
        (tmp_path / name).write_text("{}", encoding="utf-8")

    pcbnew = _pcbnew_with_projects(project, {"realproject.kicad_pro": project})
    assert authenticated_project_name(pcbnew, str(tmp_path)) == "realproject"

    both = _pcbnew_with_projects(
        project, {"realproject.kicad_pro": project, "foreign.kicad_pro": project}
    )
    assert authenticated_project_name(both, str(tmp_path)) is None
    assert (
        authenticated_project_name(_pcbnew_with_projects(None, {}), str(tmp_path))
        is None
    )
    assert authenticated_project_name(types.SimpleNamespace(), str(tmp_path)) is None
    assert authenticated_project_name(None, str(tmp_path)) is None


def test_project_lookups_use_the_loaded_projects_name(tmp_path: Path) -> None:
    """Roots and the project's own schematic come from the project, not the board name."""
    _project(tmp_path, "realproject", "power.kicad_sch")
    power, _renamed = _schematics(
        tmp_path, "power.kicad_sch", "renamed_board.kicad_sch"
    )

    assert resolve_project_schematics(
        str(tmp_path), "renamed_board.kicad_pcb", project_name="realproject"
    ) == [power]
    assert project_schematic_path(
        str(tmp_path), "renamed_board.kicad_pcb", project_name="realproject"
    ) == str(tmp_path / "realproject.kicad_sch")
    assert project_schematic_path(str(tmp_path), "renamed_board.kicad_pcb") == str(
        tmp_path / "renamed_board.kicad_sch"
    )


def _backup_members(zip_path: str) -> dict[str, bytes]:
    """Return the contents of every member of a backup, by member name."""
    with zipfile.ZipFile(zip_path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _hierarchical_project(tmp_path: Path) -> tuple[Path, Path]:
    """Write board's schematic with a sub-sheet in a folder, beside another board's."""
    (tmp_path / "sheets").mkdir()
    root = tmp_path / "board.kicad_sch"
    sub = tmp_path / "sheets" / "power.kicad_sch"
    root.write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "sheets/power.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    sub.write_text("(kicad_sch)\n", encoding="utf-8")
    (tmp_path / "other_board.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
    return root, sub


def test_backup_schematics_zips_every_sheet_of_the_project(tmp_path: Path) -> None:
    """Every sheet of the board's project is stored under its path in the project."""
    root, sub = _hierarchical_project(tmp_path)

    backup = backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")

    assert backup == str(tmp_path / "jlcpcb" / "before.zip")
    assert _backup_members(backup) == {
        "board.kicad_sch": root.read_bytes(),
        "sheets/power.kicad_sch": sub.read_bytes(),
    }


def test_backup_schematics_refuses_a_locked_sheet_until_approved(
    tmp_path: Path,
) -> None:
    """A sheet open in Schematic Editor may have unsaved edits the file lacks."""
    _root, sub = _hierarchical_project(tmp_path)
    _lock(sub, "alice")

    with pytest.raises(SchematicLockedError) as raised:
        backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")
    assert [path for path, _info in raised.value.locks] == [str(sub)]
    assert not (tmp_path / "jlcpcb").exists()

    backup = backup_schematics(
        str(tmp_path), "board.kicad_pcb", "before.zip", approved_locks=[str(sub)]
    )
    assert "sheets/power.kicad_sch" in _backup_members(backup)


def test_backup_schematics_checks_the_projects_own_schematic_lock(
    tmp_path: Path,
) -> None:
    """KiCad locks <project>.kicad_sch whenever the project is open in eeschema."""
    _project(tmp_path, "board", "power.kicad_sch")
    _schematics(tmp_path, "power.kicad_sch")
    _lock(tmp_path / "board.kicad_sch", "alice")

    with pytest.raises(SchematicLockedError):
        backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")


def test_backup_schematics_never_replaces_an_existing_backup(tmp_path: Path) -> None:
    """A name that is already taken keeps its backup, so a one-time backup stays."""
    _hierarchical_project(tmp_path)
    (tmp_path / "jlcpcb").mkdir()
    existing = tmp_path / "jlcpcb" / "before.zip"
    existing.write_bytes(b"first backup")

    with pytest.raises(FileExistsError):
        backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")
    assert existing.read_bytes() == b"first backup"


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".zip",
        "before",
        "before.txt",
        "../before.zip",
        "old/before.zip",
        "old\\before.zip",
        "D:before.zip",
        "before.zip:stream.zip",
        "before\x01.zip",
    ],
)
def test_backup_schematics_takes_only_a_zip_file_name(
    tmp_path: Path, name: str
) -> None:
    """The backup is always a zip directly inside the project's jlcpcb folder."""
    _hierarchical_project(tmp_path)

    with pytest.raises(ValueError):
        backup_schematics(str(tmp_path), "board.kicad_pcb", name)
    assert not (tmp_path / "jlcpcb").exists()


def test_backup_schematics_without_a_schematic_writes_nothing(tmp_path: Path) -> None:
    """A project with no schematic has nothing to back up."""
    assert backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip") is None
    assert not (tmp_path / "jlcpcb").exists()


def test_failed_backup_leaves_no_partial_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup is either complete under its name or absent."""
    _hierarchical_project(tmp_path)
    write = zipfile.ZipFile.write

    def fail_on_the_sub_sheet(
        archive: zipfile.ZipFile, filename: str, arcname: str, *args: object
    ) -> None:
        if arcname == "sheets/power.kicad_sch":
            raise OSError("disk full")
        write(archive, filename, arcname, *args)

    monkeypatch.setattr(zipfile.ZipFile, "write", fail_on_the_sub_sheet)

    with pytest.raises(OSError, match="disk full"):
        backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")
    assert os.listdir(tmp_path / "jlcpcb") == []


def test_backup_schematics_names_a_sheet_outside_the_project_safely(
    tmp_path: Path,
) -> None:
    """A shared sheet reached through .. is kept, but no member name climbs out."""
    project = tmp_path / "board"
    shared = tmp_path / "shared"
    project.mkdir()
    shared.mkdir()
    (project / "board.kicad_sch").write_text(
        '(kicad_sch\n  (sheet (property "Sheetfile" "../shared/power.kicad_sch"))\n)\n',
        encoding="utf-8",
    )
    (shared / "power.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")

    members = _backup_members(
        backup_schematics(str(project), "board.kicad_pcb", "before.zip")
    )

    outside = [name for name in members if name != "board.kicad_sch"]
    assert len(outside) == 1
    assert outside[0].startswith("outside-project/")
    assert outside[0].endswith("/shared/power.kicad_sch")
    assert ".." not in outside[0].split("/")
    assert members[outside[0]] == (shared / "power.kicad_sch").read_bytes()


def test_backup_schematics_keeps_a_sheet_dated_before_1980(tmp_path: Path) -> None:
    """Zip has no date before 1980; such a sheet is still backed up."""
    _root, sub = _hierarchical_project(tmp_path)
    os.utime(sub, (0, 0))

    backup = backup_schematics(str(tmp_path), "board.kicad_pcb", "before.zip")

    assert _backup_members(backup)["sheets/power.kicad_sch"] == sub.read_bytes()


def test_backup_schematics_follows_the_loaded_project(tmp_path: Path) -> None:
    """A board saved under another name backs up its project's sheets."""
    _project(tmp_path, "realproject", "power.kicad_sch")
    _schematics(tmp_path, "power.kicad_sch", "renamed_board.kicad_sch")

    backup = backup_schematics(
        str(tmp_path),
        "renamed_board.kicad_pcb",
        "before.zip",
        project_name="realproject",
    )

    assert set(_backup_members(backup)) == {"power.kicad_sch"}


def _sheet_reference(name: str) -> str:
    """Return a Sheetfile property naming `name`, escaped as KiCad writes it."""
    escaped = name.replace("\\", "\\\\")
    return f'  (sheet (property "Sheetfile" "{escaped}"))\n'


@pytest.mark.skipif(os.name == "nt", reason="backslash is a separator on Windows")
def test_backup_member_names_never_split_a_posix_backslash(tmp_path: Path) -> None:
    """A backslash in a POSIX file name is a character, not a way out of the backup."""
    project = tmp_path / "board"
    shared = tmp_path / "shared"
    project.mkdir()
    shared.mkdir()
    crafted = "..\\" * 4 + "escaped.kicad_sch"
    (project / crafted).write_text("(kicad_sch)\n", encoding="utf-8")
    (shared / crafted).write_text("(kicad_sch)\n", encoding="utf-8")
    (project / "board.kicad_sch").write_text(
        "(kicad_sch\n"
        + _sheet_reference(crafted)
        + _sheet_reference(f"../shared/{crafted}")
        + ")\n",
        encoding="utf-8",
    )

    members = _backup_members(
        backup_schematics(str(project), "board.kicad_pcb", "before.zip")
    )

    assert len(members) == 3
    for name in members:
        assert "\\" not in name
        assert not name.startswith("/")
        assert ".." not in name.split("/")


@pytest.mark.skipif(os.name == "nt", reason="POSIX absolute paths")
def test_distinct_backups_refuse_an_in_project_mirror_of_an_outside_sheet(
    tmp_path: Path,
) -> None:
    """outside-project/<path> inside the project shares the outside sheet's backup."""
    project = tmp_path / "board"
    outside = tmp_path / "shared" / "power.kicad_sch"
    outside.parent.mkdir(parents=True)
    outside.write_text("(kicad_sch)\n", encoding="utf-8")
    mirror = project.joinpath("outside-project", *outside.parts[1:])
    mirror.parent.mkdir(parents=True)
    mirror.write_text("(kicad_sch)\n", encoding="utf-8")

    with pytest.raises(ValueError, match="same file"):
        assert_distinct_schematic_backups([str(outside), str(mirror)], str(project))


@pytest.mark.skipif(os.name == "nt", reason="Symlinks need privileges on Windows")
def test_distinct_backups_follow_links_in_the_backup_folders(tmp_path: Path) -> None:
    """Two sheets whose backup folders are one folder through a link collide."""
    project = tmp_path / "board"
    sheets = []
    for folder in ("a", "b"):
        sheet = project / folder / "power.kicad_sch"
        sheet.parent.mkdir(parents=True)
        sheet.write_text(f"(kicad_sch) {folder}\n", encoding="utf-8")
        sheets.append(str(sheet))
    backups = project / "jlcpcb" / "schematic-backups"
    (backups / "a").mkdir(parents=True)
    (backups / "b").symlink_to(backups / "a", target_is_directory=True)

    with pytest.raises(ValueError, match="same file"):
        assert_distinct_schematic_backups(sheets, str(project))


def test_distinct_backups_ignore_case_where_the_backup_folder_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sheets named apart only by case share a backup on a case-blind backup disk."""
    project = tmp_path / "board"
    upper = project / "A" / "power.kicad_sch"
    lower = project / "a" / "power.kicad_sch"
    upper.parent.mkdir(parents=True)
    if lower.parent.exists():
        pytest.skip("This filesystem ignores case, so the sheets would be one file")
    lower.parent.mkdir()
    for sheet in (upper, lower):
        sheet.write_text(f"(kicad_sch) {sheet.parent.name}\n", encoding="utf-8")

    assert_distinct_schematic_backups([str(upper), str(lower)], str(project))
    monkeypatch.setattr(schematic_safety, "_ignores_case", lambda folder: True)
    with pytest.raises(ValueError, match="same file"):
        assert_distinct_schematic_backups([str(upper), str(lower)], str(project))


@pytest.mark.skipif(os.name == "nt", reason="Symlinks need privileges on Windows")
def test_distinct_backups_accept_two_names_of_one_sheet(tmp_path: Path) -> None:
    """A link to a sheet is the same sheet, so sharing its backup is no collision."""
    project = tmp_path / "board"
    project.mkdir()
    sheet = project / "power.kicad_sch"
    sheet.write_text("(kicad_sch)\n", encoding="utf-8")
    alias = project / "alias.kicad_sch"
    alias.symlink_to(sheet)

    assert_distinct_schematic_backups([str(sheet), str(alias)], str(project))


@pytest.mark.parametrize("folder", ["power.kicad_sch_old", "POWER.kicad_sch_old"])
def test_distinct_backups_refuse_a_backup_at_another_backups_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """A sheet's backup name may not be the folder of another sheet's backup."""
    project = tmp_path / "board"
    power = project / "power.kicad_sch"
    child = project / folder / "child.kicad_sch"
    child.parent.mkdir(parents=True)
    for sheet in (power, child):
        sheet.write_text(f"(kicad_sch) {sheet.name}\n", encoding="utf-8")
    monkeypatch.setattr(schematic_safety, "_ignores_case", lambda folder: True)

    with pytest.raises(ValueError, match="holds the backup"):
        assert_distinct_schematic_backups([str(power), str(child)], str(project))
    with pytest.raises(ValueError, match="holds the backup"):
        assert_distinct_schematic_backups([str(child), str(power)], str(project))


def test_prepare_backups_refuses_a_folder_at_a_backup_name(tmp_path: Path) -> None:
    """A folder where a backup goes, left from an earlier sheet, fails first."""
    project = tmp_path / "board"
    project.mkdir()
    sheet = project / "power.kicad_sch"
    sheet.write_text("(kicad_sch)\n", encoding="utf-8")
    leftover = Path(schematic_backup_path(str(sheet), str(project)))
    (leftover / "gone.kicad_sch_old").parent.mkdir(parents=True)
    (leftover / "gone.kicad_sch_old").write_text("kept\n", encoding="utf-8")

    with pytest.raises(IsADirectoryError, match="would replace the folder"):
        prepare_schematic_backups([str(sheet)], str(project))
    assert (leftover / "gone.kicad_sch_old").read_text(encoding="utf-8") == "kept\n"


@pytest.mark.skipif(os.name == "nt", reason="Symlinks need privileges on Windows")
def test_prepare_backups_accepts_a_link_at_a_backup_name(tmp_path: Path) -> None:
    """The write replaces a link at the backup name and leaves its target alone."""
    project = tmp_path / "board"
    project.mkdir()
    sheet = project / "power.kicad_sch"
    sheet.write_text("original\n", encoding="utf-8")
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = Path(schematic_backup_path(str(sheet), str(project)))
    link.parent.mkdir(parents=True)
    link.symlink_to(target, target_is_directory=True)

    prepare_schematic_backups([str(sheet)], str(project))
    atomic_write_schematic(str(sheet), "new content\n", str(project))

    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "original\n"
    assert target.is_dir() and not list(target.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX absolute paths")
def test_backup_schematics_refuses_two_sheets_under_one_name(tmp_path: Path) -> None:
    """An in-project copy of outside-project/<path> would hide the outside sheet."""
    project = tmp_path / "board"
    shared = tmp_path / "shared"
    shared.mkdir(parents=True)
    outside = shared / "power.kicad_sch"
    outside.write_text("(kicad_sch)\n", encoding="utf-8")
    mirror = project.joinpath("outside-project", *outside.parts[1:])
    mirror.parent.mkdir(parents=True)
    mirror.write_text("(kicad_sch)\n", encoding="utf-8")
    (project / "board.kicad_sch").write_text(
        "(kicad_sch\n"
        + _sheet_reference("../shared/power.kicad_sch")
        + _sheet_reference(os.path.relpath(mirror, project))
        + ")\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="same name"):
        backup_schematics(str(project), "board.kicad_pcb", "before.zip")
    assert not (project / "jlcpcb").exists()
