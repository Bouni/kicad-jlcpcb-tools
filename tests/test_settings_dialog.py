"""Regression tests for the settings dialog's labels and setting controls.

``settings.py`` normally runs inside KiCad and imports wxPython at module load
time.  The shared harness loads it under a private synthetic package with a
fake ``wx`` whose controls record labels, values and selections, so the
dialog's real construction and change-handling code runs without a GUI.

Covers https://github.com/Bouni/kicad-jlcpcb-tools/issues/778: checkbox labels
must describe the behaviour when checked and never change with the state.
Legacy LCSC priority settings must not expose a competing mapping source.
"""

from itertools import zip_longest
import json
from pathlib import Path
import types
from typing import Any, Optional

import pytest

from .stock_test_support import board_row, stock_modules
from .test_settings_defaults import plugin_dir, shipped_defaults
from .test_settings_persistence import JLCPCBTools, mainwindow
from .wx_harness import attach_session, load, module, package_stubs, wx_stubs

_PACKAGE = "settings_dialog_tests"


class _FakeWidget:
    """Stand-in for the wx objects whose state these tests never inspect."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    def __getattr__(self, name):
        """Answer wx-style method calls with a no-op, and nothing else."""
        if name[:1].isupper():
            return lambda *_args, **_kwargs: None
        raise AttributeError(name)


# Everything settings.py builds that these tests do not look at.  Naming them
# keeps the fake wx strict: a name that is not here and not a control below
# raises AttributeError rather than quietly becoming callable.
_INERT = (
    "AcceleratorEntry",
    "AcceleratorTable",
    "BoxSizer",
    "Button",
    "Colour",
    "DefaultPosition",
    "DefaultSize",
    "DirPickerCtrl",
    "FilePickerCtrl",
    "FlexGridSizer",
    "MemoryDC",
    "NewId",
    "NullBitmap",
    "Pen",
    "Size",
    "SpinCtrl",
    "StaticBoxSizer",
    "ToolTip",
)


class _FakeBitmap:
    """Bitmap stand-in that remembers which icon file it was loaded from."""

    def __init__(self, filename):
        self.filename = filename

    def ConvertToImage(self):
        return self

    def ConvertToBitmap(self):
        return _FakeBitmap(self.filename)

    def GetSize(self):
        return (24, 24)


class _Control:
    """Strict base for controls whose state the tests inspect."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.name = kwargs.get("name", "")
        self.tooltip = None
        self.handler = None

    def GetName(self):
        return self.name

    def SetToolTip(self, tooltip):
        self.tooltip = tooltip

    def Bind(self, _event_type, handler):
        self.handler = handler


class _CheckBox(_Control):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.label = kwargs.get("label", "")
        self.value = False
        self.enabled = True

    def SetLabel(self, label):
        self.label = label

    def GetLabel(self):
        return self.label

    def SetValue(self, value):
        self.value = bool(value)

    def GetValue(self):
        return self.value

    def Enable(self, enable=True):
        self.enabled = bool(enable)

    def Disable(self):
        self.enabled = False

    def IsEnabled(self):
        return self.enabled


class _ComboBox(_Control):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.choices = list(kwargs.get("choices", []))
        self.value = kwargs.get("value", "")

    def SetStringSelection(self, text):
        if text not in self.choices:
            return False
        self.value = text
        return True

    def GetStringSelection(self):
        return self.value

    def GetValue(self):
        return self.value


class _StaticText(_Control):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.label = kwargs.get("label", "")

    def GetLabel(self):
        return self.label


class _StaticBitmap(_Control):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bitmap = args[2] if len(args) > 2 else kwargs.get("bitmap")

    def SetBitmap(self, bitmap):
        self.bitmap = bitmap


class _Dialog(_FakeWidget):
    """wx.Dialog stand-in whose window methods are all no-ops."""


def _load_settings_module() -> types.ModuleType:
    """Load settings.py with deterministic stubs for its GUI dependencies."""
    library_config = types.SimpleNamespace(display_name="Full Library - All Parts")
    stubs = package_stubs(_PACKAGE, ("bom_estimation",))
    stubs.update(
        wx_stubs(
            submodules=(),
            Dialog=_Dialog,
            CheckBox=_CheckBox,
            ComboBox=_ComboBox,
            StaticText=_StaticText,
            StaticBitmap=_StaticBitmap,
            posted_events=[],
            **dict.fromkeys(_INERT, _FakeWidget),
        )
    )
    wx = stubs["wx"]
    wx.PostEvent = lambda target, event: wx.posted_events.append((target, event))
    stubs.update(
        {
            f"{_PACKAGE}.bom_estimation.help_text": module(
                f"{_PACKAGE}.bom_estimation.help_text",
                show_bom_estimator_help=lambda *_args, **_kwargs: None,
            ),
            f"{_PACKAGE}.dblib": module(
                f"{_PACKAGE}.dblib", LIBRARY_CONFIGS={"current-parts": library_config}
            ),
            f"{_PACKAGE}.helpers": module(
                f"{_PACKAGE}.helpers",
                HighResWxSize=lambda _window, size: size,
                loadBitmapScaled=lambda filename, *_a, **_k: _FakeBitmap(filename),
            ),
        }
    )
    stubs[f"{_PACKAGE}.events"] = load(_PACKAGE, "events", stubs)
    return load(_PACKAGE, "settings", stubs)


settings = _load_settings_module()
SettingsDialog = settings.SettingsDialog
_wx = settings.wx

# Checkbox attribute on the dialog -> (settings section, settings key).
_BOOLEAN_SETTINGS = {
    "fill_zones_setting": ("gerber", "fill_zones"),
    "skip_stub_review_setting": ("impedance", "skip_stub_review"),
    "force_drc_setting": ("gerber", "force_drc"),
    "plot_values_setting": ("gerber", "plot_values"),
    "plot_references_setting": ("gerber", "plot_references"),
    "subtract_mask_from_silk_setting": ("gerber", "subtract_mask_from_silk"),
    "lcsc_bom_cpl_setting": ("gerber", "lcsc_bom_cpl"),
    "bom_manufacturer_columns_setting": ("gerber", "bom_manufacturer_columns"),
    "order_number_setting": ("general", "order_number"),
    "simplify_stock_setting": ("general", "simplify_stock"),
    "stock_concern_setting": ("highlighting", "stock_concern"),
    "highlight_matches_setting": ("highlighting", "matches"),
    "jlcfootprint_enabled_setting": ("jlcfootprint", "enabled"),
    "jlcfootprint_exact_origin_setting": ("jlcfootprint", "exact_origin"),
    "bom_estimator_show_setting": ("general", "bom_estimator_show"),
    "part_preferences_remember_lcsc_assignments_setting": (
        "part_preferences",
        "remember_lcsc_assignments",
    ),
    "part_preferences_fill_empty_lcsc_assignments_on_open_setting": (
        "part_preferences",
        "fill_empty_lcsc_assignments_on_open",
    ),
}

# Every label describes what happens when the box is checked.
_EXPECTED_LABELS = {
    "fill_zones_setting": "Fill zones",
    "skip_stub_review_setting": "Skip covered-stub images during impedance review",
    "force_drc_setting": (
        "Force DRC check before Gerber export (saves board and fills zones)"
    ),
    "plot_values_setting": "Plot values on silkscreen",
    "plot_references_setting": "Plot references on silkscreen",
    "subtract_mask_from_silk_setting": "Subtract soldermask from silkscreen",
    "lcsc_bom_cpl_setting": "Add parts without LCSC number to BOM/CPL",
    "bom_manufacturer_columns_setting": "Add manufacturer and MPN columns to BOM",
    "order_number_setting": "Check for an order/serial number placeholder on export",
    "highlight_matches_setting": "Highlight search matches",
    "simplify_stock_setting": "Simplify stock",
    "stock_concern_setting": "Highlight stock concern",
    "jlcfootprint_enabled_setting": "Use JLC footprint data for rotations",
    "jlcfootprint_exact_origin_setting": "Place parts at JLC's package origin",
    "bom_estimator_show_setting": "Show BOM cost estimator",
    "part_preferences_remember_lcsc_assignments_setting": "Remember my part preferences",
    "part_preferences_fill_empty_lcsc_assignments_on_open_setting": (
        "Parts preferences fill in empty LCSC assignments"
    ),
}


@pytest.fixture(autouse=True)
def _clear_posted_events():
    """Start every test with an empty record of posted UpdateSetting events."""
    del _wx.posted_events[:]


def _settings(flag: bool) -> dict[str, dict[str, Any]]:
    """Return a settings dict with every boolean checkbox setting set to ``flag``."""
    settings_dict = {
        "gerber": {},
        "general": {},
        "highlighting": {},
        "impedance": {},
        "jlcfootprint": {},
        "part_preferences": {},
        "library": {"selected_library": "current-parts", "data_path": ""},
        "hooks": {"pre_script": "", "post_script": "", "timeout_seconds": 30},
    }
    for section, key in _BOOLEAN_SETTINGS.values():
        settings_dict[section][key] = flag
    return settings_dict


def _dialog(settings_dict):
    """Construct the dialog against a fake main window holding ``settings_dict``."""
    parent = types.SimpleNamespace(
        window=object(),
        scale_factor=1.0,
        settings=settings_dict,
        library=types.SimpleNamespace(datadir="/data"),
    )
    return SettingsDialog(parent)


def _fire(control):
    """Invoke the change handler bound to ``control``; return the posted events."""
    before = len(_wx.posted_events)
    control.handler(types.SimpleNamespace(GetEventObject=lambda: control))
    return [event for _target, event in _wx.posted_events[before:]]


@pytest.mark.parametrize("attribute", sorted(_EXPECTED_LABELS))
def test_checkbox_label_is_static_and_describes_checked_behaviour(attribute):
    """A label must read the same whether the setting is on or off."""
    expected = _EXPECTED_LABELS[attribute]

    labels = {
        flag: getattr(_dialog(_settings(flag)), attribute).GetLabel()
        for flag in (True, False)
    }

    assert labels == {True: expected, False: expected}


@pytest.mark.parametrize("priority", [None, True, False])
def test_legacy_lcsc_priority_is_ignored(priority: Optional[bool]) -> None:
    """Old JSON values are tolerated without offering another mapping source."""
    settings_dict = _settings(True)
    if priority is not None:
        settings_dict["general"]["lcsc_priority"] = priority

    dialog = _dialog(settings_dict)
    assert not hasattr(dialog, "lcsc_priority_setting")
    assert not hasattr(dialog, "lcsc_priority_image")
    assert not _wx.posted_events

    dialog.order_number_setting.SetValue(False)
    events = _fire(dialog.order_number_setting)

    assert [(event.section, event.setting, event.value) for event in events] == [
        ("general", "order_number", False)
    ]
    assert settings_dict["general"].get("lcsc_priority") is priority


@pytest.mark.parametrize("tented", [True, False])
def test_a_stored_tent_vias_choice_survives_saving_another_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tented: bool
) -> None:
    """The dialog offers no Tent vias box, and keeps an older plugin's choice.

    The setting never reached KiCad's plot options. Saving another setting
    writes the stored choice back as it was.
    """
    monkeypatch.setattr(mainwindow, "PLUGIN_PATH", str(tmp_path))
    stored = shipped_defaults()
    stored["gerber"]["tented_vias"] = tented
    plugin_dir(tmp_path, shipped_defaults(), stored)
    window = attach_session(object.__new__(JLCPCBTools))
    window.window = object()
    window.scale_factor = 1.0
    window.library = types.SimpleNamespace(datadir="/data")
    window.load_settings()

    dialog = SettingsDialog(window)
    assert not hasattr(dialog, "tented_vias_setting")
    assert not hasattr(dialog, "tented_vias_image")
    control = dialog.plot_values_setting
    control.SetValue(not stored["gerber"]["plot_values"])
    (event,) = _fire(control)
    window.update_settings(event)

    expected = json.loads(json.dumps(stored))
    expected["gerber"]["plot_values"] = not stored["gerber"]["plot_values"]
    saved = tmp_path / "settings.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == expected


class _GridRecorder(_FakeWidget):
    """FlexGridSizer stand-in that keeps its cells, an empty cell as None."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cells = []

    def Add(self, item, *_args, **_kwargs):
        self.cells.append(item)

    def AddSpacer(self, _size):
        self.cells.append(None)


def test_settings_grid_includes_stub_review_and_final_half_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin all neighbours after stub-review insertion, including the final half row."""
    grids = []

    def record(*args: Any, **kwargs: Any) -> _GridRecorder:
        grids.append(_GridRecorder(*args, **kwargs))
        return grids[-1]

    monkeypatch.setattr(_wx, "FlexGridSizer", record)
    dialog = _dialog(_settings(True))
    (grid,) = (g for g in grids if dialog.fill_zones_setting in g.cells)
    names = {id(value): name for name, value in vars(dialog).items()}
    controls = [
        "empty" if cell is None else names.get(id(cell), "sizer")
        for cell in grid.cells[1::2]
    ]

    assert grid.args == (0, 4, 0, 0)
    assert len(grid.cells) == 2 * len(controls)
    assert list(zip_longest(controls[0::2], controls[1::2], fillvalue="empty")) == [
        ("fill_zones_setting", "skip_stub_review_setting"),
        ("force_drc_setting", "plot_values_setting"),
        ("plot_references_setting", "subtract_mask_from_silk_setting"),
        ("lcsc_bom_cpl_setting", "order_number_setting"),
        ("bom_manufacturer_columns_setting", "highlight_matches_setting"),
        ("simplify_stock_setting", "stock_concern_setting"),
        ("jlcfootprint_enabled_setting", "jlcfootprint_exact_origin_setting"),
        ("sizer", "sizer"),
        ("sizer", "empty"),
    ]


def test_the_package_origin_can_only_be_chosen_with_the_footprint_check() -> None:
    """Its box follows the check's, and keeps its own choice while it is greyed out."""
    settings_dict = _settings(True)
    settings_dict["jlcfootprint"]["enabled"] = False
    dialog = _dialog(settings_dict)
    origin = dialog.jlcfootprint_exact_origin_setting
    assert (origin.GetValue(), origin.IsEnabled()) == (True, False)

    dialog.jlcfootprint_enabled_setting.SetValue(True)
    _fire(dialog.jlcfootprint_enabled_setting)
    assert (origin.GetValue(), origin.IsEnabled()) == (True, True)


def test_the_footprint_check_ships_turned_off() -> None:
    """A new installation places parts by the correction rules until the user chooses."""
    shipped = shipped_defaults()["jlcfootprint"]
    assert (shipped["enabled"], shipped["exact_origin"]) == (False, False)


def test_the_footprint_check_is_off_in_older_settings() -> None:
    """Settings saved before it existed turn nothing on."""
    settings_dict = _settings(True)
    del settings_dict["jlcfootprint"]
    dialog = _dialog(settings_dict)
    assert not dialog.jlcfootprint_enabled_setting.GetValue()
    assert not dialog.jlcfootprint_exact_origin_setting.GetValue()


def test_force_drc_forces_and_disables_fill_zones():
    """Forcing DRC pins fill zones on; releasing it re-enables the checkbox."""
    settings_dict = _settings(True)
    settings_dict["gerber"]["fill_zones"] = False
    dialog = _dialog(settings_dict)
    fill_zones = dialog.fill_zones_setting

    assert (fill_zones.GetValue(), fill_zones.IsEnabled()) == (True, False)

    dialog.force_drc_setting.SetValue(False)
    _fire(dialog.force_drc_setting)

    assert fill_zones.IsEnabled()


def test_enabling_force_drc_also_persists_fill_zones():
    """Turning forced DRC on posts fill_zones=True before force_drc=True."""
    dialog = _dialog(_settings(False))

    dialog.force_drc_setting.SetValue(True)
    events = _fire(dialog.force_drc_setting)

    assert [(e.section, e.setting, e.value) for e in events] == [
        ("gerber", "fill_zones", True),
        ("gerber", "force_drc", True),
    ]


@pytest.mark.parametrize("attribute", _BOOLEAN_SETTINGS)
@pytest.mark.parametrize("enabled", [False, True])
def test_boolean_controls_load_and_dispatch_settings(
    attribute: str, enabled: bool
) -> None:
    """Each checkbox loads its saved state and dispatches its own setting."""
    settings_dict = _settings(not enabled)
    if attribute == "fill_zones_setting":
        settings_dict["gerber"]["force_drc"] = False
    dialog = _dialog(settings_dict)
    control = getattr(dialog, attribute)
    section, key = _BOOLEAN_SETTINGS[attribute]
    assert control.GetValue() is not enabled
    assert _wx.posted_events == []

    control.SetValue(enabled)
    events = _fire(control)

    assert control.GetValue() is enabled
    assert control.GetLabel() == _EXPECTED_LABELS[attribute]
    assert all(target is dialog.parent for target, _event in _wx.posted_events)
    expected = [(section, key, enabled)]
    if attribute == "force_drc_setting" and enabled:
        expected.insert(0, ("gerber", "fill_zones", True))
    assert [(event.section, event.setting, event.value) for event in events] == expected


@pytest.mark.parametrize(
    "existing", [None, {}], ids=["missing-section", "empty-section"]
)
def test_part_preferences_default_to_enabled_in_dialog(
    existing: Optional[dict[str, bool]],
) -> None:
    """Opening older settings enables missing options without emitting changes."""
    settings_dict = _settings(True)
    settings_dict.pop("part_preferences")
    if existing is not None:
        settings_dict["part_preferences"] = existing
    dialog = _dialog(settings_dict)

    assert dialog.part_preferences_remember_lcsc_assignments_setting.GetValue() is True
    assert (
        dialog.part_preferences_fill_empty_lcsc_assignments_on_open_setting.GetValue()
        is True
    )
    assert _wx.posted_events == []


def test_preference_settings_remain_editable_when_library_bootstrap_fails() -> None:
    """The real Settings constructor must work before a Library is available."""
    parent = types.SimpleNamespace(
        window=object(),
        scale_factor=1.0,
        settings=_settings(True),
        library=None,
    )
    dialog = SettingsDialog(parent)
    control = dialog.part_preferences_fill_empty_lcsc_assignments_on_open_setting
    assert control.GetValue() is True
    control.SetValue(False)
    events = _fire(control)
    assert len(events) == 1
    assert vars(events[0]) == {
        "section": "part_preferences",
        "setting": "fill_empty_lcsc_assignments_on_open",
        "value": False,
    }


def test_simplify_stock_missing_setting_defaults_on_without_posting_event() -> None:
    """Old settings render the enabled default before migration or user interaction."""
    settings_dict = _settings(True)
    settings_dict["general"].pop("simplify_stock")
    dialog = _dialog(settings_dict)
    assert dialog.simplify_stock_setting.GetValue() is True
    assert _wx.posted_events == []


@pytest.mark.parametrize("enabled", [False, True])
def test_simplify_stock_event_updates_display_persists_and_reopens(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """A real checkbox event changes the real model and survives dialog reopening."""
    monkeypatch.setattr(mainwindow, "PLUGIN_PATH", str(tmp_path))
    with stock_modules() as modules:
        parent = attach_session(object.__new__(JLCPCBTools))
        parent.window = object()
        parent.scale_factor = 1.0
        parent.settings = _settings(not enabled)
        parent.library = types.SimpleNamespace(datadir="/data")
        parent.partlist_data_model = modules.datamodel.PartListDataModel(
            1.0, simplify_stock=not enabled
        )
        parent.partlist_data_model.AddEntry(board_row("R1", "22095"))
        refreshes = []
        parent.footprint_list = types.SimpleNamespace(
            Refresh=lambda: refreshes.append(True)
        )
        dialog = SettingsDialog(parent)
        control = dialog.simplify_stock_setting
        assert control.GetValue() is not enabled
        control.SetValue(enabled)
        events = _fire(control)
        assert len(events) == 1
        parent.update_settings(events[0])

        model = parent.partlist_data_model
        assert model.GetValue(model.data[0], model.columns["STOCK_COL"]) == (
            "22 k" if enabled else "22095"
        )
        assert model.get_all()[0][model.columns["STOCK_COL"]] == "22095"
        parent.settings = {}
        parent.load_settings()
        assert SettingsDialog(parent).simplify_stock_setting.GetValue() is enabled


def test_bom_manufacturer_columns_default_off_then_save_and_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old document gets the shipped off default; ticking the box persists across reopen."""
    monkeypatch.setattr(mainwindow, "PLUGIN_PATH", str(tmp_path))
    old = shipped_defaults()
    del old["gerber"]["bom_manufacturer_columns"]
    plugin_dir(tmp_path, shipped_defaults(), old)
    saved = tmp_path / "settings.json"

    def stored_flag() -> object:
        """Read the setting from the file itself, not from any window's memory."""
        return json.loads(saved.read_text(encoding="utf-8"))["gerber"][
            "bom_manufacturer_columns"
        ]

    def open_window() -> Any:
        """Reload the settings as a freshly opened main window does."""
        window = attach_session(object.__new__(JLCPCBTools))
        window.window = object()
        window.scale_factor = 1.0
        window.library = types.SimpleNamespace(datadir="/data")
        window.load_settings()
        return window

    parent = open_window()
    assert parent.settings["gerber"]["bom_manufacturer_columns"] is False
    assert stored_flag() is False
    dialog = SettingsDialog(parent)
    control = dialog.bom_manufacturer_columns_setting
    assert control.GetValue() is False

    control.SetValue(True)
    (event,) = _fire(control)
    parent.update_settings(event)

    assert (event.section, event.setting, event.value) == (
        "gerber",
        "bom_manufacturer_columns",
        True,
    )
    assert stored_flag() is True
    reopened = open_window()
    assert reopened.settings["gerber"]["bom_manufacturer_columns"] is True
    assert SettingsDialog(reopened).bom_manufacturer_columns_setting.GetValue() is True
