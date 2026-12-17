"""Contains the part selector modal window."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
import logging
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Optional

import wx  # pylint: disable=import-error
import wx.dataview as dv  # pylint: disable=import-error

from .bom_estimation.pricing import get_unit_price
from .datamodel import PartSelectorDataModel
from .dataview_highlight import HighlightedTextRenderer
from .derive_params import params_for_part  # pylint: disable=import-error
from .events import AssignPartsEvent, UpdateSetting
from .helpers import HighResWxSize, loadBitmapScaled, warning_colour
from .lcsc import is_lcsc_part, normalize_lcsc
from .partdetails import PartDetailsDialog
from .partselector_columns import (
    DB_FIELDS,
    PARAMS_COLUMN_KEY,
    PARTSELECTOR_COLUMN_KEYS,
    PARTSELECTOR_COLUMNS,
    SORTABLE_COLUMN_INDEX_TO_DB,
)
from .value_normalize import sign_spellings
from .window_layout import get_column_widths, restore_column_widths, to_dip

if TYPE_CHECKING:
    from .mainwindow import JLCPCBTools
    from .search_prefill import FieldPrefill

HIGHLIGHTED_COLUMN_KEYS = {
    "lcsc",
    "mfr_number",
    "package",
    "params",
    "mfr",
    "description",
}


_LCSC_FIELD = DB_FIELDS.index("LCSC Part")
_MPN_FIELD = DB_FIELDS.index("MFR.Part")


def _format_duration(seconds: float) -> str:
    """Format a duration as seconds or milliseconds for UI labels."""
    return f"{seconds:.2f}s" if seconds > 1 else f"{seconds * 1000.0:.0f}ms"


def typed_lcsc_offer(
    keyword: str,
    shown: Collection[str],
    lookup: Callable[[str], dict[str, Any]],
) -> Optional[tuple[str, str, dict[str, Any]]]:
    """Offer a searched LCSC number that the results do not show.

    Keyword search matches substrings, so a number the catalog lacks seldom
    finds nothing: C19702 also matches C1970200 and a hundred more. The offer
    therefore turns on the exact number being absent from the rows shown, and
    a direct lookup decides what to say. A listed number can be hidden by the
    filters or pushed past the 1000-row limit; an unlisted one can still be
    assembled through JLC pre-order or global sourcing.

    Returns the number, the button label and the catalog details to assign
    with, or None when the keyword is not exactly one number or it is shown.
    """
    lcsc = normalize_lcsc(keyword)
    if not is_lcsc_part(lcsc) or lcsc in shown:
        return None
    details = lookup(lcsc)
    if details:
        label = f"{lcsc} is in the library but not in these results. Assign it"
        return lcsc, label, details
    return lcsc, f"{lcsc} isn't in the JLC library. Assign it anyway", {}


def names_part(text: str, mpns: Iterable[str]) -> bool:
    """Whether a field's text is one of these catalog MPNs or begins one.

    Case is ignored.  The search finds a word anywhere in a part, its LCSC
    number included, so a company's own number such as 100423 finds parts
    that have nothing to do with it; only a part whose MPN starts with the
    text is the part the field names.  A start that ends inside a number
    names a different part: LM35 is not LM358, nor 100423 the 1004239.  A
    text under three characters, such as X or NC, names only a whole MPN:
    the search looks for so short a word in descriptions alone, so an MPN
    among its results starts with it by chance.
    """
    wanted = text.casefold()
    by_start = len(wanted) >= 3
    ends_in_digit = wanted[-1:].isdigit()
    for mpn in mpns:
        folded = " ".join(mpn.split()).casefold()
        if folded == wanted or (
            by_start
            and folded.startswith(wanted)
            and not (ends_in_digit and folded[len(wanted)].isdigit())
        ):
            return True
    return False


def prefill_note(missed: Sequence[FieldPrefill]) -> str:
    """Name the field searches that found no part they name, or return "" for none.

    A search can find parts without naming one, so the note says what was
    judged rather than that nothing was found.  Each value is quoted, so a
    value with spaces reads as one.
    """
    if not missed:
        return ""
    names = " or ".join(f'{prefill.source} "{prefill.text}"' for prefill in missed)
    return f"No part is named by {names}."


class PartSelectorDialog(wx.Dialog):
    """The part selector window."""

    def __init__(
        self,
        parent: JLCPCBTools,
        parts: dict[str, str],
        *,
        assignment_context: object = None,
        assignment_label: Optional[str] = None,
        prefill: Sequence[FieldPrefill] = (),
    ) -> None:
        self.logger = logging.getLogger(__name__)
        self.parent = parent
        self._init_context(parent)

        wx.Dialog.__init__(
            self,
            parent,
            id=wx.ID_ANY,
            title=assignment_label or "JLCPCB Library",
            pos=wx.DefaultPosition,
            size=HighResWxSize(self.window, wx.Size(1400, 800)),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER | wx.MAXIMIZE_BOX,
        )

        self.parts = dict(parts)
        self.prefill = tuple(prefill)
        self.assignment_context = assignment_context
        self.assignment_label = assignment_label
        self._typed_lcsc_offer: Optional[tuple[str, str, dict[str, Any]]] = None
        # The part selected when a header sort started its search.
        self._reselect_lcsc: Optional[str] = None
        self._prefill_note_text = ""
        self._prefill_waiting = False
        # Set while the box holds a field's text the user has not edited.
        self._keyword_from_field = False
        # Set while the opening searches run, whose note the searches keep.
        self._opening = False
        lcsc_selection = self.get_existing_selection(self.parts)

        self.search_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.search)

        # The default EVT_CLOSE handler for a modeless wx.Dialog hides the
        # window instead of destroying it. Override so X-button / Close() do
        # what we want — actually destroy, so the singleton ref clears.
        self.Bind(wx.EVT_CLOSE, self._on_close)

        # ---------------------------------------------------------------------
        # ---------------------------- Hotkeys --------------------------------
        # ---------------------------------------------------------------------
        quitid = wx.NewId()
        self.Bind(wx.EVT_MENU, self.quit_dialog, id=quitid)

        entries = [wx.AcceleratorEntry(), wx.AcceleratorEntry(), wx.AcceleratorEntry()]
        entries[0].Set(wx.ACCEL_CTRL, ord("W"), quitid)
        entries[1].Set(wx.ACCEL_CTRL, ord("Q"), quitid)
        entries[2].Set(wx.ACCEL_SHIFT, wx.WXK_ESCAPE, quitid)
        accel = wx.AcceleratorTable(entries)
        self.SetAcceleratorTable(accel)

        # ---------------------------------------------------------------------
        # --------------------------- Search bar ------------------------------
        # ---------------------------------------------------------------------

        keyword_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Keywords",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
            style=wx.ALIGN_RIGHT,
        )
        self.keyword = wx.TextCtrl(
            self,
            wx.ID_ANY,
            lcsc_selection,
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(800, -1)),
            wx.TE_PROCESS_ENTER,
        )
        self.keyword.SetHint("e.g. 10kΩ 0603")
        self.keyword.SetToolTip(
            "Every word must appear in the part.\n"
            "A value in Ω, F or H (10kΩ, 100nF, 4.7uH) isn't found inside a "
            "longer number: 1kΩ won't find 5.1kΩ.\n"
            "With the Ω written, m is milli and M is mega: 10mΩ is milliohms, "
            "10MΩ megohms."
        )
        # A prefilled box starts with the cursor at the end, where the Ω and µ
        # buttons have always added their symbol.
        self.keyword.SetInsertionPointEnd()

        self.ohm_button = wx.Button(
            self,
            wx.ID_ANY,
            "Ω",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(20, -1)),
            0,
        )
        self.ohm_button.SetToolTip(
            "Type Ω. After a value (10kΩ) it keeps the value from matching "
            "inside a longer one, such as 510kΩ."
        )

        self.micro_button = wx.Button(
            self,
            wx.ID_ANY,
            "µ",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(20, -1)),
            0,
        )
        self.micro_button.SetToolTip(
            "Type µ. It also finds u, which is how the catalog mostly writes it."
        )

        manufacturer_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Manufacturer",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.manufacturer = wx.TextCtrl(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            wx.TE_PROCESS_ENTER,
        )
        self.manufacturer.SetHint("e.g. Vishay")

        package_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Package",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.package = wx.TextCtrl(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            wx.TE_PROCESS_ENTER,
        )
        self.package.SetHint("e.g. 0603")

        category_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Category",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.category = wx.ComboBox(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            choices=parent.library.categories if parent.is_catalog_available() else [],
            style=wx.CB_READONLY,
        )
        self.category.SetHint("e.g. Resistors")

        part_no_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Part number",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.part_no = wx.TextCtrl(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            wx.TE_PROCESS_ENTER,
        )
        self.part_no.SetHint("e.g. DS2411")

        solder_joints_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Solder joints",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.solder_joints = wx.TextCtrl(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            wx.TE_PROCESS_ENTER,
        )
        self.solder_joints.SetHint("e.g. 2")

        subcategory_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Subcategory",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.subcategory = wx.ComboBox(
            self,
            wx.ID_ANY,
            "",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            style=wx.CB_READONLY,
        )
        self.subcategory.SetHint("e.g. Variable Resistors")

        basic_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Include basic parts",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.basic_checkbox = wx.CheckBox(
            self,
            wx.ID_ANY,
            "Basic",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            0,
            name="basic",
        )
        preferred_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Include preferred parts",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.preferred_checkbox = wx.CheckBox(
            self,
            wx.ID_ANY,
            "Preferred",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            0,
            name="preferred",
        )
        extended_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Include extended parts",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.extended_checkbox = wx.CheckBox(
            self,
            wx.ID_ANY,
            "Extended",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            0,
            name="extended",
        )
        stock_label = wx.StaticText(
            self,
            wx.ID_ANY,
            "Only show parts in stock",
            size=HighResWxSize(parent.window, wx.Size(150, -1)),
        )
        self.assert_stock_checkbox = wx.CheckBox(
            self,
            wx.ID_ANY,
            "in Stock",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(200, -1)),
            0,
            name="stock",
        )

        self.basic_checkbox.SetValue(
            self.parent.settings.get("partselector", {}).get("basic", True)
        )
        self.extended_checkbox.SetValue(
            self.parent.settings.get("partselector", {}).get("extended", True)
        )
        self.preferred_checkbox.SetValue(
            self.parent.settings.get("partselector", {}).get("preferred", True)
        )
        self.assert_stock_checkbox.SetValue(
            self.parent.settings.get("partselector", {}).get("stock", False)
        )

        self.basic_checkbox.Bind(wx.EVT_CHECKBOX, self.update_settings)
        self.extended_checkbox.Bind(wx.EVT_CHECKBOX, self.update_settings)
        self.preferred_checkbox.Bind(wx.EVT_CHECKBOX, self.update_settings)
        self.assert_stock_checkbox.Bind(wx.EVT_CHECKBOX, self.update_settings)

        help_button = wx.Button(
            self,
            wx.ID_ANY,
            "Help",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(100, -1)),
            0,
        )

        keyword_search_row1 = wx.BoxSizer(wx.HORIZONTAL)
        keyword_search_row1.Add(keyword_label, 0, wx.ALL, 5)
        keyword_search_row1.Add(
            self.keyword,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        keyword_search_row1.Add(
            self.ohm_button,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        keyword_search_row1.Add(
            self.micro_button,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        search_sizer_one = wx.BoxSizer(wx.VERTICAL)
        search_sizer_one.Add(manufacturer_label, 0, wx.ALL, 5)
        search_sizer_one.Add(
            self.manufacturer,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_one.Add(package_label, 0, wx.ALL, 5)
        search_sizer_one.Add(
            self.package,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        search_sizer_two = wx.BoxSizer(wx.VERTICAL)
        search_sizer_two.Add(category_label, 0, wx.ALL, 5)
        search_sizer_two.Add(
            self.category,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_two.Add(part_no_label, 0, wx.ALL, 5)
        search_sizer_two.Add(
            self.part_no,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_two.Add(solder_joints_label, 0, wx.ALL, 5)
        search_sizer_two.Add(
            self.solder_joints,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        search_sizer_three = wx.BoxSizer(wx.VERTICAL)
        search_sizer_three.Add(subcategory_label, 0, wx.ALL, 5)
        search_sizer_three.Add(
            self.subcategory,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        search_sizer_four = wx.BoxSizer(wx.VERTICAL)
        search_sizer_four.Add(basic_label, 0, wx.ALL, 5)
        search_sizer_four.Add(
            self.basic_checkbox,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_four.Add(preferred_label, 0, wx.ALL, 5)
        search_sizer_four.Add(
            self.preferred_checkbox,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_four.Add(extended_label, 0, wx.ALL, 5)
        search_sizer_four.Add(
            self.extended_checkbox,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )
        search_sizer_four.Add(stock_label, 0, wx.ALL, 5)
        search_sizer_four.Add(
            self.assert_stock_checkbox,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        search_sizer_five = wx.BoxSizer(wx.VERTICAL)
        search_sizer_five.Add(
            help_button,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            5,
        )

        help_button.SetBitmap(
            loadBitmapScaled(
                "mdi-help-circle-outline.png",
                self.parent.scale_factor,
            )
        )
        help_button.SetBitmapMargins((2, 0))

        search_sizer = wx.StaticBoxSizer(wx.VERTICAL, self, "Search")

        search_sizer.Add(keyword_search_row1)

        search_sizer_row2 = wx.StaticBoxSizer(wx.HORIZONTAL, self)
        search_sizer_row2.Add(search_sizer_one, 0, wx.RIGHT, 20)
        search_sizer_row2.Add(search_sizer_two, 0, wx.RIGHT, 20)
        search_sizer_row2.Add(search_sizer_three, 0, wx.RIGHT, 20)
        search_sizer_row2.Add(search_sizer_four, 0, wx.RIGHT, 20)
        search_sizer_row2.Add(search_sizer_five, 0, wx.RIGHT, 20)
        # search_sizer.Add(help_button, 0, wx.RIGHT, 20)

        search_sizer.Add(search_sizer_row2)

        self.keyword.Bind(wx.EVT_TEXT, self.search_dwell)
        self.ohm_button.Bind(wx.EVT_BUTTON, self.add_ohm_symbol)
        self.micro_button.Bind(wx.EVT_BUTTON, self.add_micro_symbol)
        self.manufacturer.Bind(wx.EVT_TEXT, self.search_dwell)
        self.package.Bind(wx.EVT_TEXT, self.search_dwell)
        self.category.Bind(wx.EVT_COMBOBOX, self.update_subcategories)
        self.category.Bind(wx.EVT_TEXT, self.update_subcategories)
        self.part_no.Bind(wx.EVT_TEXT, self.search_dwell)
        self.solder_joints.Bind(wx.EVT_TEXT, self.search_dwell)
        help_button.Bind(wx.EVT_BUTTON, self.help)

        # ---------------------------------------------------------------------
        # ------------------------ Result status line -------------------------
        # ---------------------------------------------------------------------

        self.result_count = wx.StaticText(
            self, wx.ID_ANY, "0 Results", wx.DefaultPosition, wx.DefaultSize
        )

        # Names the field searches that found nothing; see _search_prefills.
        self.prefill_note = wx.StaticText(self, wx.ID_ANY, "")
        self.prefill_note.Hide()

        # Offers a searched number the results do not show; see typed_lcsc_offer.
        self.typed_lcsc_button = wx.Button(self, wx.ID_ANY, "")
        self.typed_lcsc_button.Bind(wx.EVT_BUTTON, self.assign_typed_lcsc)
        self.typed_lcsc_button.Hide()

        result_sizer = wx.BoxSizer(wx.HORIZONTAL)
        result_sizer.Add(self.result_count, 0, wx.LEFT | wx.TOP, 5)
        result_sizer.Add(self.prefill_note, 0, wx.LEFT | wx.TOP, 5)
        result_sizer.Add(self.typed_lcsc_button, 0, wx.LEFT, 10)

        # ---------------------------------------------------------------------
        # ------------------------- Result Part list --------------------------
        # ---------------------------------------------------------------------

        table_sizer = wx.BoxSizer(wx.HORIZONTAL)

        table_scroller = wx.ScrolledWindow(self, style=wx.HSCROLL | wx.VSCROLL)
        table_scroller.SetScrollRate(20, 20)

        self.part_list = dv.DataViewCtrl(
            table_scroller,
            style=wx.BORDER_THEME | dv.DV_ROW_LINES | dv.DV_VERT_RULES | dv.DV_SINGLE,
        )
        align_map = {
            "left": wx.ALIGN_LEFT,
            "center": wx.ALIGN_CENTER,
        }
        for idx, column in enumerate(PARTSELECTOR_COLUMNS):
            if column.key in HIGHLIGHTED_COLUMN_KEYS:
                renderer = HighlightedTextRenderer(
                    highlight_text_getter=self.get_highlight_text,
                    align=align_map[column.align],
                )
                view_col = dv.DataViewColumn(
                    column.label,
                    renderer,
                    idx,
                    width=int(parent.scale_factor * column.width),
                    align=align_map[column.align],
                )
                self.part_list.AppendColumn(view_col)
            else:
                view_col = self.part_list.AppendTextColumn(
                    column.label,
                    idx,
                    width=int(parent.scale_factor * column.width),
                    mode=dv.DATAVIEW_CELL_INERT,
                    align=align_map[column.align],
                )
            if column.sortable:
                view_col.SetSortable(True)

        self.part_list.Bind(dv.EVT_DATAVIEW_SELECTION_CHANGED, self.OnPartSelected)
        self.part_list.Bind(dv.EVT_DATAVIEW_ITEM_ACTIVATED, self.select_part)
        self.part_list.Bind(dv.EVT_DATAVIEW_COLUMN_SORTED, self.OnSortPartList)
        scrolled_sizer = wx.BoxSizer(wx.VERTICAL)
        scrolled_sizer.Add(self.part_list, 1, wx.EXPAND)
        table_scroller.SetSizer(scrolled_sizer)

        table_sizer.Add(table_scroller, 20, wx.ALL | wx.EXPAND, 5)

        # ---------------------------------------------------------------------
        # ------------------------ Right side toolbar -------------------------
        # ---------------------------------------------------------------------

        self.select_part_button = wx.Button(
            self,
            wx.ID_ANY,
            "Select part",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(150, -1)),
            0,
        )
        self.part_details_button = wx.Button(
            self,
            wx.ID_ANY,
            "Show part details",
            wx.DefaultPosition,
            HighResWxSize(parent.window, wx.Size(150, -1)),
            0,
        )

        self.select_part_button.Bind(wx.EVT_BUTTON, self.select_part)
        self.part_details_button.Bind(wx.EVT_BUTTON, self.get_part_details)

        self.select_part_button.SetBitmap(
            loadBitmapScaled(
                "mdi-check.png",
                self.parent.scale_factor,
            )
        )
        self.select_part_button.SetBitmapMargins((2, 0))

        self.part_details_button.SetBitmap(
            loadBitmapScaled(
                "mdi-text-box-search-outline.png",
                self.parent.scale_factor,
            )
        )
        self.part_details_button.SetBitmapMargins((2, 0))

        tool_sizer = wx.BoxSizer(wx.VERTICAL)
        tool_sizer.Add(self.select_part_button, 0, wx.ALL, 5)
        tool_sizer.Add(self.part_details_button, 0, wx.ALL, 5)
        self.cancel_button = wx.Button(self, wx.ID_CANCEL, "Cancel")
        # Escape synthesizes a button event on the dialog, not on the button.
        self.Bind(wx.EVT_BUTTON, self.quit_dialog, id=wx.ID_CANCEL)
        self.SetEscapeId(wx.ID_CANCEL)
        tool_sizer.AddStretchSpacer()
        tool_sizer.Add(self.cancel_button, 0, wx.ALL | wx.EXPAND, 5)
        table_sizer.Add(tool_sizer, 3, wx.EXPAND, 5)

        # ---------------------------------------------------------------------
        # ------------------------------ Sizers  ------------------------------
        # ---------------------------------------------------------------------

        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(search_sizer, 1, wx.ALL, 5)
        # layout.Add(self.search_button, 5, wx.ALL, 5)
        layout.Add(result_sizer, 1, wx.LEFT, 5)
        layout.Add(table_sizer, 20, wx.ALL | wx.EXPAND, 5)

        self.part_list_model = PartSelectorDataModel(
            simplify_stock=self.parent.settings.get("general", {}).get(
                "simplify_stock", True
            )
        )
        self.part_list.AssociateModel(self.part_list_model)

        self.SetSizer(layout)
        settings = self.parent.settings.get("partselector", {})
        self._normal_size = self._restore_size(settings.get("size"))
        self.Layout()
        self.Centre(wx.BOTH)
        restore_column_widths(
            self.part_list, settings.get("column_widths", {}), PARTSELECTOR_COLUMN_KEYS
        )
        self.enable_toolbar_buttons(False)
        self._changing_window_state = False
        self._layout_ready = True
        self.Bind(wx.EVT_SIZE, self._on_size)
        self.Bind(wx.EVT_MAXIMIZE, self._on_maximize)

        # initiate the initial search now that the window has been constructed
        self._search_prefills()

    def _init_context(self, parent: Any) -> None:
        """Initialize display and context attributes from parent window."""
        self.window = getattr(parent, "window", parent)
        self.scale_factor = getattr(parent, "scale_factor", 1.0)
        self.project_path = getattr(parent, "project_path", "")

    def _restore_size(self, size: object) -> list[int]:
        """Restore bounded normal geometry without passing untrusted sizes to wx."""
        default = [1400, 800]
        available = HighResWxSize(self, wx.Size(*default))
        display = wx.Display.GetFromWindow(self.parent)
        if display == wx.NOT_FOUND and wx.Display.GetCount():
            display = 0
        if display != wx.NOT_FOUND:
            work_area = wx.Display(display).GetClientArea().GetSize()
            if all(value > 0 for value in work_area):
                available = work_area
            else:
                size = default
        else:
            size = default
        if not (
            isinstance(size, list)
            and len(size) == 2
            and all(type(value) is int and value > 0 for value in size)
        ):
            size = default
        maximum = [max(1, value) for value in to_dip(self, available)]
        minimum = [min(value, limit) for value, limit in zip((1100, 600), maximum)]
        size = [
            min(max(value, floor), limit)
            for value, floor, limit in zip(size, minimum, maximum)
        ]
        pixel_sizes = []
        for logical_size in (minimum, size):
            pixels = HighResWxSize(self, wx.Size(*logical_size))
            # Fractional DPI conversion can round past the available work area.
            pixel_sizes.append(
                wx.Size(min(pixels[0], available[0]), min(pixels[1], available[1]))
            )
        self.SetSizeHints(pixel_sizes[0], wx.DefaultSize)
        self.SetSize(pixel_sizes[1])
        return size

    def _remember_normal_size(self) -> None:
        """Cache geometry only while the window is in its normal state."""
        if not self.IsMaximized() and not self.IsIconized() and not self.IsFullScreen():
            self._normal_size = list(to_dip(self, self.GetSize()))

    def _on_size(self, event: wx.SizeEvent) -> None:
        """Remember normal resizes without recording zoom animation frames."""
        if event.GetEventObject() is self and not self._changing_window_state:
            self._remember_normal_size()
        event.Skip()

    def _on_maximize(self, event: wx.MaximizeEvent) -> None:
        """Preserve normal size throughout native maximize and restore animations."""
        if event.GetEventObject() is self:
            self._remember_normal_size()
            # Cocoa sends this before zooming, while IsMaximized is still false.
            self._changing_window_state = True
            wx.CallAfter(self._finish_window_state_change)
        event.Skip()

    def _finish_window_state_change(self) -> None:
        """Resume size tracking after native zooming returns to the event loop."""
        if not self:
            return
        self._changing_window_state = False
        self._remember_normal_size()

    def update_settings(self, event):
        """Update the settings on change."""
        wx.PostEvent(
            self.parent,
            UpdateSetting(
                section="partselector",
                setting=event.GetEventObject().GetName(),
                value=event.GetEventObject().GetValue(),
            ),
        )

        # initiate a search now that settings have changed
        self.search(None)

    @staticmethod
    def get_existing_selection(parts):
        """Check if exactly one LCSC part number is amongst the selected parts."""
        s = set(parts.values())
        if len(s) != 1:
            return ""
        return list(s)[0]

    def quit_dialog(self, *_: object) -> None:
        """Close this window (via EVT_CLOSE → _on_close → Destroy)."""
        self.Close()

    def _on_close(self, _event: wx.CloseEvent) -> None:
        """Destroy on close and clear the parent's singleton ref."""
        try:
            self.search_timer.Stop()
            if getattr(self, "_layout_ready", False):
                settings = self.parent.settings.setdefault("partselector", {})
                settings["column_widths"] = get_column_widths(
                    self.part_list, PARTSELECTOR_COLUMN_KEYS
                )
                settings["size"] = self._normal_size
                self.parent.save_settings()
        except OSError:
            self.logger.exception("Unable to save window layout")
        finally:
            # Do not leave the parent pointing at a destroyed selector.
            if getattr(self.parent, "_part_selector", None) is self:
                self.parent._part_selector = None
            self.Destroy()

    def update_for(
        self,
        parts: dict[str, str],
        *,
        assignment_context: object = None,
        assignment_label: Optional[str] = None,
        prefill: Sequence[FieldPrefill] = (),
    ) -> None:
        """Re-target this open selector at a new set of footprints.

        Called when the user invokes "Select Part" again from the main window
        while the selector is already open. We swap in the new parts, refresh
        the initial search keyword, and re-run the search so the visible list
        reflects what the user just clicked.
        """
        # Searches run synchronously. Clear the old result selection, and the
        # note about the old parts, before replacing its target, including when
        # the following search fails.
        self.search_timer.Stop()
        self._reselect_lcsc = None
        self.part_list.UnselectAll()
        self.clear_results()
        self._show_prefill_note(())
        self.parts = dict(parts)
        self.prefill = tuple(prefill)
        self.assignment_context = assignment_context
        if assignment_label is not None or self.assignment_label is not None:
            self.SetTitle(assignment_label or "JLCPCB Library")
        self.assignment_label = assignment_label
        self._search_prefills()

    def _search_prefills(self) -> None:
        """Open on the first field search that finds its part, else the parts' own.

        Each field search runs once, in order, and the first whose results
        include a part it names (``names_part``) is kept with them.  The parts'
        own search text comes last and is kept whatever it finds, and the note
        names each field search that found no such part.  The results shown
        are always the box's own search, so that text is searched again unless
        it was the last search made.  Without a catalog nothing can be tried,
        so the parts' own text is shown and the field searches wait for the
        catalog to arrive.  A field's text in the box is not offered as an
        LCSC number (see ``update_typed_lcsc_offer``).
        """
        self._opening = True
        try:
            own = self.get_existing_selection(self.parts)
            available = self.parent.is_catalog_available()
            self._prefill_waiting = bool(self.prefill) and not available
            missed: list[FieldPrefill] = []
            tried: set[str] = set()
            last: Optional[str] = None
            rows: list[Any] = []
            for prefill in self.prefill if available else ():
                if prefill.text in tried:
                    continue
                tried.add(prefill.text)
                self.keyword.ChangeValue(prefill.text)
                self._keyword_from_field = True
                last = prefill.text
                rows = self.search()
                if names_part(prefill.text, (str(row[_MPN_FIELD]) for row in rows)):
                    self.keyword.SetInsertionPointEnd()
                    self._show_prefill_note(missed)
                    return
                missed.append(prefill)
            self.keyword.ChangeValue(own)
            self._keyword_from_field = False
            self.keyword.SetInsertionPointEnd()
            self._show_prefill_note(missed)
            if last != own:
                self.search()
            else:
                # The last field search was the parts' own, its offer withheld.
                self.update_typed_lcsc_offer(rows)
        except Exception:
            # A field search the selector moved on from has filled the list and
            # its count, and maybe the note; a failed search must not leave
            # those parts to pick under new text, nor words about them.
            self.clear_results()
            self.result_count.SetLabel("Search failed.")
            self._show_prefill_note(())
            raise
        finally:
            self._opening = False

    def _show_prefill_note(self, missed: Sequence[FieldPrefill]) -> None:
        """Show beside the result count which field searches named no part."""
        text = prefill_note(missed)
        if text == self._prefill_note_text:
            return
        self._prefill_note_text = text
        # The values are the user's own text: an & in one is not a mnemonic.
        self.prefill_note.SetLabelText(text)
        if text:
            # Chosen as it shows, so the theme of the moment decides; a hidden
            # note keeps its last colour unseen.
            self.prefill_note.SetForegroundColour(warning_colour())
        self.prefill_note.Show(bool(text))
        self.Layout()

    def OnSortPartList(self, e: dv.DataViewEvent) -> None:
        """Search again when a catalog column's sort changes.

        A search returns only its first 1000 parts, so the sort decides which
        parts are shown, not just their order.  wx sorts the shown rows itself
        and keeps sorting new ones the same way, so a sortable column the
        catalog can't order by (none today) needs no search.  The search waits
        for the dialog's timer: GTK sends this event from inside its sort.  A
        selected part stays selected if the new results still show it.
        """
        e.Skip()
        if self._catalog_order() is not None:
            self._reselect_lcsc = self._selected_lcsc()
            self.search_timer.StartOnce(1)

    def _selected_lcsc(self) -> Optional[str]:
        """Return the LCSC number of the selected result, if one is selected."""
        if self.part_list.GetSelectedItemsCount() == 0:
            return None
        return self.part_list_model.get_lcsc(self.part_list.GetSelection())

    def _select_lcsc(self, lcsc: str) -> None:
        """Select the result with this LCSC number, if the list shows it."""
        column = self.part_list_model.columns["lcsc"]
        row = next(
            (row for row in self.part_list_model.get_all() if row[column] == lcsc),
            None,
        )
        if row is None:
            return
        item = self.part_list_model.ObjectToItem(row)
        self.part_list.Select(item)
        self.part_list.EnsureVisible(item)
        # Not every port reports a programmatic selection to OnPartSelected.
        self.OnPartSelected()

    def _catalog_order(self) -> Optional[tuple[str, bool]]:
        """Return the catalog field and direction the sorted column shows, if any."""
        column = self.part_list.GetSortingColumn()
        if column is None:
            return None
        field = SORTABLE_COLUMN_INDEX_TO_DB.get(column.GetModelColumn())
        if field is None:
            return None
        return field, column.IsSortOrderAscending()

    def OnPartSelected(self, *_):
        """Enable the toolbar buttons when a selection was made."""
        if self.part_list.GetSelectedItemsCount() > 0:
            self.enable_toolbar_buttons(True)
        else:
            self.enable_toolbar_buttons(False)

    def enable_toolbar_buttons(self, state):
        """Control the state of all the buttons in toolbar on the right side."""
        for b in [
            self.select_part_button,
            self.part_details_button,
        ]:
            b.Enable(bool(state))

    def clear_results(self) -> None:
        """Empty the result list and disable the buttons that need a selected part."""
        self.part_list_model.RemoveAll()
        # The reset drops any selection, but only wxOSX reports that to OnPartSelected.
        self.enable_toolbar_buttons(False)

    def add_ohm_symbol(self, *_):
        """Type the Ω symbol at the cursor in the search string."""
        self._type_symbol("Ω")

    def add_micro_symbol(self, *_):
        """Type the µ symbol at the cursor in the search string."""
        self._type_symbol("µ")

    def _type_symbol(self, symbol: str) -> None:
        """Type a symbol as if from the keyboard, and hand the box back.

        The symbol replaces any selected text at the cursor, and focus returns
        to the box, which the click took on Windows and GTK.  A selection of
        the whole box is what focus leaves when the dialog opens or the box is
        tabbed into, on every platform, and nobody means to replace a whole
        search with one symbol, so then the symbol goes at the end.  Taking
        focus back can select everything again, and the next key would replace
        it, so the cursor is put back after the symbol.
        """
        start, end = self.keyword.GetSelection()
        if start != end and (start, end) == (0, self.keyword.GetLastPosition()):
            self.keyword.SetInsertionPointEnd()
        self.keyword.WriteText(symbol)
        position = self.keyword.GetInsertionPoint()
        self.keyword.SetFocus()
        self.keyword.SetSelection(position, position)

    def search_dwell(self, event: Optional[wx.Event] = None) -> None:
        """Initiate a search once the timeout expires.

        Used to avoid continuous searches
        when input fields are still being changed by the user.  An edit in the
        keyword box makes the box the user's, even if the edit puts back the
        text it opened with, as Undo does: it ends a wait for the catalog to
        run the field searches in, and a field's text the box held can be
        offered as an LCSC number from then on.
        """
        if event is not None and event.GetEventObject() is self.keyword:
            self._prefill_waiting = False
            self._keyword_from_field = False
        self.search_timer.StartOnce(750)

    def refresh_catalog(self) -> None:
        """Discard stale results and repopulate filters from the selected catalog."""
        self.search_timer.Stop()
        category = self.category.GetValue()
        self.clear_results()
        # Clear emits EVT_TEXT on Cocoa, even for an empty read-only combo.
        # Suppress callbacks until both filters contain the final catalog state.
        with wx.EventBlocker(self.category), wx.EventBlocker(self.subcategory):
            self.category.Clear()
            self.category.SetValue("")
            self.subcategory.Clear()
            self.subcategory.SetValue("")
            if not self.parent.is_catalog_available():
                self.result_count.SetLabel(
                    "Parts catalog unavailable; download it to search."
                )
                self._show_typed_lcsc_offer(None)
                self._show_prefill_note(())
                return
            categories = self.parent.library.categories
            self.category.AppendItems(categories)
            category = category if category in categories else "All"
            self.category.SetValue(category)
            if category != "All":
                self.subcategory.AppendItems(
                    self.parent.library.get_subcategories(category)
                )
        waiting, self._prefill_waiting = self._prefill_waiting, False
        if waiting and self.keyword.GetValue() == self.get_existing_selection(
            self.parts
        ):
            # The field searches were waiting for a catalog and nobody has
            # typed over the box since.
            self._search_prefills()
        else:
            self.search()

    def search(self, *_: object) -> list[Any]:
        """Search the library for parts that meet the search criteria.

        Returns the parts found, none when there is no catalog.  Any search
        but the selector's opening ones takes down the note about those: it no
        longer describes what is shown.
        """
        if not self._opening:
            self._show_prefill_note(())
        reselect, self._reselect_lcsc = self._reselect_lcsc, None
        if not self.parent.is_catalog_available():
            self.clear_results()
            self.result_count.SetLabel(
                "Parts catalog unavailable; download it to search."
            )
            self._show_typed_lcsc_offer(None)
            return []
        parameters = {
            "keyword": self.keyword.GetValue(),
            "manufacturer": self.manufacturer.GetValue(),
            "package": self.package.GetValue(),
            "category": self.category.GetValue(),
            "subcategory": self.subcategory.GetValue(),
            "part_no": self.part_no.GetValue(),
            "solder_joints": self.solder_joints.GetValue(),
            "basic": self.basic_checkbox.GetValue(),
            "extended": self.extended_checkbox.GetValue(),
            "preferred": self.preferred_checkbox.GetValue(),
            "stock": self.assert_stock_checkbox.GetValue(),
            "quantity": len(self.parts),
        }
        order = self._catalog_order()
        if order is not None:
            parameters["order_by"], parameters["ascending"] = order
        start = time.time()
        try:
            result = self.parent.library.search(parameters)
        except Exception:
            # The offer names the last search's number; a failed search must not
            # leave it up under a new keyword or for new targets.
            self._show_typed_lcsc_offer(None)
            raise
        self.logger.debug("len(result) %d", len(result))
        search_duration = time.time() - start
        self.populate_part_list(result, search_duration)
        if reselect is not None:
            self._select_lcsc(reselect)
        self.update_typed_lcsc_offer(result)
        return result

    def update_typed_lcsc_offer(self, parts: Any) -> None:
        """Offer the searched number when the results do not show it.

        A field's text the selector put in the box names a part by its MPN or
        part number, not by LCSC number: an MPN field's C8051 names the
        C8051F020 the results show, while the catalog lists another part as
        C8051.  So it is offered only once the user has edited the box.
        """
        if self._keyword_from_field:
            self._show_typed_lcsc_offer(None)
            return
        if self.parent.library.is_download_running():
            # Update library is rewriting the catalog, so no lookup can say whether
            # the number is listed; offer nothing until the new one is published.
            self._show_typed_lcsc_offer(None)
            return
        shown = {normalize_lcsc(row[_LCSC_FIELD]) for row in parts or ()}
        try:
            offer = typed_lcsc_offer(
                self.keyword.GetValue(),
                shown,
                lambda lcsc: self.parent._catalog_get_part_details(lcsc, strict=True),
            )
        except (sqlite3.Error, OSError) as error:
            self.logger.warning("Unable to look up the searched LCSC number: %s", error)
            offer = None
        self._show_typed_lcsc_offer(offer)

    def _show_typed_lcsc_offer(
        self, offer: Optional[tuple[str, str, dict[str, Any]]]
    ) -> None:
        """Show, relabel or hide the offer, keeping it clear of the result count."""
        previous, self._typed_lcsc_offer = self._typed_lcsc_offer, offer
        if offer is None and previous is None and not self._prefill_note_text:
            return
        # The result count's text changes width with every search, and a label
        # resizing itself never moves its neighbours, so a visible note or offer
        # is laid out again even when its own label is unchanged.
        self.typed_lcsc_button.SetLabel(offer[1] if offer else "")
        self.typed_lcsc_button.Show(offer is not None)
        self.Layout()

    def assign_typed_lcsc(self, *_: object) -> None:
        """Assign the offered number to this session's targets, as a pick would."""
        if self._typed_lcsc_offer is None:
            return
        lcsc, _label, details = self._typed_lcsc_offer
        wx.PostEvent(
            self.parent,
            AssignPartsEvent(
                lcsc=lcsc,
                type=details.get("type", ""),
                stock=details.get("stock", ""),
                references=tuple(self.parts),
                assignment_context=self.assignment_context,
            ),
        )
        self.Close()

    def get_highlight_text(self) -> str:
        """Return the active keyword search text for result highlighting.

        Each word is highlighted in every spelling the search looks for, so a
        10µF search highlights the 10uF and 10μF parts it found.
        """
        if not self.parent.settings.get("highlighting", {}).get("matches", True):
            return ""
        return " ".join(
            spelling
            for word in self.keyword.GetValue().split()
            for spelling in sign_spellings(word)
        )

    def update_subcategories(self, *_: object) -> None:
        """Update the possible subcategory selection."""
        if not self.parent.is_catalog_available():
            self.refresh_catalog()
            return
        self.subcategory.Clear()
        category = self.category.GetValue()
        if self.category.GetSelection() != wx.NOT_FOUND and category != "All":
            subcategories = self.parent.library.get_subcategories(category)
            self.subcategory.AppendItems(subcategories)

        # search now that categories might have changed
        self.search(None)

    def get_price(self, quantity, prices) -> float:
        """Find the price for the number of selected parts according to the price ranges."""
        return get_unit_price(quantity, prices)

    def populate_part_list(self, parts: Any, search_duration: float) -> None:
        """Populate the list with the result of the search."""
        search_duration_text = _format_duration(search_duration)
        start = time.time()
        self.clear_results()
        if parts is None:
            return
        limit_text = " (limited)" if len(parts) >= 1000 else ""
        rows = []
        for p in parts:
            db_row = {field: str(value) for field, value in zip(DB_FIELDS, p)}
            price = round(self.get_price(len(self.parts), db_row.get("Price", "")), 3)
            if price > 0:
                total_cost = round(price * len(self.parts), 3)
                db_row["Price"] = (
                    f"{len(self.parts)} parts: ${price} each / ${total_cost} total"
                )
            else:
                db_row["Price"] = "Error in price data"
            params = params_for_part(
                {
                    "description": db_row.get("Description", ""),
                    "category": db_row.get("First Category", ""),
                    "package": db_row.get("Package", ""),
                }
            )
            item = []
            for column in PARTSELECTOR_COLUMNS:
                if column.key == PARAMS_COLUMN_KEY:
                    item.append(params)
                elif column.db_field:
                    item.append(db_row.get(column.db_field, ""))
                else:
                    item.append("")
            rows.append(item)
        self.part_list_model.ReplaceAll(rows)
        render_duration = time.time() - start
        render_duration_text = _format_duration(render_duration)
        result_count_label = (
            f"{len(parts)} parts {limit_text}."
            f"Search in {search_duration_text}, "
            f"Render in {render_duration_text}."
        )
        self.result_count.SetLabel(result_count_label)

    def select_part(self, *_events: object) -> None:
        """Post the catalog choice with this session's captured target."""
        if self.part_list.GetSelectedItemsCount() > 0:
            item = self.part_list.GetSelection()
            wx.PostEvent(
                self.parent,
                AssignPartsEvent(
                    lcsc=self.part_list_model.get_lcsc(item),
                    type=self.part_list_model.get_type(item),
                    stock=self.part_list_model.get_stock(item),
                    references=tuple(self.parts),
                    assignment_context=self.assignment_context,
                ),
            )
            self.Close()

    def get_part_details(self, *_):
        """Fetch part details from LCSC and show them in a modeless dialog."""
        if self.part_list.GetSelectedItemsCount() > 0:
            item = self.part_list.GetSelection()
            dialog = PartDetailsDialog(self, self.part_list_model.get_lcsc(item))
            dialog.Show()

    def help(self, *_):
        """Show message box with help instructions."""
        title = "Help"
        text = (
            "Keywords\n"
            "Every word you type must appear in the part, in any order. A word "
            "also matches inside longer text: 0603 finds 0603WAF1002T5E. Case "
            "doesn't matter. Words are searched in the LCSC number, part number, "
            "description, package, manufacturer, category and library type. "
            "Words of one or two characters search the description only.\n"
            "\n"
            "Values\n"
            "A resistance, capacitance or inductance written with its unit (10kΩ, "
            "100nF, 4.7uH) isn't found inside a longer number: 1kΩ doesn't find "
            "5.1kΩ or 51kΩ. It can still match a part number that runs on past "
            "it, as STB100NF04T4 does for 100nF. "
            "Without the unit, 1k finds any text that contains 1k, and other units "
            "still match inside longer text: 50V also finds 150V.\n"
            "With the Ω written, m is milli and M is mega: 10mΩ finds milliohm "
            "parts such as shunts, 10MΩ finds megohm ones.\n"
            "µ also finds u, which is how the catalog mostly writes it, and in a "
            "value u also finds µ: 10uF and 10µF find the same parts. The Ω and "
            "µ buttons type those symbols at the cursor.\n"
            "\n"
            "The other fields each search their own column. With no keywords, "
            "only Part number starts a search.\n"
            "Results update as you type. At most 1000 parts are shown: the first "
            "1000 in the current sort order. If you see 1000, add a word or a "
            "filter."
        )
        wx.MessageBox(text, title, style=wx.ICON_INFORMATION)
