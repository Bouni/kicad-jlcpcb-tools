"""The details dialog in real wx: what it shows, draws and passes on."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .jlcfootprint_detail_support import look_closer
from .jlcfootprint_fetch_support import led, sot23
from .jlcfootprint_support import recorded
from .native_wx_support import pump, run_native, wait_until
from .wx_harness import load_siblings

pytestmark = pytest.mark.native_wx

BARE = (255, 255, 0)  # what the drawing is painted on here, a colour it does not have


class _Footprints:
    """The session's side: it does what it is asked, and says so."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.asked: list[tuple[Any, ...]] = []
        self.options: dict[str, Any] = {}

    def read(self) -> Any:
        """Return the part as the last request left it."""
        return look_closer(
            self.folder,
            replace(sot23("Q1"), key="key of Q1"),
            recorded("C2132"),
            others=[sot23("Q2")],
            **self.options,
        )

    def set_override(self, part: Any, turn: Any, note: str = "") -> SimpleNamespace:
        self.asked.append((part.key, turn, note))
        self.options = {} if turn is None else {"turn": turn, "note": note}
        return SimpleNamespace(ok=True, messages=(f"turn {turn}",))

    def refetch(self, keys: list[str]) -> SimpleNamespace:
        self.asked.append(("fetch", *keys))
        return SimpleNamespace(ok=False, messages=("fetch",))


@pytest.fixture
def opened(tmp_path: Path) -> Iterator[Callable[..., None]]:
    """Open the dialog on a SOT-23 and run a check on it while it is shown."""
    if os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1":
        pytest.skip("native wx checks require an enabled desktop session")
    wx = pytest.importorskip("wx")

    def run(
        check: Callable[[SimpleNamespace], None],
        settings: Any = None,
        **options: Any,
    ) -> None:
        footprints = _Footprints(tmp_path)
        footprints.options = options
        settings = {} if settings is None else settings

        def show(frame: Any, _wx: Any) -> None:
            log: list[str] = []
            dialog = modules["footprint_details_dialog"].FootprintDetailsDialog(
                frame,
                footprints,
                footprints.read,
                footprints.read(),
                log.extend,
                settings,
            )
            try:
                dialog.Show()
                pump(wx)
                check(
                    SimpleNamespace(
                        wx=wx, dialog=dialog, footprints=footprints, log=log
                    )
                )
            finally:
                dialog.Destroy()

        run_native(show)

    with load_siblings(
        "_footprint_details_native", ("footprint_details_dialog",), {}
    ) as modules:
        yield run


def _press(ui: SimpleNamespace, button: Any) -> None:
    """Press a button that can be pressed."""
    assert button.IsEnabled()
    button.ProcessEvent(ui.wx.CommandEvent(ui.wx.wxEVT_BUTTON, button.GetId()))


def _texts(window: Any) -> list[str]:
    """Return the label of every text in a window."""
    return [child.GetLabel() for child in window.GetChildren()]


def test_the_user_sets_a_turn_and_takes_it_back(opened: Callable[..., None]) -> None:
    """The dialog passes it on, and shows what became of it once the window says so."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        assert dialog.GetTitle() == "Q1 · C2132"
        assert dialog.summary.GetLabel().startswith("✓ Turned 180° to match")
        assert dialog.angle.GetValue() == "180"
        assert "Q2" in dialog.scope.GetLabel()
        assert "Q2" in dialog.scope.GetToolTipText()
        assert not dialog.clear_button.IsEnabled()

        for text in ("", "quarter", "22.5"):
            dialog.angle.SetValue(text)
            assert not dialog.set_button.IsEnabled()
        dialog.angle.SetValue("90")
        dialog.note.SetValue(" by the datasheet ")
        _press(ui, dialog.set_button)
        assert ui.footprints.asked == [("key of Q1", 90, "by the datasheet")]
        assert ui.log == ["turn 90"]
        dialog.refresh()
        assert (dialog.angle.GetValue(), dialog.note.GetValue()) == (
            "90",
            "by the datasheet",
        )

        # The window tells it, as after an answer of EasyEDA's.
        dialog.note.SetValue("still typing")
        dialog.refresh()
        assert dialog.summary.GetLabel().startswith("✓ Turned 90° as you set it.")
        assert "Your note: by the datasheet" in dialog.summary.GetLabel()
        assert dialog.note.GetValue() == "still typing"

        _press(ui, dialog.clear_button)
        dialog.refresh()
        assert ui.footprints.asked[1:] == [("key of Q1", None, "")]
        assert (dialog.angle.GetValue(), dialog.note.GetValue()) == ("180", "")
        assert not dialog.clear_button.IsEnabled()
        _press(ui, dialog.refetch_button)
        assert ui.footprints.asked[2:] == [("fetch", "key of Q1")]
        assert dialog.scope.GetLabel().startswith("That did not work")

    opened(check)


def test_the_rotation_offered_follows_the_part_until_one_is_entered(
    opened: Callable[..., None],
) -> None:
    """Else the turn of the moment the dialog was opened could be set by mistake."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        dialog.note.SetValue("seen in the preview")
        ui.footprints.options = {"turn": 270}
        dialog.refresh()
        assert (dialog.angle.GetValue(), dialog.note.GetValue()) == (
            "270",
            "seen in the preview",
        )
        dialog.angle.SetValue("45")
        ui.footprints.options = {}
        dialog.refresh()
        assert dialog.angle.GetValue() == "45"

    opened(check)


def test_a_field_with_the_focus_is_filled_and_not_typed_in(
    opened: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A combo box on macOS reports both alike, as ``SetValue`` does everywhere."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        monkeypatch.setattr(dialog.angle, "ChangeValue", dialog.angle.SetValue)
        for turn in (270, 90):
            ui.footprints.options = {"turn": turn}
            dialog.refresh()
            assert dialog.angle.GetValue() == str(turn)
        enter = ui.wx.CommandEvent(ui.wx.wxEVT_TEXT_ENTER, dialog.angle.GetId())
        enter.SetEventObject(dialog.angle)
        dialog.angle.ProcessEvent(enter)
        assert ui.footprints.asked == []

    opened(check)


def test_a_failure_is_told_until_something_works(opened: Callable[..., None]) -> None:
    """Answers for other parts go on arriving, and the log can lie behind the dialog."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        _press(ui, dialog.refetch_button)
        dialog.refresh()
        assert dialog.scope.GetLabel().startswith("That did not work")
        dialog.angle.SetValue("90")
        _press(ui, dialog.set_button)
        assert "Q2" in dialog.scope.GetLabel()

    opened(check)


def test_the_legend_gives_the_grid_that_is_drawn(opened: Callable[..., None]) -> None:
    """How wide it is depends on the size of the drawing."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        grids = set()
        smallest = tuple(dialog.GetMinSize())
        for size in (smallest, (2 * smallest[0], smallest[1]), smallest):
            dialog.SetSize(*size)
            pump(ui.wx)
            assert dialog.legend.GetLabel() == dialog.canvas.overlay().legend
            grids.add(dialog.legend.GetLabel().partition(".")[0])
        assert len(grids) > 1

    opened(check)


def test_an_ampersand_is_shown(opened: Callable[..., None]) -> None:
    """In a label it marks a key to press, and is not drawn."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        ui.footprints.options = {"turn": 90, "note": "checked by R&D"}
        dialog.refresh()
        assert "Your note: checked by R&D" in dialog.summary.GetLabelText()
        dialog._add_facts("More", [("Pins", "1 = P&C")])
        assert "1 = P&C" in [
            child.GetLabelText() for child in dialog.facts_panel.GetChildren()
        ]

    opened(check)


def test_the_summary_is_of_the_moment_even_without_a_width_to_fill(
    opened: Callable[..., None],
) -> None:
    """A window that is still being placed can be next to nothing wide."""

    def check(ui: SimpleNamespace) -> None:
        for width in (0, 2):
            ui.footprints.options = {"turn": 90 + width}
            ui.dialog.GetClientSize = lambda width=width: ui.wx.Size(width, 1)
            ui.dialog.refresh()
            assert f"Turned {90 + width}° as you" in ui.dialog.summary.GetLabel()

    opened(check)


@pytest.mark.parametrize("field", ["angle", "note"])
def test_enter_sets_the_rotation_that_was_entered(
    opened: Callable[..., None], field: str
) -> None:
    """In a field left alone it does nothing, and it never closes the dialog on an entry."""

    def check(ui: SimpleNamespace) -> None:
        wx, dialog = ui.wx, ui.dialog
        control = getattr(dialog, field)

        def enter() -> list[Any]:
            event = wx.CommandEvent(wx.wxEVT_TEXT_ENTER, control.GetId())
            event.SetEventObject(control)
            assert control.ProcessEvent(event), "the default button would get it"
            return ui.footprints.asked

        assert enter() == []
        dialog.angle.SetValue("22.5")
        assert enter() == []
        dialog.angle.SetValue("45")
        assert enter() == [("key of Q1", 45, "")]

    opened(check)


def test_what_was_typed_is_not_meant_for_another_part(
    opened: Callable[..., None], tmp_path: Path
) -> None:
    """A fetch reads the board, where the footprint can have another number by now."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        dialog.angle.SetValue("90")
        dialog.note.SetValue("by the datasheet")
        changed = look_closer(
            tmp_path,
            replace(sot23("Q1", lcsc="C2286"), key="key of Q1"),
            recorded("C2286"),
        )
        dialog._read = lambda: changed
        dialog.refresh()
        assert dialog.GetTitle() == "Q1 · C2286"
        assert dialog.angle.GetValue() == str(changed.turn) != "90"
        assert dialog.note.GetValue() == ""

    opened(check)


def test_each_field_follows_its_label(opened: Callable[..., None]) -> None:
    """Windows' screen readers name a field by the text that was made just before it."""

    def check(ui: SimpleNamespace) -> None:
        before = [
            field.GetPrevSibling().GetLabel()
            for field in (ui.dialog.angle, ui.dialog.note)
        ]
        assert before == ["Set the rotation yourself:", "Note:"]

    opened(check)


def test_a_part_that_can_no_longer_be_read_stays_as_it_was(
    opened: Callable[..., None],
) -> None:
    """The user can still read it, and close the dialog."""

    def check(ui: SimpleNamespace) -> None:
        before = ui.dialog.summary.GetLabel()
        ui.dialog._read = lambda: None
        ui.dialog.refresh()
        assert ui.dialog.summary.GetLabel() == before

    opened(check)


def test_the_facts_are_there_in_full(opened: Callable[..., None]) -> None:
    """One that is too long for its line has the rest in its tip."""

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        texts = _texts(dialog.facts_panel)
        for heading in ("Your footprint", "JLC's footprint", "Comparison"):
            assert heading in texts
        for child in dialog.facts_panel.GetChildren():
            if child.GetLabel() == "SOT-23-3_L2.9-W1.6-P1.90-LS2.8-BR":
                assert child.GetToolTipText() == child.GetLabel()
                break
        else:
            pytest.fail("JLC's footprint is not named")
        # Every time it is filled again, the old texts go.
        dialog.refresh()
        pump(ui.wx)
        assert _texts(dialog.facts_panel) == texts
        ui.dialog.SetSize(ui.dialog.GetMinSize())
        pump(ui.wx)
        panel = dialog.facts_panel
        assert panel.GetVirtualSize().height >= dialog.facts.GetMinSize().height

    opened(check)


def _painted(ui: SimpleNamespace, x: float, y: float) -> tuple[int, ...]:
    """Return the colour the drawing has at a point of the canvas."""
    wx, canvas = ui.wx, ui.dialog.canvas
    bitmap = wx.Bitmap(*canvas.GetClientSize())
    dc = wx.MemoryDC(bitmap)
    dc.SetBackground(wx.Brush(wx.Colour(*BARE)))
    dc.Clear()
    draw = type(ui.dialog).__init__.__globals__["draw"]
    draw(dc, canvas.overlay().shapes)
    dc.SelectObject(wx.NullBitmap)
    image = bitmap.ConvertToImage()
    at = (round(x), round(y))
    return image.GetRed(*at), image.GetGreen(*at), image.GetBlue(*at)


def test_a_switched_layer_is_drawn(opened: Callable[..., None]) -> None:
    """JLC's pads are filled and yours only outlined, each with a switch of its own."""

    def check(ui: SimpleNamespace) -> None:
        wx, dialog = ui.wx, ui.dialog
        canvas = dialog.canvas
        first = next(
            shape
            for shape in canvas.overlay().shapes
            if (shape.role, shape.layer) == ("pad", "jlc")
        )
        ((x, y, radius),) = (
            shape.at
            for shape in canvas.overlay().shapes
            if (shape.role, shape.layer) == ("pin1", "jlc")
        )
        red, green, blue = _painted(ui, x - radius, y)
        assert min(red, blue) > green + 100, "JLC's pin 1 is magenta"
        # Clear of the marks in the middle of the pad.
        x = first.at[0] + (first.at[4] - first.at[0]) * 0.2
        y = first.at[1] + (first.at[5] - first.at[1]) * 0.2
        assert _painted(ui, x, y) != BARE
        assert "JLC's a magenta ring" in dialog.legend.GetLabel()
        for shown in (False, True):
            box = dialog.layer_boxes["jlc"]
            box.SetValue(shown)
            event = wx.CommandEvent(wx.wxEVT_CHECKBOX, box.GetId())
            event.SetInt(int(shown))
            box.ProcessEvent(event)
            assert (_painted(ui, x, y) != BARE) is shown
            assert ("JLC's a magenta ring" in dialog.legend.GetLabel()) is shown

    opened(check)


def test_the_marks_are_explained_in_full(
    opened: Callable[..., None], tmp_path: Path
) -> None:
    """At the smallest size, too, and with the line that a free shape adds."""
    # An LED has every mark there is.
    plain = look_closer(tmp_path, led("D1"), recorded("C2286"))
    pads = tuple(pad._replace(shape="custom") for pad in plain.part.pads)
    free = replace(plain, part=replace(plain.part, pads=pads))

    def check(ui: SimpleNamespace) -> None:
        dialog, legend = ui.dialog, ui.dialog.legend
        dialog.SetSize(dialog.GetMinSize())

        def show(detail: Any) -> int:
            """Show a part, and return how high its drawing is then."""
            dialog._read = lambda: detail
            dialog.refresh()
            pump(ui.wx)
            needed, got = legend.GetBestSize(), legend.GetSize()
            assert needed.width <= got.width
            assert needed.height <= got.height
            return dialog.canvas.GetSize().height

        below = show(plain)
        for mark in ("a magenta ring", "+ below it", "a blue ×."):
            assert mark in legend.GetLabel()
        assert show(free) < below
        assert "\nA pad of a free shape" in legend.GetLabel()

        # JLC's pads are plain, so the line goes with yours.
        box = dialog.layer_boxes["yours"]
        box.SetValue(False)
        event = ui.wx.CommandEvent(ui.wx.wxEVT_CHECKBOX, box.GetId())
        event.SetInt(0)
        box.ProcessEvent(event)
        pump(ui.wx)
        assert "\n" not in legend.GetLabel()
        assert dialog.canvas.GetSize().height == below

    opened(check)


@pytest.mark.parametrize("kept", [None, [1000, 600], [1, 1], ["wide", 3], [10**9, 5]])
def test_the_size_is_kept(opened: Callable[..., None], kept: Any) -> None:
    """A saved size opens the dialog within the screen; one of no use, as if there were none."""
    settings = {"jlcfootprint": {"details_size": kept}}

    def check(ui: SimpleNamespace) -> None:
        dialog = ui.dialog
        smallest = dialog.GetMinSize()
        screen = ui.wx.Display(0).GetClientArea()
        expected = {
            (1000, 600): (1000, 600),
            (1, 1): tuple(smallest),
            (10**9, 5): (screen.width, smallest.height),
        }.get(tuple(kept or ()), (1180, 760))
        assert tuple(dialog.GetSize()) == expected
        dialog.SetSize(smallest.width + 40, smallest.height + 30)
        wait_until(ui.wx, lambda: dialog.GetSize().width == smallest.width + 40)
        dialog.remember_size()
        assert settings["jlcfootprint"]["details_size"] == [
            smallest.width + 40,
            smallest.height + 30,
        ]

    opened(check, settings)
