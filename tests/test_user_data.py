"""The user's settings and databases must live where a plugin update spares them."""

from __future__ import annotations

from contextlib import closing, nullcontext
import errno
import functools
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core import file_lock as locking, user_data as user_data_module
from core.file_lock import file_lock, lock_file
from core.settings_persistence import load_settings_document
from core.user_data import PACKAGE_ID, UserData

from .test_settings_defaults import shipped_defaults
from .wx_harness import (
    attach_session,
    load_correction_modules,
    load_mainwindow,
    wx_stubs,
)

ROOT = Path(__file__).resolve().parents[1]
INSTALLED = "com_github_bouni_kicad-jlcpcb-tools"

mainwindow = load_mainwindow(
    "user_data_tests",
    wx=wx_stubs(Frame=type("Frame", (), {}), NewIdRef=lambda: 1, BusyInfo=nullcontext),
)


class Install:
    """A plugin folder with a user's files in it, and KiCad's settings folder."""

    def __init__(self, root: Path, name: str = INSTALLED) -> None:
        self.plugin = root / "3rdparty" / "plugins" / name
        self.kicad = root / "settings" / "10.0"
        self.home = self.kicad / "plugins" / PACKAGE_ID
        self.plugin.mkdir(parents=True)
        self.kicad.mkdir(parents=True)
        (self.plugin / "default_settings.json").write_text(
            json.dumps(shipped_defaults()), encoding="utf-8"
        )

    def used(self, **library: Any) -> Install:
        """Add what the plugin leaves behind once somebody has used it."""
        settings = shipped_defaults()
        settings["hooks"]["pre_script"] = "/home/me/pre.py"
        settings["library"].update(library)
        write_json(self.plugin / "settings.json", settings)
        databases = self.plugin / "jlcpcb"
        databases.mkdir()
        (databases / "current-parts-fts5.db").write_bytes(b"parts" * 1000)
        con = sqlite3.connect(databases / "global.db")
        con.execute("CREATE TABLE mapping (footprint, value, LCSC)")
        con.execute("INSERT INTO mapping VALUES ('R_0603', '10k', 'C25804')")
        con.commit()
        con.close()
        return self

    def data(self) -> UserData:
        """Find the user's files as the plugin does when it opens."""
        return UserData.find(self.plugin, lambda: str(self.kicad))


def write_json(path: Path, document: dict[str, Any]) -> None:
    """Store a settings document."""
    path.write_text(json.dumps(document), encoding="utf-8")


def read_json(path: Path) -> dict[str, Any]:
    """Return a stored settings document."""
    return json.loads(path.read_text(encoding="utf-8"))


def contents(folder: Path) -> dict[str, bytes]:
    """Return every file below a folder with its bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def fail_rename(
    monkeypatch: pytest.MonkeyPatch, source: Path, error: OSError
) -> list[Path]:
    """Make renaming ``source`` to another folder fail; return the refused targets."""
    real, refused = os.rename, []

    def rename(old: Any, new: Any) -> None:
        if Path(old) == source and source.parent not in Path(new).parents:
            refused.append(Path(new))
            raise error
        real(old, new)

    monkeypatch.setattr(user_data_module.os, "rename", rename)
    return refused


def test_the_package_id_is_the_one_kicad_installs() -> None:
    """KiCad names both folders after the identifier in the package's metadata."""
    # The template is not JSON until the packaging script has filled it in.
    metadata = (ROOT / "PCM" / "metadata.template.json").read_text(encoding="utf-8")
    assert f'"identifier": "{PACKAGE_ID}"' in metadata
    assert PACKAGE_ID.replace(".", "_") == INSTALLED


def test_an_installed_plugin_keeps_its_data_in_kicads_settings(tmp_path: Path) -> None:
    """A new installation never puts the user's files in the plugin's folder."""
    install = Install(tmp_path)
    data = install.data()

    assert not data.waiting
    assert data.settings == install.home
    assert data.databases == install.home / "jlcpcb"

    load_settings_document(install.plugin, data.settings)
    assert read_json(install.home / "settings.json") == shipped_defaults()
    assert [path.name for path in install.plugin.iterdir()] == ["default_settings.json"]


def test_a_checkout_keeps_its_data_beside_its_code(tmp_path: Path) -> None:
    """An unfinished branch must not reach the installed plugin's data."""
    install = Install(tmp_path, "kicad-jlcpcb-tools").used()
    before = contents(install.plugin)

    data = UserData.find(install.plugin, lambda: pytest.fail("KiCad was asked"))

    assert not data.waiting
    assert data.settings == install.plugin
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(install.plugin) == before


@pytest.mark.parametrize("name", [INSTALLED, "kicad-jlcpcb-tools"])
def test_settings_without_databases_name_no_folder(tmp_path: Path, name: str) -> None:
    """There may be none yet, or the user chose another folder and deleted these."""
    install = Install(tmp_path, name).used()
    shutil.rmtree(install.plugin / "jlcpcb")
    before = contents(install.plugin)

    install.data().move()

    assert not install.data().waiting
    assert contents(install.plugin) == {
        **before,
        **{file: b"" for file in contents(install.plugin) if file.endswith(".lock")},
    }


def test_without_a_settings_folder_the_data_stays(tmp_path: Path) -> None:
    """KiCad's getter can fail, and then there is nowhere to move to."""
    install = Install(tmp_path).used()
    data = UserData.find(install.plugin, lambda: "")

    assert not data.waiting
    assert data.settings == install.plugin
    assert data.databases == install.plugin / "jlcpcb"


def test_the_first_start_moves_everything_out(tmp_path: Path) -> None:
    """Nothing is lost or downloaded again, and no ``jlcpcb`` folder is left.

    KiCad reports an error on every update while that folder has files in it.
    """
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    settings = read_json(install.plugin / "settings.json")
    data = install.data()
    assert data.waiting

    data.move()

    assert not data.waiting
    assert data.settings == install.home
    assert data.databases == install.home / "jlcpcb"
    assert contents(data.databases) == databases
    assert load_settings_document(install.plugin, data.settings) == settings
    assert not (install.plugin / "jlcpcb").exists()


def test_a_second_start_changes_nothing(tmp_path: Path) -> None:
    """Later choices must not be replaced by the old file, which stays behind."""
    install = Install(tmp_path).used()
    install.data().move()
    changed = read_json(install.home / "settings.json")
    changed["hooks"]["pre_script"] = "/home/me/other.py"
    write_json(install.home / "settings.json", changed)
    before = contents(tmp_path)

    data = install.data()
    assert not data.waiting
    data.move()

    assert contents(tmp_path) == before


def test_an_older_version_still_finds_the_databases(tmp_path: Path) -> None:
    """The old settings file stays and names the new folder for a version before."""
    install = Install(tmp_path).used()
    original = read_json(install.plugin / "settings.json")

    install.data().move()

    left = read_json(install.plugin / "settings.json")
    assert left["library"].pop("data_path") == str(install.home / "jlcpcb")
    original["library"].pop("data_path")
    assert left == original


@pytest.mark.parametrize("step", ["read_settings_file", "write_settings_document"])
def test_the_next_start_tells_an_older_version_if_this_one_cannot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
) -> None:
    """The old settings file can be locked just when the databases have moved."""
    install = Install(tmp_path).used()
    real, denied = getattr(user_data_module, step), []

    def deny(folder: Any, *settings: Any) -> Any:
        if install.plugin in (Path(folder), Path(folder).parent):
            if not (install.plugin / "jlcpcb").exists():
                denied.append(folder)
                raise PermissionError(errno.EACCES, "locked")
        return real(folder, *settings)

    data = install.data()
    with monkeypatch.context() as patch:
        patch.setattr(user_data_module, step, deny)
        data.move()
        assert data.waiting
    assert denied
    assert "locked" in caplog.text
    assert data.databases == install.home / "jlcpcb"

    reopened = install.data()
    assert reopened.waiting
    reopened.move()

    left = read_json(install.plugin / "settings.json")
    assert left["library"]["data_path"] == str(install.home / "jlcpcb")
    assert not install.data().waiting


def test_a_database_directory_the_user_chose_stays_theirs(tmp_path: Path) -> None:
    """The move is about the plugin's own folder only."""
    chosen = str(tmp_path / "my databases")
    install = Install(tmp_path).used(data_path=chosen)

    install.data().move()

    for folder in (install.plugin, install.home):
        assert read_json(folder / "settings.json")["library"]["data_path"] == chosen
    assert not (install.plugin / "jlcpcb").exists()


@pytest.mark.parametrize("other_drive", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_settings_that_name_something_in_the_old_folder_follow_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_drive: bool, short: bool
) -> None:
    """The databases would seem to be gone, and the scripts would not run."""
    install = Install(tmp_path)
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    chosen = old / "mine"
    if short:
        for variable in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(variable, str(tmp_path))
        chosen = Path("~") / chosen.relative_to(tmp_path)
    install.used(data_path=str(chosen))
    (old / "mine").mkdir()
    for place in ("", "mine"):
        add_import_records(old / place / "global.db")
    settings = read_json(install.plugin / "settings.json")
    settings["hooks"]["post_script"] = str(old / "post.py")
    write_json(install.plugin / "settings.json", settings)
    if other_drive:
        fail_rename(monkeypatch, old, OSError(errno.EXDEV, "other drive"))

    install.data().move()

    for folder in (install.plugin, install.home):
        moved = read_json(folder / "settings.json")
        assert moved["library"]["data_path"] == str(new / "mine")
        assert moved["hooks"]["post_script"] == str(new / "post.py")
        assert moved["hooks"]["pre_script"] == settings["hooks"]["pre_script"]
    assert not old.exists()
    assert not install.data().waiting
    for place in ("", "mine"):
        assert import_records(new / place / "global.db") == (
            {record_key(folder / place, "rotations.db") for folder in (old, new)},
            [(record_key(new / place, "waiting.db"), str(new / place / "waiting.db"))],
        )


@pytest.mark.parametrize("place", ["", "mine"])
@pytest.mark.parametrize("stop", ["move", "settings"])
def test_a_choice_made_before_the_databases_could_move_follows_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str, stop: str
) -> None:
    """The settings are in their new place by then, naming the old folder."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    with monkeypatch.context() as patch:
        fail_rename(patch, old, PermissionError(errno.EACCES, "in use"))
        install.data().move()
        settings = read_json(install.home / "settings.json")
        settings["library"]["data_path"] = str(old / place)
        write_json(install.home / "settings.json", settings)
        install.data().move()
        assert read_json(install.home / "settings.json") == settings

    if stop == "settings":
        old.rename(new)
        (install.plugin / "settings.json").unlink()
        assert install.data().waiting
    install.data().move()

    assert not install.data().waiting
    settings["library"]["data_path"] = str(new / place)
    assert read_json(install.home / "settings.json") == settings


@pytest.mark.parametrize("folder", ["plugin", "home"])
@pytest.mark.parametrize("short", [False, True])
def test_the_plugins_own_folder_as_a_choice_becomes_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, short: bool
) -> None:
    """The setting can name the default folder, which this move takes away."""
    install = Install(tmp_path)
    chosen = getattr(install, folder) / "jlcpcb"
    if short:
        for variable in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(variable, str(tmp_path))
        chosen = Path("~") / chosen.relative_to(tmp_path)
    install.used(data_path=str(chosen))

    install.data().move()

    assert read_json(install.home / "settings.json")["library"]["data_path"] == ""


def test_moving_to_another_drive_copies_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents and KiCad's settings can be on different drives."""
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    refused = fail_rename(
        monkeypatch, install.plugin / "jlcpcb", OSError(errno.EXDEV, "other drive")
    )

    data = install.data()
    data.move()

    assert refused == [install.home / "jlcpcb"]
    assert contents(data.databases) == databases
    assert sorted(path.name for path in install.plugin.iterdir()) == [
        "default_settings.json",
        "settings.json",
    ]
    assert [path.name for path in install.home.glob("jlcpcb*")] == ["jlcpcb"]


def test_a_copy_that_was_cut_off_is_cleared_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad can be killed while gigabytes are copied, with no time to clean up."""
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    fail_rename(
        monkeypatch, install.plugin / "jlcpcb", OSError(errno.EXDEV, "other drive")
    )
    data = install.data()
    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.shutil, "rmtree", MagicMock())
        patch.setattr(
            user_data_module.shutil,
            "copytree",
            MagicMock(side_effect=KeyboardInterrupt),
        )
        with pytest.raises(KeyboardInterrupt):
            data.move()
    assert list(install.home.glob("jlcpcb*"))

    data.move()

    assert contents(data.databases) == databases
    assert [path.name for path in install.home.glob("jlcpcb*")] == ["jlcpcb"]


def stop_the_copy(install: Install, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """Move to another drive, and have KiCad killed before or after a step."""
    source, real = install.plugin / "jlcpcb", os.rename

    def rename(old: Any, new: Any) -> None:
        if Path(old) == source and install.plugin not in Path(new).parents:
            raise OSError(errno.EXDEV, "other drive")
        if Path(old) == source and step == "before the old one goes":
            raise KeyboardInterrupt
        real(old, new)
        if Path(old) == source or step == "after the copy is in place":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        patch.setattr(user_data_module.shutil, "rmtree", MagicMock())
        with pytest.raises(KeyboardInterrupt):
            install.data().move()


@pytest.mark.parametrize("other_drive", [False, True])
@pytest.mark.parametrize(
    "step", ["after the copy is in place", "before the old one goes"]
)
def test_a_move_cut_off_with_both_folders_there_starts_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, other_drive: bool
) -> None:
    """The old folder is the one in use until then, by an older version as well."""
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"
    stop_the_copy(install, monkeypatch, step)
    assert (install.home / "jlcpcb" / "global.db").exists()

    data = install.data()
    assert data.waiting
    assert data.databases == source
    (source / "global.db").write_bytes(b"written since")
    (source / "current-parts-fts5.db").unlink()
    if other_drive:
        fail_rename(monkeypatch, source, OSError(errno.EXDEV, "other drive"))
    data.move()

    assert not data.waiting
    assert contents(data.databases) == {"global.db": b"written since"}
    assert data.databases == install.home / "jlcpcb"
    assert not source.exists()
    assert [path.name for path in install.home.glob("jlcpcb*")] == ["jlcpcb"]


def test_a_window_without_kicads_folder_leaves_a_move_that_was_cut_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy would pass for the databases in use without the mark on both."""
    install = Install(tmp_path).used()
    stop_the_copy(install, monkeypatch, "before the old one goes")

    data = UserData(install.plugin, install.plugin)
    assert not data.waiting
    data.move()

    assert install.data().databases == install.plugin / "jlcpcb"


def test_a_window_can_open_while_another_one_finishes_a_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder it has just seen can be gone when it looks again."""
    install = Install(tmp_path).used()
    install.data().move()

    data = install.data()
    monkeypatch.setattr(UserData, "_is_marked", staticmethod(lambda _folder: True))
    assert data.databases == install.home / "jlcpcb"


@pytest.mark.parametrize("older", [False, True])
def test_a_move_cut_off_at_the_end_keeps_the_new_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: bool
) -> None:
    """An older version may have started over in the old place before this one."""
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    stop_the_copy(install, monkeypatch, "after the old one is gone")
    if older:
        (install.plugin / "jlcpcb").mkdir()
        (install.plugin / "jlcpcb" / "global.db").write_bytes(b"empty")

    data = install.data()
    assert data.waiting
    assert data.databases == install.home / "jlcpcb"
    data.move()

    assert not data.waiting
    assert contents(data.databases) == databases
    if older:
        assert contents(install.plugin / "jlcpcb") == {"global.db": b"empty"}


@pytest.mark.parametrize("folder", ["home", "plugin"])
@pytest.mark.parametrize("name", ["jlcpcb.partial", "jlcpcb.moved", "like ours"])
def test_moving_to_another_drive_deletes_only_its_own_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, name: str
) -> None:
    """The user's "Database directory" can be in either folder, by any name."""
    if name == "like ours":
        name = user_data_module._COPY_PREFIX + "mine"
    chosen = getattr(Install(tmp_path / "names"), folder).relative_to(
        tmp_path / "names"
    )
    chosen = tmp_path / chosen / name
    install = Install(tmp_path).used(data_path=str(chosen))
    chosen.mkdir(parents=True)
    (chosen / "global.db").write_bytes(b"the user's")
    fail_rename(
        monkeypatch, install.plugin / "jlcpcb", OSError(errno.EXDEV, "other drive")
    )

    data = install.data()
    data.move()

    assert data.databases == install.home / "jlcpcb"
    assert data.databases.is_dir()
    assert contents(chosen) == {"global.db": b"the user's"}


def test_a_copy_that_fails_leaves_the_databases_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A full drive must not cost the user anything, and the next start retries."""
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    fail_rename(
        monkeypatch, install.plugin / "jlcpcb", OSError(errno.EXDEV, "other drive")
    )
    copytree = shutil.copytree

    def full(source: Path, target: Path, **options: Any) -> None:
        copytree(source, target, **options)
        (target / "global.db").unlink()
        raise OSError(errno.ENOSPC, "No space left on device")

    data = install.data()
    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.shutil, "copytree", full)
        data.move()

    assert "No space left on device" in caplog.text
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(data.databases) == databases
    assert not list(install.home.glob("jlcpcb*"))
    assert (
        read_json(install.plugin / "settings.json")["library"]["data_path"]
        == shipped_defaults()["library"]["data_path"]
    )

    assert data.waiting
    data.move()
    assert contents(install.home / "jlcpcb") == databases


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_linked_folder_still_leads_to_the_databases(tmp_path: Path) -> None:
    """A link the user made to save them from updates can be a relative one."""
    install = Install(tmp_path).used()
    link = install.plugin / "jlcpcb"
    databases = contents(link)
    kept = link.rename(tmp_path / "kept")
    link.symlink_to(os.path.relpath(kept, install.plugin))

    data = install.data()
    data.move()

    assert contents(data.databases) == databases == contents(kept)
    assert data.databases == install.home / "jlcpcb"
    assert not link.is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_linked_folder_moves_if_nothing_can_be_deleted_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux says so on a read-only drive even for a file that is not there."""
    install = Install(tmp_path).used()
    link = install.plugin / "jlcpcb"
    drive = link.rename(tmp_path / "drive")
    link.symlink_to(drive)
    real = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path.parent.resolve() == drive.resolve():
            raise OSError(errno.EROFS, "read-only")
        real(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    install.data().move()

    assert (install.home / "jlcpcb").resolve() == drive.resolve()
    assert not install.data().waiting


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("other_drive", [False, True])
@pytest.mark.parametrize("relative", [False, True])
def test_a_linked_file_stays_the_users_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_drive: bool, relative: bool
) -> None:
    """A copy in its place would no longer be the file the user shares or backs up."""
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"
    shared = tmp_path / "shared" / "mine.db"
    shared.parent.mkdir()
    (source / "global.db").rename(shared)
    (source / "global.db").symlink_to(
        os.path.relpath(shared, source) if relative else shared
    )
    (source / "inside.db").symlink_to("current-parts-fts5.db")
    (source / "full.db").symlink_to(source / "current-parts-fts5.db")
    (source / "loop.db").symlink_to("loop.db")
    (source / "gone.db").symlink_to(tmp_path / "gone.db")
    databases = contents(source)
    if other_drive:
        fail_rename(monkeypatch, source, OSError(errno.EXDEV, "other drive"))

    data = install.data()
    data.move()

    assert data.databases == install.home / "jlcpcb"
    assert contents(data.databases) == databases
    assert (data.databases / "global.db").resolve() == shared.resolve()
    assert os.readlink(data.databases / "inside.db") == "current-parts-fts5.db"
    assert os.readlink(data.databases / "gone.db") == str(tmp_path / "gone.db")
    assert not source.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("other_drive", [False, True])
def test_every_way_for_a_link_to_reach_a_file_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_drive: bool
) -> None:
    """A path can lead to another link first, and that one can be on either side."""
    install = Install(tmp_path).used()
    source, outside = install.plugin / "jlcpcb", tmp_path / "outside"
    outside.mkdir()
    (outside / "file.db").write_bytes(b"outside")
    (outside / "back.db").symlink_to(source / "global.db")
    links = {
        "a.db": source / "outside.db",
        "outside.db": outside / "file.db",
        "b.db": "outside.db",
        "back.db": outside / "back.db",
        "up and back.db": os.path.relpath(outside / "back.db", source),
        "folder": outside,
        "c.db": "folder/file.db",
        "d.db": source / "folder" / "file.db",
        "here": ".",
        "plugin": "..",
        "all": source,
    }
    for name, path in links.items():
        (source / name).symlink_to(path)

    def files(folder: Path) -> dict[str, Path]:
        """Return where the links lead, by the way from the databases' folder."""
        return {name: (folder / name).resolve() for name in links}

    before = files(source)
    if other_drive:
        fail_rename(monkeypatch, source, OSError(errno.EXDEV, "other drive"))

    install.data().move()

    old, new = source.resolve(), (install.home / "jlcpcb").resolve()
    assert files(new) == {
        name: new / file.relative_to(old) if old in (file, *file.parents) else file
        for name, file in before.items()
    }
    assert not source.exists()
    # Some work as they are. Windows would not let most users make them again.
    for name in ("outside.db", "b.db", "folder", "c.db", "here"):
        assert os.readlink(new / name) == str(links[name])


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_linked_file_is_found_from_a_linked_documents_folder(tmp_path: Path) -> None:
    """The way up from the plugin's folder differs from the one its path shows."""
    (tmp_path / "other" / "drive").mkdir(parents=True)
    (tmp_path / "Documents").symlink_to(tmp_path / "other" / "drive")
    install = Install(tmp_path / "Documents").used()
    source = install.plugin / "jlcpcb"
    (source / "full.db").symlink_to((source / "global.db").resolve())
    databases = contents(source)

    install.data().move()

    assert contents(install.home / "jlcpcb") == databases


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("relative", [False, True])
def test_a_link_that_cannot_be_made_again_is_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    relative: bool,
) -> None:
    """Windows lets only some accounts make links, but every account follow them.

    One with a full path works in the new place as it is.
    """
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"
    shared = (source / "global.db").rename(tmp_path / "shared.db")
    (source / "global.db").symlink_to(
        os.path.relpath(shared, source) if relative else shared
    )
    before = contents(source)
    monkeypatch.setattr(
        user_data_module.os, "symlink", MagicMock(side_effect=OSError("no privilege"))
    )

    data = install.data()
    data.move()

    assert ("no privilege" in caplog.text) is relative
    assert data.databases == (source if relative else install.home / "jlcpcb")
    assert contents(data.databases) == before
    assert (data.databases / "global.db").is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_link_that_cannot_be_copied_costs_no_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each start would otherwise copy gigabytes, only to delete them again."""
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"
    shared = (source / "global.db").rename(tmp_path / "shared.db")
    (source / "global.db").symlink_to(shared)
    before = contents(source)
    fail_rename(monkeypatch, source, OSError(errno.EXDEV, "other drive"))
    monkeypatch.setattr(
        user_data_module.os, "symlink", MagicMock(side_effect=OSError("no privilege"))
    )
    copytree = MagicMock()
    monkeypatch.setattr(user_data_module.shutil, "copytree", copytree)

    data = install.data()
    data.move()

    copytree.assert_not_called()
    assert "no privilege" in caplog.text
    assert data.databases == source
    assert contents(source) == before
    assert not list(install.home.glob("jlcpcb*"))


def test_a_copy_whose_original_cannot_go_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Windows can copy a database that is open, but not rename its folder.

    With both folders there the move would count as done, and KiCad would go on
    reporting the old one.
    """
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"
    databases = contents(source)
    real = os.rename

    def rename(old: Any, new: Any) -> None:
        if Path(old) == source:
            if source.parent in Path(new).parents:
                raise PermissionError(errno.EACCES, "in use")
            raise OSError(errno.EXDEV, "other drive")
        real(old, new)

    data = install.data()
    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        data.move()

    assert "in use" in caplog.text
    assert data.databases == source
    assert contents(source) == databases
    assert [path.name for path in install.home.glob("jlcpcb*")] == []
    assert [path.name for path in install.plugin.glob("jlcpcb*")] == ["jlcpcb"]

    assert data.waiting
    data.move()
    assert contents(install.home / "jlcpcb") == databases
    assert not source.exists()


def test_a_copy_that_cannot_be_deleted_goes_with_the_next_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows, another program can have one of its files open for a moment."""
    install = Install(tmp_path).used()
    source = install.plugin / "jlcpcb"

    def rename(old: Any, new: Any) -> None:
        raise OSError(errno.EXDEV if source == Path(old) else errno.EACCES, "refused")

    def rmtree(folder: Path, ignore_errors: bool) -> None:
        for path in folder.rglob("*"):
            if path.is_file() and path.name != "global.db":
                path.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        patch.setattr(user_data_module.shutil, "rmtree", rmtree)
        install.data().move()
    assert list(install.home.glob("jlcpcb.copy-*/jlcpcb/global.db"))

    install.data().move()

    assert [path.name for path in install.home.glob("jlcpcb*")] == ["jlcpcb"]


def test_databases_in_use_elsewhere_stay_for_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Windows refuses to rename a folder with an open file in it."""
    install = Install(tmp_path).used()
    databases = contents(install.plugin / "jlcpcb")
    data = install.data()
    with monkeypatch.context() as patch:
        fail_rename(
            patch, install.plugin / "jlcpcb", PermissionError(errno.EACCES, "in use")
        )
        data.move()

    assert "in use" in caplog.text
    assert data.settings == install.home
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(data.databases) == databases

    assert data.waiting
    data.move()
    assert contents(install.home / "jlcpcb") == databases


def test_a_folder_an_older_version_made_replaces_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Going back to a version with its own settings file starts a second folder."""
    install = Install(tmp_path).used()
    install.data().move()
    databases = contents(install.home / "jlcpcb")
    older = install.plugin / "jlcpcb"
    older.mkdir()
    (older / "corrections.db").write_bytes(b"older")
    settings = read_json(install.plugin / "settings.json")
    settings["library"]["data_path"] = ""
    write_json(install.plugin / "settings.json", settings)

    data = install.data()
    assert not data.waiting
    data.move()

    assert contents(data.databases) == databases
    assert contents(older) == {"corrections.db": b"older"}
    assert read_json(install.plugin / "settings.json") == settings
    assert not caplog.records


def test_a_folder_an_older_version_made_can_be_chosen(tmp_path: Path) -> None:
    """The user may want what the older version has saved since."""
    install = Install(tmp_path).used()
    install.data().move()
    (install.plugin / "jlcpcb").mkdir()
    settings = read_json(install.home / "settings.json")
    settings["library"]["data_path"] = str(install.plugin / "jlcpcb")
    write_json(install.home / "settings.json", settings)

    data = install.data()
    assert not data.waiting
    data.move()

    assert read_json(install.home / "settings.json") == settings


def test_a_damaged_settings_file_is_recovered_where_it_is(tmp_path: Path) -> None:
    """The loader sets a damaged file aside, so moving must not hide it."""
    install = Install(tmp_path).used()
    (install.plugin / "settings.json").write_text("{not json", encoding="utf-8")

    data = install.data()
    data.move()

    assert data.settings == install.plugin
    assert data.databases == install.home / "jlcpcb"
    load_settings_document(install.plugin, data.settings)
    damaged = install.plugin / "settings.json.damaged"
    assert damaged.read_text(encoding="utf-8") == "{not json"


def test_an_unusable_library_section_moves_as_it_is(tmp_path: Path) -> None:
    """There is no folder to read or set in a section that is not an object."""
    install = Install(tmp_path).used()
    settings = {**read_json(install.plugin / "settings.json"), "library": []}
    write_json(install.plugin / "settings.json", settings)

    data = install.data()
    data.move()

    assert not data.waiting
    for folder in (install.plugin, install.home):
        assert read_json(folder / "settings.json") == settings


def test_moved_settings_still_gain_new_defaults(tmp_path: Path) -> None:
    """The defaults stay with the plugin, and an update can add to them."""
    install = Install(tmp_path).used()
    data = install.data()
    data.move()
    write_json(
        install.plugin / "default_settings.json",
        {**shipped_defaults(), "added": {"by": "an update"}},
    )

    loaded = load_settings_document(install.plugin, data.settings)

    assert loaded["added"] == {"by": "an update"}
    assert loaded["hooks"]["pre_script"] == "/home/me/pre.py"


def test_a_home_that_cannot_be_made_leaves_the_data(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The plugin still opens with the user's files when KiCad's folder is unusable."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    (install.kicad / "plugins").write_text("in the way", encoding="utf-8")

    data = install.data()
    held = data.move()

    assert held is not None
    held.close()
    assert str(install.home) in caplog.text
    assert data.settings == install.plugin
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(install.plugin) == before


@pytest.mark.parametrize("knows_home", [True, False])
@pytest.mark.parametrize("other_drive", [False, True])
def test_a_second_kicad_waits_for_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_drive: bool, knows_home: bool
) -> None:
    """What it writes in the old place meanwhile would be lost, copied or not."""
    install = Install(tmp_path).used()
    second = UserData(install.plugin, install.home if knows_home else install.plugin)
    source = install.plugin / "jlcpcb"
    if other_drive:
        fail_rename(monkeypatch, source, OSError(errno.EXDEV, "other drive"))
    monkeypatch.setattr(user_data_module, "_LOCK_TIMEOUT_SECONDS", 0.0)
    real, refused = UserData._follow_moved_archives, []

    def move_second(self: UserData, databases: Path) -> None:
        for step in (second.move, second.hold_databases):
            with pytest.raises(TimeoutError, match="Try again"):
                step()
        refused.append(databases)
        real(self, databases)

    monkeypatch.setattr(UserData, "_follow_moved_archives", move_second)
    install.data().move()

    assert refused == [source, install.home / "jlcpcb"]
    assert not install.data().waiting


def test_a_plugin_installed_elsewhere_can_be_moving_its_own_files_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has a lock of its own. But nothing touches the files of this one."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    install.home.mkdir(parents=True)
    monkeypatch.setattr(user_data_module, "_LOCK_TIMEOUT_SECONDS", 0.0)

    with file_lock(install.home / "settings.json.lock"):
        held = install.data().move()

    assert contents(install.plugin) == before
    assert install.data().settings == install.plugin
    user_data_module.release_databases(held)
    install.data().move()
    assert not install.data().waiting


def test_a_second_kicad_opens_once_the_move_is_done(tmp_path: Path) -> None:
    """It waits for a moment, and then finds everything in the new place."""
    install = Install(tmp_path).used()
    install.data().move()
    write_json(install.plugin / "settings.json", shipped_defaults())
    moving = lock_file(install.data()._lock, "")
    timer = threading.Timer(0.2, moving.close)
    timer.start()

    held = install.data().move()

    timer.join()
    assert install.data().databases == install.home / "jlcpcb"
    user_data_module.release_databases(held)


def record_key(folder: Path, name: str) -> str:
    """Return the key that says which old archive a record is about."""
    return f"rotation:{folder.resolve() / name}:rotation"


def add_import_records(database: Path) -> None:
    """Record one old archive beside a database as imported, and one as waiting."""
    folder = database.parent
    (folder / "waiting.db").touch()
    with closing(sqlite3.connect(database)) as con, con:
        con.execute(
            "CREATE TABLE correction_migrations (migration_key PRIMARY KEY, source)"
        )
        con.execute(
            "CREATE TABLE correction_migration_state "
            "(migration_key PRIMARY KEY, source, status, message)"
        )
        con.execute(
            "INSERT INTO correction_migrations VALUES (?, 'source')",
            (record_key(folder, "rotations.db"),),
        )
        con.execute(
            "INSERT INTO correction_migration_state VALUES (?, ?, 'pending', 'wait')",
            (record_key(folder, "waiting.db"), str(folder / "waiting.db")),
        )


def import_records(database: Path) -> tuple[set[str], list[tuple[str, str]]]:
    """Return the recorded imports: the finished ones, and those that wait."""
    with closing(sqlite3.connect(database)) as con:
        return (
            {
                key
                for (key,) in con.execute(
                    "SELECT migration_key FROM correction_migrations"
                )
            },
            con.execute(
                "SELECT migration_key, source FROM correction_migration_state"
            ).fetchall(),
        )


@pytest.mark.parametrize("name", ["global.db", "corrections.db"])
@pytest.mark.parametrize("other_drive", [False, True])
@pytest.mark.parametrize("stop", ["before", "between", "after", "never"])
def test_no_stop_makes_a_finished_import_run_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    other_drive: bool,
    name: str,
) -> None:
    """Either version can be the next to open them, and must find its own path."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / name)
    finished = {record_key(folder, "rotations.db") for folder in (old, new)}
    if other_drive:
        fail_rename(monkeypatch, old, OSError(errno.EXDEV, "other drive"))
    real, moves = os.rename, []

    def rename(source: Any, target: Any) -> None:
        moves.append(source)
        if stop == "before":
            raise KeyboardInterrupt
        real(source, target)
        if stop == "between" and not old.exists():
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        if stop == "after":
            patch.setattr(
                UserData,
                "_update_settings",
                MagicMock(side_effect=KeyboardInterrupt),
            )
        with pytest.raises(KeyboardInterrupt) if stop != "never" else nullcontext():
            install.data().move()
    assert moves

    folder = old if stop == "before" else new
    assert old.exists() is (stop == "before")
    done, waiting = import_records(folder / name)
    assert done == finished
    place = new if stop in ("after", "never") else old
    assert waiting == [(record_key(place, "waiting.db"), str(place / "waiting.db"))]
    redirect = read_json(install.plugin / "settings.json")["library"]["data_path"]
    assert redirect == (str(new) if stop == "never" else "")

    install.data().move()

    assert import_records(new / name) == (
        finished,
        [(record_key(new, "waiting.db"), str(new / "waiting.db"))],
    )
    assert not install.data().waiting


@pytest.mark.parametrize("cause", ["no write", "locked"])
@pytest.mark.parametrize("moved", [False, True])
def test_records_that_cannot_be_updated_hold_the_next_step_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    moved: bool,
    cause: str,
) -> None:
    """The databases stay, or an older version is not sent to them yet."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / "global.db")
    if moved:
        install.home.mkdir(parents=True)
        old.rename(new)
    database = (new if moved else old) / "global.db"
    connect = functools.partial(sqlite3.connect, timeout=0)
    monkeypatch.setattr(user_data_module.sqlite3, "connect", connect)
    with closing(sqlite3.connect(database, isolation_level=None)) as other:
        if cause == "locked":
            other.execute("BEGIN EXCLUSIVE")
        else:
            other.execute(
                "CREATE TRIGGER deny BEFORE INSERT ON correction_migrations "
                "BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )
        install.data().move()
        assert str(database) in caplog.text
        assert database.exists()
        assert install.data().waiting
        assert read_json(install.plugin / "settings.json")["library"]["data_path"] == ""
        other.execute("ROLLBACK" if cause == "locked" else "DROP TRIGGER deny")

    install.data().move()
    assert record_key(new, "rotations.db") in import_records(new / "global.db")[0]
    assert not install.data().waiting


def test_a_damaged_database_moves_as_it_is(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It has no records to read, and the plugin reports it where it uses it."""
    install = Install(tmp_path).used()
    (install.plugin / "jlcpcb" / "corrections.db").write_bytes(b"damaged" * 500)
    add_import_records(install.plugin / "jlcpcb" / "global.db")
    databases = install.home / "jlcpcb"

    install.data().move()

    assert (databases / "corrections.db").read_bytes() == b"damaged" * 500
    assert "corrections.db is damaged" in caplog.text
    finished, _ = import_records(databases / "global.db")
    assert record_key(databases, "rotations.db") in finished
    assert not install.data().waiting


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_the_records_follow_a_folder_the_user_moved_and_linked(tmp_path: Path) -> None:
    """The archives are in the folder the link leads to, before and after."""
    install = Install(tmp_path).used()
    link = install.plugin / "jlcpcb"
    add_import_records(link / "global.db")
    drive = link.rename(tmp_path / "drive")
    link.symlink_to(drive)

    install.data().move()

    finished, waiting = import_records(drive / "global.db")
    assert record_key(drive, "rotations.db") in finished
    assert waiting == [(record_key(drive, "waiting.db"), str(drive / "waiting.db"))]


def window_for(install: Install, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build a window of the installed plugin, short of its controls."""
    monkeypatch.setattr(mainwindow, "PLUGIN_PATH", install.plugin)
    window = attach_session(object.__new__(mainwindow.JLCPCBTools))
    monkeypatch.setattr(
        window.session.backend,
        "settings_dir",
        lambda: str(install.kicad),
        raising=False,
    )
    return window


def test_the_window_moves_then_loads_and_saves_in_the_new_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the user changes after the move lands beside what was moved."""
    install = Install(tmp_path).used()
    window = window_for(install, monkeypatch)

    window.load_settings()
    assert window.settings["hooks"]["pre_script"] == "/home/me/pre.py"
    assert not (install.plugin / "jlcpcb").exists()

    old = (install.plugin / "settings.json").read_bytes()
    window.settings["hooks"]["pre_script"] = "/home/me/other.py"
    window.save_settings()

    stored = read_json(install.home / "settings.json")
    assert stored["hooks"]["pre_script"] == "/home/me/other.py"
    assert stored["library"]["data_path"] == ""
    assert (install.plugin / "settings.json").read_bytes() == old

    reopened = window_for(install, monkeypatch)
    reopened.load_settings()
    assert reopened.settings["hooks"]["pre_script"] == "/home/me/other.py"


def test_a_window_saves_where_it_loaded_if_kicad_gives_its_folder_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old file would otherwise replace what the user has changed since."""
    install = Install(tmp_path).used()
    install.data().move()
    newer = read_json(install.home / "settings.json")
    newer["hooks"]["pre_script"] = "/home/me/newer.py"
    write_json(install.home / "settings.json", newer)

    window = window_for(install, monkeypatch)
    monkeypatch.setattr(window.session.backend, "settings_dir", lambda: "")
    window.load_settings()
    monkeypatch.setattr(
        window.session.backend, "settings_dir", lambda: str(install.kicad)
    )
    window.settings["general"]["lcsc_priority"] = "changed"
    window.save_settings()

    assert read_json(install.home / "settings.json") == newer
    left = read_json(install.plugin / "settings.json")
    assert left["general"]["lcsc_priority"] == "changed"
    assert window.user_data.databases == install.plugin / "jlcpcb"


def test_no_window_moves_what_another_one_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The other could not read its databases any more, or finish a download."""
    install = Install(tmp_path).used()
    first = window_for(install, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", MagicMock(side_effect=PermissionError))
        first.load_settings()
    assert first.user_data.databases == install.plugin / "jlcpcb"

    with load_correction_modules(names=("global_db",)) as loaded:
        monkeypatch.setattr(
            loaded.library.Library, "_start_initial_remote_corrections", MagicMock()
        )
        first.project_path = str(tmp_path)
        library = loaded.library.Library(first)

        caplog.clear()
        second = window_for(install, monkeypatch)
        second.load_settings()
        assert "another window" in caplog.text
        assert second.settings_folder == install.plugin
        assert second.user_data.databases == install.plugin / "jlcpcb"
        assert library.get_part_preference("R_0603", "10k") == "C25804"

    first.settings["general"]["lcsc_priority"] = "changed"
    first.save_settings()

    # Either can be the last one.
    first._held_databases.close()
    assert install.data().move() is not None
    assert install.data().waiting
    second._held_databases.close()
    assert install.data().move() is None
    assert not install.data().waiting
    stored = read_json(install.home / "settings.json")
    assert stored["general"]["lcsc_priority"] == "changed"
    left = read_json(install.plugin / "settings.json")
    assert left["library"]["data_path"] == str(install.home / "jlcpcb")
    assert sorted(contents(install.home / "jlcpcb")) == [
        "current-parts-fts5.db",
        "global.db",
    ]


@pytest.mark.parametrize("new", [False, True])
def test_a_window_without_kicads_folder_keeps_its_databases_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    """It does not know where the next window would move them."""
    install = Install(tmp_path).used()
    if new:
        shutil.rmtree(install.plugin / "jlcpcb")
    window = window_for(install, monkeypatch)
    monkeypatch.setattr(window.session.backend, "settings_dir", lambda: "")
    window.load_settings()
    if new:
        # As the library does.
        (install.plugin / "jlcpcb").mkdir()
        (install.plugin / "jlcpcb" / "global.db").touch()

    install.data().move()
    assert (install.plugin / "jlcpcb" / "global.db").exists()
    assert not (install.home / "settings.json").exists()

    window._held_databases.close()
    install.data().move()
    assert (install.home / "jlcpcb" / "global.db").exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("link", ["home", "plugin"])
def test_one_folder_in_both_places_is_never_an_unused_copy(
    tmp_path: Path, link: str
) -> None:
    """The user can share it with an older version after a move was cut off."""
    install = Install(tmp_path).used()
    folder = install.plugin / "jlcpcb"
    if link == "plugin":
        install.home.mkdir(parents=True)
        folder = folder.rename(install.home / "jlcpcb")
    databases = contents(folder)
    (folder / user_data_module._COPY_MARKER).touch()
    install.home.mkdir(parents=True, exist_ok=True)
    other = getattr(install, link) / "jlcpcb"
    other.symlink_to(folder)

    data = install.data()
    data.move()

    assert other.is_symlink()
    assert contents(folder) == databases
    assert not data.waiting


def test_a_window_that_crashed_holds_nothing_back(tmp_path: Path) -> None:
    """Its file stays, but the system has released the lock."""
    install = Install(tmp_path).used()
    install.data()._lock.touch()

    install.data().move()

    assert not install.data().waiting


def test_the_lock_is_not_in_a_folder_of_the_user_or_of_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update would delete it, and the user can have linked the databases."""
    install = Install(tmp_path).used()
    before = {*tmp_path.rglob("*")}
    window = window_for(install, monkeypatch)
    monkeypatch.setattr(window.session.backend, "settings_dir", lambda: "")
    window.load_settings()

    lock = install.plugin.parent / f".{INSTALLED}.lock"
    assert {*tmp_path.rglob("*")} - before == {lock}
    window._held_databases.close()


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("linked", [False, True])
def test_every_file_of_the_user_survives_the_move(tmp_path: Path, linked: bool) -> None:
    """Whatever its name, and even if it is in a folder the user shares."""
    install = Install(tmp_path).used()
    folder = install.plugin / "jlcpcb"
    (folder / ".in-use-inventory.db").write_bytes(b"the user's own")
    (folder / f".{INSTALLED}.lock").write_bytes(b"the user's own")
    (folder / ".in-use-rotations.db").write_bytes(b"rules")
    (folder / "rotations.db").symlink_to(".in-use-rotations.db")
    before = contents(folder)
    if linked:
        folder.symlink_to(folder.rename(tmp_path / "shared"))

    install.data().move()

    assert contents(install.home / "jlcpcb") == before
    assert before["rotations.db"] == b"rules"


@pytest.mark.parametrize("cause", ["folder", "file system"])
def test_nothing_moves_without_a_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Another window could be using it, and the old place still works."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    if cause == "folder":
        install.data()._lock.mkdir()
    else:
        monkeypatch.setattr(
            locking, "_try_shared_lock", MagicMock(side_effect=OSError(errno.ENOTSUP))
        )

    data = install.data()
    assert data.move() is None

    assert contents(install.plugin) == before
    assert data.databases == install.plugin / "jlcpcb"
    assert data.waiting


@pytest.mark.parametrize("name", [INSTALLED, "kicad-jlcpcb-tools"])
def test_databases_that_nobody_would_move_are_not_held(
    tmp_path: Path, name: str
) -> None:
    """A checkout keeps them, and an installed plugin has them in the new place."""
    install = Install(tmp_path, name).used()
    install.data().move()
    before = contents(tmp_path)

    assert install.data().move() is None

    assert contents(tmp_path) == before


def test_an_older_version_finds_the_databases_after_damaged_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window starts over with the old file, which says nothing about them."""
    install = Install(tmp_path).used()
    (install.plugin / "settings.json").write_text("{", encoding="utf-8")
    window = window_for(install, monkeypatch)
    window.load_settings()
    assert window.settings_folder == install.plugin
    assert window.user_data.databases == install.home / "jlcpcb"

    window.settings["general"]["lcsc_priority"] = "changed"
    window.save_settings()

    left = read_json(install.plugin / "settings.json")
    assert left["general"]["lcsc_priority"] == "changed"
    assert left["library"]["data_path"] == str(install.home / "jlcpcb")


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_link_to_a_drive_that_is_not_there_waits_for_it(tmp_path: Path) -> None:
    """New databases in its place would hide the user's own for good."""
    install = Install(tmp_path).used()
    link = install.plugin / "jlcpcb"
    drive = link.rename(tmp_path / "drive")
    databases = contents(drive)
    link.symlink_to(drive)
    away = drive.rename(tmp_path / "away")

    data = install.data()
    data.move()
    assert data.databases == link

    away.rename(drive)
    data.move()
    assert contents(install.home / "jlcpcb") == databases


@pytest.mark.parametrize("in_use", [False, True])
def test_the_log_says_when_the_databases_could_not_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    in_use: bool,
) -> None:
    """The move is tried before the window has a log to show it in."""
    install = Install(tmp_path).used()
    window = window_for(install, monkeypatch)
    if in_use:
        monkeypatch.setattr(
            user_data_module.os, "rename", MagicMock(side_effect=PermissionError)
        )
    window.load_settings()
    caplog.clear()
    window.logger = logging.getLogger(__name__)
    monkeypatch.setattr(mainwindow, "Library", MagicMock())
    for unrelated in ("_invalidate_catalog_details", "_update_library_title"):
        monkeypatch.setattr(window, unrelated, MagicMock(), raising=False)

    window.init_library()

    assert (str(install.plugin) in caplog.text) is in_use


def test_the_library_opens_the_moved_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new version finds them by itself, and an older one by its setting."""
    install = Install(tmp_path).used()
    install.data().move()

    with load_correction_modules(names=("global_db",)) as loaded:
        monkeypatch.setattr(
            loaded.library.Library, "_start_initial_remote_corrections", MagicMock()
        )
        for folder, data in (
            (install.home, install.data()),
            (install.plugin, UserData(install.plugin, install.plugin)),
        ):
            parent = SimpleNamespace(
                settings=read_json(folder / "settings.json"),
                project_path=str(tmp_path),
                user_data=data,
            )
            library = loaded.library.Library(parent)
            assert library.datadir == str(install.home / "jlcpcb")
            assert library.get_part_preference("R_0603", "10k") == "C25804"
    assert not (install.plugin / "jlcpcb").exists()
