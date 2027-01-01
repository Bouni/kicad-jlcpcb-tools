"""The details of one part's JLC footprint check, and the rotation the user sets for it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import textwrap
from typing import TYPE_CHECKING, Any, Optional

# pyright: reportMissingImports=false, reportMissingModuleSource=false
import wx  # pylint: disable=import-error

from .helpers import HighResWxSize, on_dark, sign_colour
from .jlcfootprint.detail import (
    Facts,
    PartDetail,
    comparison_facts,
    jlc_facts,
    parse_turn,
    scope,
    summary,
    title,
    your_facts,
)
from .jlcfootprint.overlay import (
    JLC,
    JLC_UNTURNED,
    LAYERS,
    SHOWN_AT_FIRST,
    YOURS,
    Overlay,
    Shape,
    overlay,
)
from .jlcfootprint.presentation import sign_of
from .window_layout import restore_size, to_dip

if TYPE_CHECKING:
    from .app.assignments import Outcome
    from .app.footprints import Footprints
    from .app.notify import Message
    from .jlcfootprint.kicad_adapter import BoardPart

SIZE = (1180, 760)
SMALLEST = (960, 560)
BORDER = 8
TIP_WIDTH = 80  # the letters in a line of a tip that can name many parts

_LAYER_NAMES = {
    YOURS: "Your pads (outlined)",
    JLC: "JLC's pads (filled)",
    JLC_UNTURNED: "JLC's pads, not turned",
}
# JLC's own preview marks pin 1 in magenta as well.
_JLC_PIN_1 = ((255, 80, 255), (200, 0, 200))
# On a dark and on a light background; everything else has the colour of text.
_COLOURS = {
    ("grid", ""): ((64, 64, 64), (222, 222, 222)),
    ("pad", JLC): ((64, 110, 190), (140, 180, 240)),
    ("pad", JLC_UNTURNED): ((96, 96, 96), (190, 190, 190)),
    ("pin1", JLC): _JLC_PIN_1,
    ("pin1", JLC_UNTURNED): _JLC_PIN_1,
    # It can lie on a pad of JLC's, so it is stronger than those.
    ("origin", JLC): ((0, 150, 255), (0, 80, 230)),
}


def draw(dc: Any, shapes: Iterable[Shape]) -> None:
    """Draw the shapes of an overlay."""
    text = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
    for shape in shapes:
        shades = _COLOURS.get((shape.role, shape.layer))
        colour = text if shades is None else wx.Colour(*shades[0 if on_dark() else 1])
        # A pad of JLC's is filled, and so is the dot on your pin 1.
        filled = (shape.role == "pad") != (shape.layer == YOURS)
        dc.SetPen(wx.Pen(colour, max(1, round(shape.width))))
        dc.SetBrush(wx.Brush(colour) if filled else wx.TRANSPARENT_BRUSH)
        at = [round(value) for value in shape.at]
        if shape.kind == "pad":
            dc.DrawPolygon([wx.Point(*at[i : i + 2]) for i in range(0, len(at), 2)])
        elif shape.kind == "circle":
            dc.DrawCircle(*at)
        else:
            dc.DrawLine(*at)


class OverlayCanvas(wx.Panel):
    """Your pads and JLC's over each other, as large as the canvas allows."""

    def __init__(self, parent: Any, detail: PartDetail) -> None:
        wx.Panel.__init__(self, parent, style=wx.BORDER_THEME)
        self.detail = detail
        self.layers = set(SHOWN_AT_FIRST)
        self.SetMinSize(HighResWxSize(self, wx.Size(420, 300)))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self._paint)
        self.Bind(wx.EVT_SIZE, self._resized)

    def overlay(self) -> Overlay:
        """Return the drawing for the canvas as it is now."""
        width, height = self.GetClientSize()
        density = HighResWxSize(self, wx.Size(100, 100)).GetWidth() / 100
        size = (max(width, 1), max(height, 1))
        return overlay(self.detail, size, self.layers, density)

    def show_layer(self, layer: str, shown: bool) -> None:
        """Show a layer of the pads, or hide it."""
        (self.layers.add if shown else self.layers.discard)(layer)
        self.Refresh()

    def _paint(self, _event: Any) -> None:
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)))
        dc.Clear()
        draw(dc, self.overlay().shapes)

    def _resized(self, event: Any) -> None:
        self.Refresh()
        event.Skip()


class FootprintDetailsDialog(wx.Dialog):
    """How one part lies on JLC's footprint, why, and what the user makes of it.

    ``read`` returns the part as it is now, None once it can't be told. ``log``
    takes what an action has to say. The size is kept in ``settings``.
    """

    def __init__(
        self,
        parent: Any,
        footprints: Footprints,
        read: Callable[[], Optional[PartDetail]],
        detail: PartDetail,
        log: Callable[[Iterable[Message]], None],
        settings: dict[str, Any],
    ) -> None:
        wx.Dialog.__init__(
            self,
            parent,
            title=title(detail),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.footprints = footprints
        self.detail = detail
        self._read = read
        self._log = log
        self._settings = settings
        self._wrapped_at: Optional[int] = None  # the width the summary is broken for
        self._typed: set[Any] = set()  # the fields that hold what the user entered
        self._failure = ""  # what to say while the last action has not worked

        self.summary = wx.StaticText(self)
        self.canvas = OverlayCanvas(self, detail)
        self.legend = wx.StaticText(self)
        self.facts_panel = wx.ScrolledWindow(self, style=wx.VSCROLL)
        self.facts_panel.SetScrollRate(0, 10)
        self.facts = wx.FlexGridSizer(cols=2, vgap=3, hgap=BORDER)
        self.facts.AddGrowableCol(1)
        self.facts_panel.SetSizer(self.facts)
        self.facts_panel.SetMinSize(HighResWxSize(self, wx.Size(470, -1)))
        self.SetSizer(self._arranged(self._layer_row(), self._rotation_box()))
        self._show()
        size = self._settings.setdefault("jlcfootprint", {}).get("details_size")
        restore_size(self, size, SIZE, SMALLEST)
        self.CentreOnParent()
        self.Bind(wx.EVT_SIZE, self._resized)
        self.canvas.Bind(wx.EVT_SIZE, self._show_legend)
        self._show_legend()

    # What it shows

    def refresh(self) -> None:
        """Show the part as it is now. What the user has typed for it stays."""
        detail = self._read()
        if detail is not None:
            if detail.part.kept_under != self.detail.part.kept_under:
                self._typed.clear()
            self.detail = self.canvas.detail = detail
            self.SetTitle(title(detail))
            self._show()

    def _show(self) -> None:
        """Show the part last read."""
        detail = self.detail
        self.Freeze()
        try:
            self._wrapped_at = None
            self._wrap()
            colour = sign_colour(self._sign.tone)
            self.summary.SetForegroundColour(colour or wx.NullColour)
            self._show_legend()
            self.facts.Clear(delete_windows=True)
            for heading, facts in (
                ("Your footprint", your_facts(detail)),
                ("JLC's footprint", jlc_facts(detail)),
                ("Comparison", comparison_facts(detail)),
            ):
                self._add_facts(heading, facts)
            verdict = detail.placement.verdict
            self.clear_button.Enable(
                verdict is not None and verdict.override_rotation is not None
            )
            # Each for itself, or a note would keep the rotation of the moment it was
            # begun, for "Set" to take as the user's.
            self._offer(self.angle, str(detail.turn))
            self._offer(self.note, (verdict and verdict.override_note) or "")
            self.set_button.Enable(parse_turn(self.angle.GetValue()) is not None)
            self._show_scope()
            self.facts_panel.FitInside()
            self.Layout()
            self.canvas.Refresh()
        finally:
            self.Thaw()

    def _offer(self, field: Any, value: str) -> None:
        """Fill a field unless the user has entered something there."""
        if field not in self._typed:
            field.ChangeValue(value)
            # macOS reports this as typing once a combo box has had the focus.
            self._typed.discard(field)

    def _show_scope(self) -> None:
        """Say what the user's turn covers, or that the last action has not worked.

        The line can be too short for all the parts; its tip names each of them.
        """
        self.scope.SetLabel(self._failure or scope(self.detail))
        self.scope.SetToolTip(textwrap.fill(scope(self.detail, whole=True), TIP_WIDTH))

    def _show_legend(self, event: Any = None) -> None:
        """Say what the drawing shows now. How wide its grid is depends on its size."""
        self.legend.SetLabel(self.canvas.overlay().legend)
        if event is not None:
            event.Skip()

    @property
    def _sign(self) -> Any:
        return sign_of(self.detail.placement, rules_known=self.detail.rules_known)

    def _add_facts(self, heading: str, facts: Facts) -> None:
        """Add facts under their heading. A value too long for its line is in its tip."""
        if not facts:
            return
        above = 0 if self.facts.IsEmpty() else BORDER
        label = wx.StaticText(self.facts_panel, label=heading)
        label.SetFont(label.GetFont().Bold())
        self.facts.Add(label, 0, wx.TOP, above)
        self.facts.AddSpacer(0)
        for name, value in facts:
            self.facts.Add(wx.StaticText(self.facts_panel, label=f"{name}:"))
            text = wx.StaticText(self.facts_panel, style=wx.ST_ELLIPSIZE_END)
            text.SetLabelText(value)
            text.SetMinSize(wx.Size(1, -1))
            text.SetToolTip(value)
            self.facts.Add(text, 1, wx.EXPAND)

    # What the user can do

    def _layer_row(self) -> Any:
        """Return the checkboxes that show and hide the pads."""
        row = wx.BoxSizer(wx.HORIZONTAL)
        self.layer_boxes = {}
        for layer in LAYERS:
            box = wx.CheckBox(self, label=_LAYER_NAMES[layer])
            box.SetValue(layer in SHOWN_AT_FIRST)

            def switch(event: Any, layer: str = layer) -> None:
                self.canvas.show_layer(layer, event.IsChecked())
                self._show_legend()
                # It can have a line more now, or one less.
                self.Layout()

            box.Bind(wx.EVT_CHECKBOX, switch)
            self.layer_boxes[layer] = box
            row.Add(box, 0, wx.RIGHT, 2 * BORDER)
        self.layer_boxes[YOURS].SetToolTip("Rounded and cut corners are drawn square.")
        return row

    def _rotation_box(self) -> Any:
        """Return the controls that set the user's own rotation.

        Each label is made just before its field: Windows' screen readers name a field
        by the text before it.
        """
        angle_label = wx.StaticText(self, label="Set the rotation yourself:")
        self.angle = wx.ComboBox(
            self,
            choices=["0", "90", "180", "270"],
            style=wx.CB_DROPDOWN | wx.TE_PROCESS_ENTER,
        )
        self.angle.SetToolTip(
            "Degrees added to KiCad's angle, counter-clockwise: 0 to 359."
        )
        degrees = wx.StaticText(self, label="°")
        note_label = wx.StaticText(self, label="Note:")
        self.note = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.set_button = wx.Button(self, label="Set")
        self.clear_button = wx.Button(self, label="Clear")
        self.clear_button.SetToolTip("Leave the rotation to the comparison again.")
        self.scope = wx.StaticText(self, style=wx.ST_ELLIPSIZE_END)
        self.angle.Bind(wx.EVT_COMBOBOX, self._entered)
        for field in (self.angle, self.note):
            field.Bind(wx.EVT_TEXT, self._entered)
            field.Bind(wx.EVT_TEXT_ENTER, self._enter_pressed)
        self.set_button.Bind(wx.EVT_BUTTON, self._set)
        self.clear_button.Bind(wx.EVT_BUTTON, self._clear)

        row = wx.BoxSizer(wx.HORIZONTAL)
        centred = wx.ALIGN_CENTER_VERTICAL | wx.RIGHT
        row.Add(angle_label, 0, centred, 5)
        row.Add(self.angle, 0, centred, 2)
        row.Add(degrees, 0, centred, 2 * BORDER)
        row.Add(note_label, 0, centred, 5)
        row.Add(self.note, 1, centred, 2 * BORDER)
        row.Add(self.set_button, 0, centred, 5)
        row.Add(self.clear_button, 0, wx.ALIGN_CENTER_VERTICAL)
        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(row, 0, wx.EXPAND)
        box.Add(self.scope, 0, wx.EXPAND | wx.TOP, 3)
        return box

    def _entered(self, event: Any) -> None:
        """Keep what the user enters, and offer to set only a whole number of degrees."""
        self._typed.add(event.GetEventObject())
        self.set_button.Enable(parse_turn(self.angle.GetValue()) is not None)
        event.Skip()

    def _enter_pressed(self, event: Any) -> None:
        """Set what the user has entered. With nothing entered, Enter does nothing."""
        if self._typed:
            self._set(event)

    def _set(self, _event: Any) -> None:
        """Turn the part as the user has entered it."""
        turn = parse_turn(self.angle.GetValue())
        if turn is not None:
            self._turn(turn, self.note.GetValue().strip())

    def _clear(self, _event: Any) -> None:
        """Leave the turn to the comparison and the correction rules again."""
        self._turn(None)

    def _turn(self, turn: Optional[int], note: str = "") -> None:
        """Set the user's own turn, or clear it. The fields then show the part again."""
        if self._act(lambda part: self.footprints.set_override(part, turn, note)):
            self._typed.clear()

    def _refetch(self, _event: Any) -> None:
        """Fetch JLC's footprint of the part once more."""
        self._act(lambda part: self.footprints.refetch([part.key]))

    def _act(self, action: Callable[[BoardPart], Outcome]) -> bool:
        """Do something with the part; return whether it worked. The window shows the rest."""
        outcome = action(self.detail.part)
        self._log(outcome.messages)
        # The dialog can cover the log.
        self._failure = (
            "" if outcome.ok else "That did not work: the plugin's log says why."
        )
        self._show_scope()
        return outcome.ok

    # Its layout

    def _arranged(self, layers: Any, rotation: Any) -> Any:
        """Return the whole layout: the drawing at the left, the facts at its right."""
        drawing = wx.BoxSizer(wx.VERTICAL)
        drawing.Add(self.canvas, 1, wx.EXPAND)
        drawing.Add(layers, 0, wx.TOP, 5)
        middle = wx.BoxSizer(wx.HORIZONTAL)
        middle.Add(drawing, 1, wx.EXPAND | wx.RIGHT, 2 * BORDER)
        middle.Add(self.facts_panel, 1, wx.EXPAND)

        self.refetch_button = wx.Button(self, label="Re-fetch data")
        self.refetch_button.Bind(wx.EVT_BUTTON, self._refetch)
        # Close is the default, so that Enter sets a rotation only where one is entered.
        close = wx.Button(self, wx.ID_CANCEL, "Close")
        close.SetDefault()
        self.SetEscapeId(wx.ID_CANCEL)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.refetch_button)
        buttons.AddStretchSpacer()
        buttons.Add(close)

        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(self.summary, 0, wx.ALL | wx.EXPAND, BORDER)
        layout.Add(middle, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, BORDER)
        # Below both, or a long one would take its width from the facts.
        layout.Add(self.legend, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, BORDER)
        layout.Add(wx.StaticLine(self), 0, wx.ALL | wx.EXPAND, BORDER)
        layout.Add(rotation, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, BORDER)
        layout.Add(buttons, 0, wx.ALL | wx.EXPAND, BORDER)
        return layout

    def _wrap(self) -> None:
        """Break the summary's lines to fit the width of the dialog."""
        # A line exactly as wide as the control can still lose its last word.
        width = self.GetClientSize().GetWidth() - 2 * BORDER - 6
        if width == self._wrapped_at:
            return
        self._wrapped_at = width
        sign = self._sign.glyph
        # As a label, "R&D" in a note would read "RD".
        self.summary.SetLabelText(f"{sign} " + "\n".join(summary(self.detail)))
        if width > 0:
            self.summary.Wrap(width)

    def _resized(self, event: Any) -> None:
        self._wrap()
        self.Layout()
        event.Skip()

    def remember_size(self) -> None:
        """Keep the size in the settings, for the next part."""
        if not self.IsMaximized():
            size = to_dip(self, self.GetSize())
            self._settings["jlcfootprint"]["details_size"] = list(size)
