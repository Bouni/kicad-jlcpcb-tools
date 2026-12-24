"""The user's settings and databases must live where a plugin update spares them."""

from __future__ import annotations

from contextlib import nullcontext
import errno
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core import user_data as user_data_module
from core.file_lock import file_lock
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
        if Path(old) == source and Path(new).parent != source.parent:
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


def test_a_database_directory_the_user_chose_stays_theirs(tmp_path: Path) -> None:
    """The move is about the plugin's own folder only."""
    chosen = str(tmp_path / "my databases")
    install = Install(tmp_path).used(data_path=chosen)

    install.data().move()

    for folder in (install.plugin, install.home):
        assert read_json(folder / "settings.json")["library"]["data_path"] == chosen
    assert not (install.plugin / "jlcpcb").exists()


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


@pytest.mark.parametrize("interrupted", [False, True])
def test_moving_to_another_drive_copies_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    """Documents and KiCad's settings can be on different drives.

    An earlier attempt that was cut off can have left half a copy.
    """
    install = Install(tmp_path).used()
    if interrupted:
        for half in (install.home / "jlcpcb.partial", install.plugin / "jlcpcb.moved"):
            half.mkdir(parents=True)
            (half / "left over").write_bytes(b"half")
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
    assert not (install.home / "jlcpcb.partial").exists()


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

    def full(source: Path, target: Path) -> None:
        copytree(source, target)
        (target / "global.db").unlink()
        raise OSError(errno.ENOSPC, "No space left on device")

    data = install.data()
    with monkeypatch.context() as patch:
        patch.setattr(user_data_module.shutil, "copytree", full)
        data.move()

    assert "No space left on device" in caplog.text
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(data.databases) == databases
    assert not (install.home / "jlcpcb.partial").exists()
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
            if Path(new).parent == source.parent:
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

    assert data.waiting
    data.move()
    assert contents(install.home / "jlcpcb") == databases
    assert not source.exists()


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

    data = install.data()
    assert not data.waiting
    data.move()

    assert contents(data.databases) == databases
    assert contents(older) == {"corrections.db": b"older"}
    assert not caplog.records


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
    data.move()

    assert str(install.home) in caplog.text
    assert data.settings == install.plugin
    assert data.databases == install.plugin / "jlcpcb"
    assert contents(install.plugin) == before


def test_a_second_kicad_waits_for_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening on files another process is moving would lose what it writes next."""
    install = Install(tmp_path).used()
    before = contents(install.plugin)
    install.home.mkdir(parents=True)
    monkeypatch.setattr(user_data_module, "_LOCK_TIMEOUT_SECONDS", 0.0)

    with (
        file_lock(install.home / "settings.json.lock"),
        pytest.raises(TimeoutError, match="Try again"),
    ):
        install.data().move()

    assert contents(install.plugin) == before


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
    assert (install.plugin / "settings.json").read_bytes() == old

    reopened = window_for(install, monkeypatch)
    reopened.load_settings()
    assert reopened.settings["hooks"]["pre_script"] == "/home/me/other.py"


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
