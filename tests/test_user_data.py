"""The user's settings and databases must live where a plugin update spares them."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, nullcontext
from copy import deepcopy
import errno
import functools
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core import file_lock as locking, user_data as user_data_module
from core.file_lock import file_lock, lock_file
from core.settings_persistence import load_settings_document
from core.user_data import PACKAGE_ID, UserData
from dblib import LIBRARY_CONFIGS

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
    wx=wx_stubs(Frame=type("Frame", (), {}), NewIdRef=lambda: 1),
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
    assert "locked" in data.problem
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


def stays(install: Install, reason: str) -> None:
    """Open twice, and check that the databases are in use where they were."""
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    before = contents(old)
    for _ in range(2):
        data = install.data()
        held = data.move()

        assert reason in data.problem
        assert f"{old}\nto\n  {new}" in data.problem
        assert data.databases == old
        assert data.settings == install.home
        assert contents(old) == before
        assert not os.path.lexists(new)
        # Another window could move them once the reason is gone.
        assert held is not None
        held.close()


@pytest.mark.parametrize("folder", ["plugin", "home"])
@pytest.mark.parametrize(
    ("section", "name"),
    [("library", "data_path"), ("hooks", "pre_script"), ("hooks", "post_script")],
)
@pytest.mark.parametrize("spelling", ["full", "short", "link", "not there"])
def test_databases_that_a_setting_leads_into_stay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
    section: str,
    name: str,
    folder: str,
) -> None:
    """It would have to change at the same moment, in both settings files."""
    if spelling == "link" and os.name == "nt":
        pytest.skip("links need a privilege on Windows")
    install = Install(tmp_path).used()
    chosen = install.plugin / "jlcpcb" / "mine"
    if spelling != "not there":
        chosen.mkdir()
    settings = read_json(install.plugin / "settings.json")
    if folder == "home":
        # As if the user had chosen it while the databases could not move yet.
        install.home.mkdir(parents=True)
        write_json(install.home / "settings.json", settings)
    if spelling == "short":
        for variable in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(variable, str(tmp_path))
        chosen = Path("~") / chosen.relative_to(tmp_path)
    if spelling == "link":
        (tmp_path / "shortcut").symlink_to(chosen)
        chosen = tmp_path / "shortcut"
    settings[section][name] = f" {chosen} "
    write_json(getattr(install, folder) / "settings.json", settings)

    stays(install, f'"{name}" in {install.home / "settings.json"} leads into it')

    assert read_json(install.home / "settings.json") == settings


def test_a_setting_in_the_old_file_alone_keeps_the_databases_too(
    tmp_path: Path,
) -> None:
    """An older version would look for them there."""
    install = Install(tmp_path).used(data_path=str(tmp_path / "plugin"))
    chosen = install.plugin / "jlcpcb" / "mine"
    settings = read_json(install.plugin / "settings.json")
    install.home.mkdir(parents=True)
    write_json(install.home / "settings.json", settings)
    settings["library"]["data_path"] = str(chosen)
    write_json(install.plugin / "settings.json", settings)

    before = contents(install.plugin)
    data = install.data()
    assert data.move() is not None
    assert not data.waiting
    assert contents(install.plugin) == before
    # This version has no use for them.
    assert f"does not use the folder\n  {install.plugin / 'jlcpcb'}\n" in data.problem


def test_databases_stay_if_a_drive_cannot_tell_its_files_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some network drives give every file the same number."""
    install = Install(tmp_path).used(data_path=str(tmp_path / "my databases"))
    monkeypatch.setattr(Path, "samefile", lambda _path, _other: True)
    stays(install, "leads into it")


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize(
    "link", ["folder", "file out", "file in", "up", "there and back", "deep", "gone"]
)
def test_databases_with_links_stay(tmp_path: Path, link: str) -> None:
    """Some would break, and Windows lets only some accounts make them again."""
    install = Install(tmp_path).used()
    folder, outside = install.plugin / "jlcpcb", tmp_path / "outside"
    if link == "folder":
        folder.rename(outside)
        folder.symlink_to(outside)
    else:
        outside.mkdir()
        (outside / "back.db").symlink_to(folder / "global.db")
        (folder / "deep").mkdir()
        name, target = {
            "file out": ("rotations.db", outside / "back.db"),
            "file in": ("rotations.db", folder / "global.db"),
            "up": ("rotations.db", Path("..") / "default_settings.json"),
            "there and back": ("rotations.db", Path("folder") / "back.db"),
            "deep": ("deep/rotations.db", Path("..") / "global.db"),
            "gone": ("rotations.db", outside / "gone.db"),
        }[link]
        if link == "there and back":
            (folder / "folder").symlink_to(outside)
        (folder / name).symlink_to(target)

    stays(install, "there are links in it")


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
@pytest.mark.parametrize("chosen", ["loop", "~nobody/databases"])
def test_a_choice_that_leads_nowhere_changes_nothing(
    tmp_path: Path, chosen: str
) -> None:
    """The library reports it when it opens the folder."""
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    chosen = str(tmp_path / chosen) if chosen == "loop" else chosen
    install = Install(tmp_path).used(data_path=chosen)

    data = install.data()
    data.move()

    assert not data.problem
    assert data.databases == install.home / "jlcpcb"
    settings = read_json(install.home / "settings.json")
    assert data.for_this_version(settings) == settings
    assert settings["library"]["data_path"] == chosen


@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("chosen", ["", "mine"])
def test_settings_follow_a_folder_the_user_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen: str, writable: bool
) -> None:
    """The library would make an empty one in the old place."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    (old / "mine").mkdir()
    (old / "mine" / "pre.py").touch()
    (old / "global.db").replace(old / chosen / "global.db")
    add_import_records(old / chosen / "global.db")
    settings = read_json(install.plugin / "settings.json")
    settings["library"]["data_path"] = str(old / chosen)
    settings["hooks"]["pre_script"] = str(old / "mine" / "pre.py")
    settings["hooks"]["post_script"] = str(old / "gone.py")
    write_json(install.plugin / "settings.json", settings)
    install.data().move()
    assert old.exists()
    old.rename(new)
    before = read_json(install.home / "settings.json")
    if not writable:
        monkeypatch.setattr(os, "replace", MagicMock(side_effect=PermissionError))

    window = window_for(install, monkeypatch)
    window.load_settings()

    expected = deepcopy(settings)
    expected["library"]["data_path"] = str(new / "mine") if chosen else ""
    expected["hooks"]["pre_script"] = str(new / "mine" / "pre.py")
    assert window.settings["library"] == expected["library"]
    assert window.settings["hooks"] == expected["hooks"]
    assert bool(window.user_data.problem) is not writable
    if not writable:
        assert read_json(install.home / "settings.json") == before
        return
    assert read_json(install.home / "settings.json") == expected
    # An older version finds them too, and what it has imported from there.
    expected["library"]["data_path"] = str(new / chosen)
    assert read_json(install.plugin / "settings.json") == expected
    finished, waiting = import_records(new / chosen / "global.db")
    assert record_key(new / chosen, "rotations.db") in finished
    assert [source for _, source in waiting] == [str(new / chosen / "waiting.db")]
    assert not install.data().waiting


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_an_older_version_finds_its_imports_if_kicads_settings_are_a_link(
    tmp_path: Path,
) -> None:
    """The records name the files themselves, the settings the folder KiCad gives."""
    install = Install(tmp_path)
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    install.used(data_path=str(old / "mine"))
    (old / "mine").mkdir()
    (old / "global.db").rename(old / "mine" / "global.db")
    add_import_records(old / "mine" / "global.db")
    install.home.mkdir(parents=True)
    old.rename(new)
    install.kicad.symlink_to(install.kicad.rename(tmp_path / "drive"))

    install.data().move()

    redirect = read_json(install.plugin / "settings.json")["library"]["data_path"]
    assert redirect == str(new / "mine")
    finished, _ = import_records(new / "mine" / "global.db")
    assert record_key(new / "mine", "rotations.db") in finished


def test_a_setting_keeps_naming_the_old_folder_while_it_is_there(
    tmp_path: Path,
) -> None:
    """What has the same name in the new one can be of another installation."""
    chosen = tmp_path / "3rdparty" / "plugins" / INSTALLED / "jlcpcb" / "mine"
    install = Install(tmp_path).used(data_path=str(chosen))
    for folder in (chosen, install.home / "jlcpcb" / "mine"):
        folder.mkdir(parents=True)

    data = install.data()
    data.move()

    settings = read_json(install.home / "settings.json")
    assert data.for_this_version(settings) == settings
    assert settings["library"]["data_path"] == str(chosen)
    assert not data.problem


@pytest.mark.parametrize("folder", ["plugin", "home"])
def test_the_plugins_own_folder_chosen_while_it_waits_becomes_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """The settings are in their new place by then, and could not be written later."""
    install = Install(tmp_path).used()
    old = install.plugin / "jlcpcb"
    with monkeypatch.context() as patch:
        fail_rename(patch, old, PermissionError(errno.EACCES, "in use"))
        user_data_module.release_databases(install.data().move())
    settings = read_json(install.home / "settings.json")
    settings["library"]["data_path"] = str(getattr(install, folder) / "jlcpcb")
    write_json(install.home / "settings.json", settings)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", MagicMock(side_effect=PermissionError))
        held = install.data().move()
    assert old.exists()
    user_data_module.release_databases(held)

    install.data().move()

    assert not old.exists()
    assert read_json(install.home / "settings.json")["library"]["data_path"] == ""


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


@pytest.fixture(params=["real", "device", "rename"])
def other_drive(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Install]:
    """Install the plugin with KiCad's settings on another drive.

    Linux has a file system in memory, which is one. Elsewhere, pretend.
    """
    install = Install(tmp_path).used()
    memory = Path("/dev/shm")  # noqa: S108
    if request.param == "real":
        if not memory.is_dir() or memory.stat().st_dev == tmp_path.stat().st_dev:
            pytest.skip("there is no other drive here")
        with tempfile.TemporaryDirectory(dir=memory) as kicad:
            install.kicad = Path(kicad)
            install.home = install.kicad / "plugins" / PACKAGE_ID
            yield install
        return
    if request.param == "device":
        real = Path.stat

        def stat(path: Path, **options: Any) -> Any:
            found = real(path, **options)
            if install.plugin not in (path, *path.parents):
                return found
            return os.stat_result([*found[:2], found.st_dev + 1, *found[3:10]])

        monkeypatch.setattr(Path, "stat", stat)
    fail_rename(
        monkeypatch, install.plugin / "jlcpcb", OSError(errno.EXDEV, "other drive")
    )
    yield install


def test_databases_stay_if_kicads_settings_are_on_another_drive(
    other_drive: Install, request: pytest.FixtureRequest
) -> None:
    """Moving them would take a copy of gigabytes that nothing may interrupt."""
    settings = read_json(other_drive.plugin / "settings.json")

    stays(other_drive, "on another drive")

    if request.node.callspec.params["other_drive"] != "rename":
        # It is known before trying, so a second window does not blame the first.
        with lock_file(other_drive.data()._lock, "", shared=True):
            stays(other_drive, "on another drive")
    for folder in (other_drive.plugin, other_drive.home):
        assert read_json(folder / "settings.json") == settings


@pytest.mark.parametrize("chosen", [False, True])
@pytest.mark.parametrize("copied", [False, True])
@pytest.mark.parametrize("named", ["", "old", "new"])
def test_the_user_can_move_the_databases_by_hand(
    other_drive: Install, tmp_path: Path, chosen: bool, copied: bool, named: str
) -> None:
    """As the log says. Dragging them to another drive only copies them."""
    old, new = other_drive.plugin / "jlcpcb", other_drive.home / "jlcpcb"
    add_import_records(old / "global.db")
    data = other_drive.data()
    user_data_module.release_databases(data.move())
    settings = read_json(other_drive.home / "settings.json")
    settings["library"]["data_path"] = str({"old": old, "new": new}.get(named, ""))
    place = new
    if chosen:
        place = tmp_path / "my databases"
        settings["library"]["data_path"] = str(place)
    write_json(other_drive.home / "settings.json", settings)
    (shutil.copytree if copied else shutil.move)(str(old), str(place))

    data = other_drive.data()
    held = data.move()
    found = data.for_this_version(read_json(other_drive.home / "settings.json"))

    folder = Path(found["library"]["data_path"] or data.databases)
    if copied and named == "old" and not chosen:
        # It is there, and the user has chosen it.
        assert folder == old
        folder = new
    assert folder == place
    left_over = copied and (chosen or named != "old")
    assert ("does not use the folder" in data.problem) is left_over
    assert bool(data.problem) is left_over
    user_data_module.release_databases(held)
    user_data_module.follow_moved_archives(place / "global.db", place)
    finished, waiting = import_records(place / "global.db")
    assert record_key(place, "rotations.db") in finished
    assert waiting == [(record_key(place, "waiting.db"), str(place / "waiting.db"))]

    if copied:
        shutil.rmtree(old)
    data = other_drive.data()
    assert data.move() is None
    assert not data.problem
    redirect = read_json(other_drive.plugin / "settings.json")["library"]["data_path"]
    assert redirect == ("" if chosen else str(new))


def test_databases_in_use_elsewhere_stay_for_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    assert "in use" in data.problem
    assert "The next start tries again" in data.problem
    assert "by hand" not in data.problem
    assert data.settings == install.home
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(data.databases) == databases

    assert data.waiting
    data.move()
    assert contents(install.home / "jlcpcb") == databases


def test_a_folder_an_older_version_made_replaces_nothing(tmp_path: Path) -> None:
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
    # KiCad complains about it after every update.
    assert f"does not use the folder\n  {older}\n" in data.problem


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


def test_a_home_that_cannot_be_made_leaves_the_data(tmp_path: Path) -> None:
    """The plugin still opens with the user's files when KiCad's folder is unusable."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    (install.kicad / "plugins").write_text("in the way", encoding="utf-8")

    data = install.data()
    held = data.move()

    assert held is not None
    held.close()
    assert str(install.home) in data.problem
    assert data.settings == install.plugin
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(install.plugin) == before


@pytest.mark.parametrize("knows_home", [True, False])
def test_a_second_kicad_waits_for_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knows_home: bool
) -> None:
    """The files it opened in the old place would be gone in a moment."""
    install = Install(tmp_path).used()
    second = UserData(install.plugin, install.home if knows_home else install.plugin)
    monkeypatch.setattr(user_data_module, "_LOCK_TIMEOUT_SECONDS", 0.0)
    real, refused = UserData._follow_moved_archives, []

    def move_second(self: UserData, databases: Path, folder: Path) -> None:
        if databases.parent == install.plugin or not knows_home:
            for step in (second.move, second.hold_databases):
                with pytest.raises(TimeoutError, match="Try again"):
                    step()
            refused.append(databases)
        else:
            # All that is left concerns an older version.
            assert second.move() is None
            assert second.databases == databases
        real(self, databases, folder)

    monkeypatch.setattr(UserData, "_follow_moved_archives", move_second)
    install.data().move()

    folders = [install.plugin / "jlcpcb", install.home / "jlcpcb"]
    assert refused == folders[: 1 if knows_home else 2]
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
    moving = lock_file(install.data()._lock, "")

    def finish() -> None:
        install.data()._move_all()
        moving.close()

    timer = threading.Timer(0.2, finish)
    timer.start()

    data = install.data()
    held = data.move()

    timer.join()
    assert data.databases == install.home / "jlcpcb"
    assert not data.problem
    user_data_module.release_databases(held)


def record_key(folder: Path, name: str) -> str:
    """Return the key that says which old archive a record is about."""
    return f"rotation:{folder.resolve() / name}:rotation"


def add_import_records(database: Path) -> None:
    """Record one old archive beside a database as imported, and one as waiting.

    The library also records that it looked for rules in its parts database.
    """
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
        con.executemany(
            "INSERT INTO correction_migrations VALUES (?, ?)",
            [
                (record_key(folder, name), str(folder / name))
                for name in ("rotations.db", "current-parts-fts5.db")
            ],
        )
        con.execute(
            "INSERT INTO correction_migration_state VALUES (?, ?, 'pending', 'wait')",
            (record_key(folder, "waiting.db"), str(folder / "waiting.db")),
        )


def import_records(database: Path) -> tuple[set[str], list[tuple[str, str]]]:
    """Return the recorded imports: the finished ones, and those that wait.

    Leave out the parts database, which has no rules.
    """
    with closing(sqlite3.connect(database)) as con:
        return (
            {
                key
                for (key,) in con.execute(
                    "SELECT migration_key FROM correction_migrations "
                    "WHERE migration_key NOT LIKE '%parts-fts5.db:%'"
                )
            },
            con.execute(
                "SELECT migration_key, source FROM correction_migration_state"
            ).fetchall(),
        )


def test_a_record_keeps_its_folder_on_the_way_home(tmp_path: Path) -> None:
    """The archive of a folder inside is not the one beside the databases."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / "global.db")
    archive = old / "mine" / "rotations.db"
    with closing(sqlite3.connect(old / "global.db")) as con, con:
        con.execute(
            "UPDATE correction_migrations SET migration_key=?, source=? "
            "WHERE migration_key LIKE '%rotations.db:%'",
            (record_key(old / "mine", "rotations.db"), str(archive)),
        )

    install.data().move()

    finished, _ = import_records(new / "global.db")
    assert finished == {
        record_key(folder / "mine", "rotations.db") for folder in (old, new)
    }


def test_a_record_belongs_to_the_nearest_of_the_old_folders(tmp_path: Path) -> None:
    """The user can have moved the database into a folder beside it before."""
    first, last = tmp_path / "jlcpcb", tmp_path / "new"
    second = first / "mine"
    second.mkdir(parents=True)
    add_import_records(first / "global.db")
    with closing(sqlite3.connect(first / "global.db")) as con, con:
        for name in ("rotations.db", "basic-parts-fts5.db"):
            con.execute(
                "INSERT INTO correction_migrations VALUES (?, ?)",
                (record_key(second, name), str(second / name)),
            )
    last.mkdir()
    (first / "global.db").rename(last / "global.db")

    user_data_module.follow_moved_archives(last / "global.db", last)

    finished, _ = import_records(last / "global.db")
    folders = (first, second, last)
    assert finished == {record_key(folder, "rotations.db") for folder in folders}


@pytest.mark.parametrize("linked_parts", [False, True])
def test_a_record_can_spell_the_old_folder_differently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked_parts: bool
) -> None:
    """Windows ignores the case, so the user's setting can have any."""
    monkeypatch.setattr(os.path, "normcase", str.lower)
    old, new = tmp_path / "Old", tmp_path / "New"
    old.mkdir()
    add_import_records(old / "global.db")
    with closing(sqlite3.connect(old / "global.db")) as con, con:
        con.execute("UPDATE correction_migrations SET source=upper(source)")
        con.execute(
            "UPDATE correction_migrations SET source=replace(source, ?, ?)",
            ("CURRENT-PARTS-FTS5.DB", "current-parts-fts5.db"),
        )
        if linked_parts:
            con.execute(
                "UPDATE correction_migrations SET migration_key=? "
                "WHERE migration_key LIKE '%parts-fts5.db:%'",
                (record_key(tmp_path / "large", "current-parts-fts5.db"),),
            )
    old.rename(new)

    user_data_module.follow_moved_archives(new / "global.db", new)

    assert record_key(new, "rotations.db") in import_records(new / "global.db")[0]


def test_every_parts_library_tells_where_its_database_was() -> None:
    """The records of moved archives rely on the names."""
    for library in LIBRARY_CONFIGS.values():
        assert library.name.endswith(user_data_module._PARTS_DATABASE)


@pytest.mark.parametrize("stop", ["between", "never"])
def test_another_file_above_the_new_folder_is_not_taken_for_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """The archive is not in the new folder yet when the records follow first."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / "global.db")
    for name in ("rotations.db", "waiting.db"):
        (tmp_path / name).touch()
    real = os.rename

    def rename(source: Any, target: Any) -> None:
        real(source, target)
        if stop == "between":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        with pytest.raises(KeyboardInterrupt) if stop != "never" else nullcontext():
            install.data().move()
    assert record_key(new, "rotations.db") in import_records(new / "global.db")[0]

    install.data().move()
    _, waiting = import_records(new / "global.db")
    path = new.resolve() / "waiting.db"
    assert waiting == [(f"rotation:{path}:rotation", str(path))]


def test_an_import_can_finish_after_the_move_was_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records had followed by then, but that one was still waiting."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / "global.db")
    with monkeypatch.context() as patch:
        fail_rename(patch, old, PermissionError(errno.EACCES, "in use"))
        user_data_module.release_databases(install.data().move())
    assert old.exists()
    with closing(sqlite3.connect(old / "global.db")) as con, con:
        con.execute(
            "INSERT INTO correction_migrations "
            "SELECT migration_key, source FROM correction_migration_state"
        )
        con.execute("DELETE FROM correction_migration_state")

    install.data().move()

    finished, waiting = import_records(new / "global.db")
    assert not waiting
    assert record_key(new, "waiting.db") in finished


def test_a_missing_archive_is_awaited_where_the_database_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user is asked to restore it, and cannot do that before the folder exists."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / "global.db")
    (old / "waiting.db").unlink()
    with monkeypatch.context() as patch:
        fail_rename(patch, old, PermissionError(errno.EACCES, "in use"))
        user_data_module.release_databases(install.data().move())
    _, waiting = import_records(old / "global.db")
    assert waiting == [(record_key(old, "waiting.db"), str(old / "waiting.db"))]

    install.data().move()

    _, waiting = import_records(new / "global.db")
    assert waiting == [(record_key(new, "waiting.db"), str(new / "waiting.db"))]


@pytest.mark.parametrize("name", ["global.db", "corrections.db"])
@pytest.mark.parametrize("stop", ["before", "between", "after", "never"])
def test_no_stop_makes_a_finished_import_run_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    name: str,
) -> None:
    """Either version can be the next to open them, and must find its own path."""
    install = Install(tmp_path).used()
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    add_import_records(old / name)
    finished = {record_key(folder, "rotations.db") for folder in (old, new)}
    real, moves = os.rename, []

    def rename(source: Any, target: Any) -> None:
        moves.append(source)
        if stop == "before":
            raise KeyboardInterrupt
        real(source, target)
        if stop == "between":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.os, "rename", rename)
        if stop == "after":
            patch.setattr(
                UserData,
                "_redirected_settings",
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
@pytest.mark.parametrize(("moved", "chosen"), [(False, ""), (True, ""), (True, "mine")])
def test_records_that_cannot_be_updated_hold_the_next_step_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
    chosen: str,
    cause: str,
) -> None:
    """The databases stay, or an older version is not sent to them yet."""
    install = Install(tmp_path)
    old, new = install.plugin / "jlcpcb", install.home / "jlcpcb"
    before = str(old / chosen) if chosen else ""
    install.used(data_path=before)
    if chosen:
        (old / chosen).mkdir()
        (old / "global.db").rename(old / chosen / "global.db")
    add_import_records(old / chosen / "global.db")
    if moved:
        install.home.mkdir(parents=True)
        old.rename(new)
    database = (new if moved else old) / chosen / "global.db"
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
        data = install.data()
        user_data_module.release_databases(data.move())
        assert str(database) in data.problem
        assert database.exists()
        assert install.data().waiting
        redirect = read_json(install.plugin / "settings.json")["library"]["data_path"]
        assert redirect == before
        other.execute("ROLLBACK" if cause == "locked" else "DROP TRIGGER deny")

    install.data().move()
    place = new / chosen
    assert record_key(place, "rotations.db") in import_records(place / "global.db")[0]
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

        second = window_for(install, monkeypatch)
        second.load_settings()
        assert "another window" in second.user_data.problem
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
def test_one_folder_in_both_places_stays_as_it_is(tmp_path: Path, link: str) -> None:
    """The user can share it with an older version."""
    install = Install(tmp_path).used()
    folder = install.plugin / "jlcpcb"
    if link == "plugin":
        install.home.mkdir(parents=True)
        folder = folder.rename(install.home / "jlcpcb")
    databases = contents(folder)
    install.home.mkdir(parents=True, exist_ok=True)
    other = getattr(install, link) / "jlcpcb"
    other.symlink_to(folder)

    data = install.data()
    data.move()

    assert other.is_symlink()
    assert contents(folder) == databases
    assert not data.waiting
    assert not data.problem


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


def test_every_file_of_the_user_survives_the_move(tmp_path: Path) -> None:
    """Whatever its name."""
    install = Install(tmp_path).used()
    folder = install.plugin / "jlcpcb"
    (folder / ".in-use-inventory.db").write_bytes(b"the user's own")
    (folder / f".{INSTALLED}.lock").write_bytes(b"the user's own")
    before = contents(folder)

    install.data().move()

    assert contents(install.home / "jlcpcb") == before


def test_nothing_moves_on_a_drive_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No other window can move anything there either, so this one can open."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    monkeypatch.setattr(
        locking, "_try_shared_lock", MagicMock(side_effect=OSError(errno.ENOTSUP, ""))
    )

    data = install.data()
    assert data.move() is None

    assert contents(install.plugin) == before
    assert data.databases == install.plugin / "jlcpcb"
    assert data.waiting


def not_root() -> None:
    """Skip a test that needs a file somebody cannot open."""
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("everybody can open every file here")


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("knows_home", [True, False])
def test_no_window_opens_what_another_could_move_unnoticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knows_home: bool, full: bool
) -> None:
    """Without the lock, neither would know about the other."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    data = install.data() if knows_home else UserData(install.plugin, install.plugin)
    data._lock.mkdir()

    with monkeypatch.context() as patch:
        if full:
            # A full drive has room again later.
            error = OSError(errno.ENOSPC, "full")
            patch.setattr(Path, "mkdir", MagicMock(side_effect=error))
        with pytest.raises(OSError, match="allow access to that file") as raised:
            data.move()
    assert str(data._lock) in str(raised.value)
    assert contents(install.plugin) == before

    data._lock.rmdir()
    install.data().move()
    assert not install.data().waiting


@pytest.mark.parametrize("knows_home", [True, False])
def test_a_window_does_not_open_if_the_system_is_out_of_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knows_home: bool
) -> None:
    """The next window can get one, and would move what this one uses."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    data = install.data() if knows_home else UserData(install.plugin, install.plugin)
    with monkeypatch.context() as patch:
        error = OSError(errno.ENOLCK, "No locks available")
        patch.setattr(locking, "_try_shared_lock", MagicMock(side_effect=error))
        with pytest.raises(OSError, match="No locks available.* Try again") as raised:
            data.move()
    assert str(data._lock) in str(raised.value)
    # It can be a drive where that never gets better.
    names = f"move settings.json and jlcpcb from {install.plugin} "
    assert (names in str(raised.value)) is knows_home
    assert (f"to {install.home} yourself" in str(raised.value)) is knows_home
    assert contents(install.plugin) == before

    held = data.move()
    assert bool(held) is not knows_home
    user_data_module.release_databases(held)


@pytest.mark.parametrize("left", ["settings.json", "jlcpcb"])
def test_the_way_out_without_a_lock_names_only_what_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """The old settings file stays for an older version, and is out of date."""
    install = Install(tmp_path)
    old = install.plugin / "jlcpcb"
    if left == "jlcpcb":
        install.used(data_path=str(old / "mine"))
        (old / "mine").mkdir()
        user_data_module.release_databases(install.data().move())
        settings = read_json(install.home / "settings.json")
        settings["hooks"]["pre_script"] = "/changed/since.py"
        write_json(install.home / "settings.json", settings)
    else:
        install.used(data_path=str(tmp_path / "elsewhere"))
        old.rename(tmp_path / "elsewhere")
    error = OSError(errno.ENOLCK, "No locks available")
    for module in (locking, sys.modules["user_data_tests.core.file_lock"]):
        monkeypatch.setattr(module, "_try_shared_lock", MagicMock(side_effect=error))

    with pytest.raises(OSError, match=f"and move {left} from ") as raised:
        install.data().move()
    assert "Create that folder if there is none" in str(raised.value)
    install.home.mkdir(parents=True, exist_ok=True)
    (install.plugin / left).rename(install.home / left)

    window = window_for(install, monkeypatch)
    window.load_settings()
    assert window._held_databases is None
    hook = "/changed/since.py" if left == "jlcpcb" else "/home/me/pre.py"
    assert window.settings["hooks"]["pre_script"] == hook
    chosen = install.home / "jlcpcb" / "mine"
    folder = chosen if left == "jlcpcb" else tmp_path / "elsewhere"
    assert window.settings["library"]["data_path"] == str(folder)
    assert not window.user_data.problem
    # An older version finds the databases too.
    if left == "jlcpcb":
        old_settings = read_json(install.plugin / "settings.json")
        assert old_settings["library"]["data_path"] == str(folder)


@pytest.mark.parametrize("chosen", [False, True])
def test_moving_everything_by_hand_needs_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen: bool
) -> None:
    """The message that there is none tells the user to."""
    install = Install(tmp_path)
    mine = install.plugin / "jlcpcb" / "mine"
    install.used(data_path=str(mine) if chosen else "")
    mine.mkdir()
    install.home.mkdir(parents=True)
    for name in ("settings.json", "jlcpcb"):
        (install.plugin / name).rename(install.home / name)
    monkeypatch.setattr(
        sys.modules["user_data_tests.core.file_lock"],
        "_try_shared_lock",
        MagicMock(side_effect=OSError(errno.ENOLCK, "No locks available")),
    )

    window = window_for(install, monkeypatch)
    window.load_settings()

    assert window._held_databases is None
    assert not window.user_data.problem
    folder = window.settings["library"]["data_path"] or window.user_data.databases
    assert Path(folder) == install.home / "jlcpcb" / ("mine" if chosen else "")


@pytest.mark.parametrize("mode", [0o444, 0o000])
def test_a_lock_file_of_another_account_still_keeps_windows_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """Whoever can read it can lock it, and nobody goes on without."""
    not_root()
    install = Install(tmp_path).used()
    monkeypatch.setattr(user_data_module, "_LOCK_TIMEOUT_SECONDS", 0.0)
    moving = lock_file(install.data()._lock, "")
    install.data()._lock.chmod(mode)

    with pytest.raises(OSError, match="Try again"):
        install.data().move()
    moving.close()

    if mode:
        install.data().move()
        assert not install.data().waiting


def test_a_plugin_in_a_folder_that_is_read_only_still_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing can move out of it, so there is nothing to lock."""
    not_root()
    # What Windows says about every folder.
    monkeypatch.setattr(os, "access", lambda _path, _mode: True)
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    for folder in (install.plugin, install.plugin.parent):
        folder.chmod(0o555)
    try:
        data = install.data()
        assert data.move() is None
        assert data.databases == install.plugin / "jlcpcb"
        assert "The next start tries again" in data.problem
    finally:
        for folder in (install.plugin, install.plugin.parent):
            folder.chmod(0o755)
    assert contents(install.plugin) == before


def test_a_new_plugin_needs_no_lock(tmp_path: Path) -> None:
    """Its files are where nobody moves them from the start."""
    install = Install(tmp_path)
    install.data()._lock.mkdir()
    assert install.data().move() is None


class FailingStep:
    """Make one of the steps that change something on the drive fail."""

    def __init__(self, patch: pytest.MonkeyPatch, step: int, error: Any) -> None:
        self.step, self.error, self.count = step, error, 0
        self.taken: set[str] = set()
        for owner, name in (
            (os, "rename"),
            (os, "replace"),
            (Path, "mkdir"),
            (tempfile, "NamedTemporaryFile"),
            # The window has modules of its own.
            (sys.modules["user_data_tests.core.file_lock"], "_open_to_lock"),
            (sys.modules["user_data_tests.core.user_data"], "follow_moved_archives"),
        ):
            patch.setattr(owner, name, self.watched(name, getattr(owner, name)))

    def watched(self, name: str, real: Any) -> Any:
        """Return a function that does a step, unless it is the one to fail."""

        def run(*args: Any, **options: Any) -> Any:
            self.taken.add(name)
            self.count += 1
            if self.count == self.step:
                raise self.error(errno.EACCES, "denied")
            return real(*args, **options)

        return run


@pytest.mark.parametrize("own_rules", [False, True])
@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize("chosen", ["", "jlcpcb", "mine"])
@pytest.mark.parametrize("error", [PermissionError, KeyboardInterrupt])
def test_no_step_that_fails_hides_or_restores_anything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Any,
    chosen: str,
    by_hand: bool,
    own_rules: bool,
) -> None:
    """The window that is opening finds it all, and so do the next and an older one."""

    def used(root: Path) -> Install:
        """Save a preference and a hook, and delete a rule from an old archive."""
        install = Install(root)
        folder = install.plugin / "jlcpcb"
        path = {"": "", "jlcpcb": str(folder), "mine": str(folder / "mine")}[chosen]
        install.used(data_path=path)
        hook = install.kicad / "pre.py"
        if chosen == "mine":
            global_db = folder / "global.db"
            folder = folder / "mine"
            hook = folder / "pre.py"
            folder.mkdir()
            global_db.rename(folder / "global.db")
        hook.touch()
        settings = read_json(install.plugin / "settings.json")
        settings["hooks"]["pre_script"] = str(hook)
        write_json(install.plugin / "settings.json", settings)
        with closing(sqlite3.connect(folder / "rotations.db")) as con, con:
            con.execute("CREATE TABLE rotation (regex, correction)")
            con.execute("INSERT INTO rotation VALUES ('^DELETED', 90)")
        add_import_records(folder / "global.db")
        if by_hand:
            install.home.mkdir(parents=True)
            (install.plugin / "jlcpcb").rename(install.home / "jlcpcb")
            if hook.parent == folder:
                hook = install.home / "jlcpcb" / "mine" / "pre.py"
        return install

    def check_older(install: Install) -> None:
        """Check that an older version does not import again where it is sent to."""
        library = read_json(install.plugin / "settings.json")["library"]
        folder = Path(library["data_path"] or install.plugin / "jlcpcb")
        if (folder / "global.db").exists():
            finished, _ = import_records(folder / "global.db")
            assert record_key(folder, "rotations.db") in finished

    if own_rules:
        # The project has corrections of its own.
        (tmp_path / "jlcpcb").mkdir()
        with closing(sqlite3.connect(tmp_path / "jlcpcb" / "project.db")) as con, con:
            con.execute("CREATE TABLE correction (regex, rotation, offset_x, offset_y)")

    with load_correction_modules(names=("global_db",)) as loaded:
        monkeypatch.setattr(
            loaded.library.Library, "_start_initial_remote_corrections", MagicMock()
        )

        def look(window: Any) -> None:
            """Open the library, and check what the user has saved."""
            window.project_path = str(tmp_path)
            library = loaded.library.Library(window)
            user_data_module.release_databases(window._held_databases)
            assert library.get_part_preference("R_0603", "10k") == "C25804"
            assert Path(window.settings["hooks"]["pre_script"]).is_file()
            assert library.uses_global_correction_database() is not own_rules
            if not own_rules:
                with closing(sqlite3.connect(library.global_db_file)) as con:
                    rules = con.execute("SELECT regex FROM correction").fetchall()
                assert rules == []

        for step in range(1, 50):
            install = used(tmp_path / str(step))
            window = window_for(install, monkeypatch)
            with monkeypatch.context() as patch:
                steps = FailingStep(patch, step, error)
                try:
                    window.load_settings()
                except (KeyboardInterrupt, OSError):
                    window = None
            check_older(install)
            if window is not None:
                look(window)
                if window.settings_folder != install.home:
                    window.save_settings()
                    check_older(install)
            window = window_for(install, monkeypatch)
            window.load_settings()
            check_older(install)
            look(window)
            stays_there = chosen == "mine" and not by_hand
            assert (install.plugin / "jlcpcb").exists() is stays_there
            assert not install.data().waiting
            if steps.count < step:
                break
        assert step > (3 if by_hand else 5)
        assert "_open_to_lock" in steps.taken
        assert ("follow_moved_archives" in steps.taken) is not stays_there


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


@pytest.mark.parametrize("problem", ["", "in use", "leads into it"])
def test_the_log_says_when_the_databases_could_not_move(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    """The move is tried before the window has a log to show it in."""
    install = Install(tmp_path).used()
    if problem == "leads into it":
        settings = read_json(install.plugin / "settings.json")
        settings["library"]["data_path"] = str(install.plugin / "jlcpcb" / "mine")
        write_json(install.plugin / "settings.json", settings)
    window = window_for(install, monkeypatch)
    if problem == "in use":
        monkeypatch.setattr(
            user_data_module.os,
            "rename",
            MagicMock(side_effect=PermissionError(problem)),
        )
    window.load_settings()
    assert not caplog.records
    window.logger = logging.getLogger(__name__)
    monkeypatch.setattr(mainwindow, "Library", MagicMock())
    for unrelated in ("_invalidate_catalog_details", "_update_library_title"):
        monkeypatch.setattr(window, unrelated, MagicMock(), raising=False)

    window.init_library()

    assert problem in caplog.text
    assert (str(install.plugin) in caplog.text) is bool(problem)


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
