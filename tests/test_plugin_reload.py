"""After a PCM update in a running KiCad, the plugin asks for a restart (#956).

After the Plugin and Content Manager updates a plugin, KiCad reloads it
with LoadPluginModule from its pcbnew.py, which forgets the modules the
plugin's last load imported and imports the package again. plugin.py
imports the window only when its toolbar button runs, so KiCad keeps the
window module loaded before the update, and the new plugin.py would open
the old window. KiCad doesn't reload a PCB editor started on its own at
all, and there the old plugin.py would open the new window. KiCad also
reloads plugins whenever the Footprint Editor opens, when nothing has
changed.
"""

from collections.abc import Callable, Iterator
import importlib
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from tests.wx_harness import module, temporary_modules, wx_stubs

ROOT = Path(__file__).resolve().parents[1]
NAME = "_plugin_reload_test"

# The real stamp, as mainwindow.py records it; builds before #956 have none.
_STAMP = """
from .core.plugin_version import plugin_version

LOADED_VERSION = plugin_version()
"""

_WINDOW = """
{stamp}

# Bound to the backend loaded first, as the real window's imports are.
from . import kicad_backend

OPENED = []


class JLCPCBTools:
    def __init__(self, parent, **kwargs):
        OPENED.append(parent)

    def Center(self):
        pass

    def Show(self):
        pass
"""


def _install(plugins: Path, version: str, *, stamped: bool = True) -> None:
    """Replace the plugin with one version of it, as the PCM's update does."""
    package = plugins / NAME
    shutil.rmtree(package, ignore_errors=True)
    package.mkdir()
    for name in ("__init__.py", "plugin.py"):
        shutil.copy(ROOT / name, package / name)
    (package / "core").mkdir()
    shutil.copy(ROOT / "core" / "plugin_version.py", package / "core")
    shutil.copytree(
        ROOT / "kicad_backend",
        package / "kicad_backend",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (package / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    window = _WINDOW.format(stamp=_STAMP if stamped else "")
    (package / "mainwindow.py").write_text(window, encoding="utf-8")
    importlib.invalidate_caches()


def _editor() -> Any:
    """Return a PCB editor frame whose menu holds the plugin's one command."""
    command = SimpleNamespace(
        GetSubMenu=lambda: None,
        GetItemLabelText=lambda: "JLCPCB Tools",
        GetId=lambda: 71,
    )
    menu = SimpleNamespace(GetMenuItems=lambda: [command])
    return SimpleNamespace(
        IsBeingDeleted=lambda: False,
        GetMenuBar=lambda: SimpleNamespace(GetMenus=lambda: [(menu, "Tools")]),
    )


class _KiCad:
    """A running KiCad: its plugin loader, its registered actions, its messages."""

    def __init__(
        self, plugins: Path, load: Callable[[], None], registered: list[Any]
    ) -> None:
        self.plugins = plugins
        self.load = load
        self.registered = registered
        self.messages: list[str] = []

    def press_button(self) -> None:
        """Run the action the latest load registered, as the toolbar does."""
        self.registered[-1].Run()

    def opened(self) -> list[Any]:
        """Return the windows the loaded window module has opened."""
        return sys.modules[NAME + ".mainwindow"].OPENED


def _replica(plugins: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_KiCad]:
    """KiCad's LoadPluginModule, reduced to what it does to sys.modules.

    KiCad 7 to 10 share this code in their pcbnew.py. Doubles stand in
    for pcbnew and wx.
    """
    registered: list[Any] = []
    dependencies: dict[str, list[str]] = {}

    class ActionPlugin:
        def __init__(self) -> None:
            self.defaults()

        def defaults(self) -> None:
            """Let the real plugin's defaults override run."""

        def register(self) -> None:
            registered.append(self)

    def load() -> None:
        before = set(sys.modules)
        if NAME in dependencies:
            for dependency in dependencies[NAME]:
                sys.modules.pop(dependency, None)
            before = set(sys.modules)
        importlib.import_module(NAME)
        added = set(sys.modules) - before
        dependencies[NAME] = [name for name in added if name.startswith(NAME)]

    kicad = _KiCad(plugins, load, registered)
    board = SimpleNamespace(GetFileName=lambda: str(plugins / "reload.kicad_pcb"))
    doubles = {
        "pcbnew": module(
            "pcbnew",
            ActionPlugin=ActionPlugin,
            GetMajorMinorVersion=lambda: "10.0",
            GetBoard=lambda: board,
        ),
        **wx_stubs(
            submodules=(),
            MessageBox=lambda message, *_args: kicad.messages.append(message),
            GetTopLevelWindows=lambda: [_editor()],
        ),
    }
    with temporary_modules(doubles):
        yield kicad


def _kicad(plugins: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_KiCad]:
    """KiCad's own LoadPluginModule, with its registry kept to this test."""
    pcbnew = pytest.importorskip("pcbnew", reason="KiCad pcbnew is unavailable")
    wx = pytest.importorskip("wx", reason="KiCad's wxPython is unavailable")
    registered: list[Any] = []
    monkeypatch.setattr(pcbnew, "KICAD_PLUGINS", {})
    # KiCad's own list of action plugins is not readable from Python.
    monkeypatch.setattr(
        pcbnew.PYTHON_ACTION_PLUGINS, "register_action", registered.append
    )

    def load() -> None:
        monkeypatch.setattr(pcbnew, "NOT_LOADED_WIZARDS", "")
        monkeypatch.setattr(pcbnew, "FULL_BACK_TRACE", "")
        pcbnew.LoadPluginModule(str(plugins), NAME, NAME)
        assert pcbnew.FULL_BACK_TRACE == ""

    kicad = _KiCad(plugins, load, registered)
    board = SimpleNamespace(GetFileName=lambda: str(plugins / "reload.kicad_pcb"))
    monkeypatch.setattr(pcbnew, "GetBoard", lambda: board)
    monkeypatch.setattr(
        wx, "MessageBox", lambda message, *_args: kicad.messages.append(message)
    )
    monkeypatch.setattr(wx, "GetTopLevelWindows", lambda: [_editor()])
    yield kicad


@pytest.fixture(
    params=[
        pytest.param(_replica, id="replica"),
        pytest.param(_kicad, id="kicad", marks=pytest.mark.native_kicad),
    ]
)
def kicad(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_KiCad]:
    """Return a running KiCad whose plugins folder is empty."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setattr(sys, "path", [str(plugins), *sys.path])
    # Each version is written in the same second, which a cached .pyc misses.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    with temporary_modules({}, namespaces=(NAME,)):
        yield from request.param(plugins, monkeypatch)


RESTART = (
    "JLCPCB Tools new was installed while KiCad was running. Restart KiCad to use it."
)


@pytest.mark.parametrize("stamped", [True, False], ids=["stamped", "before-956"])
def test_an_update_in_a_running_kicad_asks_for_a_restart(
    kicad: _KiCad, stamped: bool
) -> None:
    """The window was opened once before the update, which loaded its module."""
    _install(kicad.plugins, "old", stamped=stamped)
    kicad.load()
    # As opening the window does; builds before #956 checked nothing.
    importlib.import_module(NAME + ".mainwindow")

    _install(kicad.plugins, "new")
    kicad.load()
    kicad.press_button()

    assert kicad.messages == [RESTART]
    assert kicad.opened() == []


def test_a_plugin_not_reloaded_after_an_update_asks_for_a_restart(
    kicad: _KiCad,
) -> None:
    """KiCad doesn't tell a PCB editor started on its own to reload plugins."""
    _install(kicad.plugins, "old")
    kicad.load()

    _install(kicad.plugins, "new")
    kicad.press_button()

    assert kicad.messages == [RESTART]
    # Importing the new window would bind it to the old plugin's modules.
    assert NAME + ".mainwindow" not in sys.modules


def test_refreshing_plugins_after_that_restart_message_opens_the_new_window(
    kicad: _KiCad,
) -> None:
    """Refresh Plugins reloads the plugin, and the window it opens matches it."""
    _install(kicad.plugins, "old")
    kicad.load()
    _install(kicad.plugins, "new")
    kicad.press_button()
    kicad.messages.clear()

    kicad.load()
    kicad.press_button()

    assert kicad.messages == []
    assert len(kicad.opened()) == 1
    window = sys.modules[NAME + ".mainwindow"]
    assert window.kicad_backend is sys.modules[NAME + ".kicad_backend"]


def test_a_reload_without_an_update_opens_the_window(kicad: _KiCad) -> None:
    """Opening the Footprint Editor reloads every plugin from unchanged files."""
    _install(kicad.plugins, "same")
    kicad.load()
    kicad.press_button()

    kicad.load()
    kicad.press_button()

    assert kicad.messages == []
    assert len(kicad.opened()) == 2


def test_the_window_module_records_the_version_it_was_loaded_from() -> None:
    """mainwindow.py records the stamp the window double above copies."""
    source = (ROOT / "mainwindow.py").read_text(encoding="utf-8").splitlines()
    for line in filter(None, _STAMP.splitlines()):
        assert line in source
