"""Contains the main window of the plugin."""

from __future__ import annotations

# pyright: reportMissingImports=false, reportMissingModuleSource=false
# ruff: noqa: I001, UP045

from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from copy import deepcopy
from datetime import datetime as dt
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Optional, Union
import logging
import os
import re
import sqlite3
import sys
import time

import pcbnew as kicad_pcbnew
import wx  # pylint: disable=import-error
import wx.dataview as dv  # pylint: disable=import-error
from wx import adv  # pylint: disable=import-error

from .board_part_edits import (
    BoardEditRecoveryError,
    apply_board_part_edits,
    board_part_edits_needed,
)
from .legacy_part_storage import retire_legacy_part_info
from .part_assignments import safe_assignment_value
from .saved_pcb_assignments import read_saved_pcb_assignments
from .legacy_board_coverage import (
    collect_saved_board_coverage,
    verify_saved_board_sources,
)
from .legacy_part_migration import (
    LegacyMigrationPlan,
    MigrationFootprint,
    migration_footprints,
    MigrationLink,
    plan_legacy_migration,
)
from .schematic_links import SchematicIndex
from .schematic_snapshot import capture_board
from .schematic_discovery import discover_project_schematics
from .legacy_migration_report import (
    record_legacy_migration_report,
    load_pending_legacy_migration_reports,
    acknowledge_legacy_migration_report,
    mark_legacy_migration_reports_retired,
)
from .bom_estimation.assembly_mode import classify_component_product_type
from .bom_estimation.help_text import show_bom_estimator_help
from .board_parts import (
    find_component,
    find_components,
    library_item_name,
    occupied_assignment,
    repeated_field_names,
    value_text,
    with_current_flags,
)
from .bom_widget import BomEstimatorController, BomEstimatorWidget
from .core.settings_persistence import (
    VariantPreferencePatch,
    load_settings_document,
    save_settings_document,
)
from .correction_data import Correction, match_correction
from .corrections import CorrectionManagerDialog
from .copper_zone_dialog import EmptyCopperZonesDialog
from .datamodel import PartListDataModel
from .dataview_highlight import (
    HighlightedTextRenderer,
    decode_highlighted_value,
)
from .derive_params import params_for_part
from .enrichment.cache import AssemblyMetadataCache
from .enrichment.worker import AssemblyMetadataLookup
from .events import (
    EVT_ASSIGN_PARTS_EVENT,
    EVT_BOM_DATA_CHANGED_EVENT,
    EVT_DOWNLOAD_COMPLETED_EVENT,
    EVT_DOWNLOAD_FINISHED_EVENT,
    EVT_DOWNLOAD_PROGRESS_EVENT,
    EVT_DOWNLOAD_STARTED_EVENT,
    EVT_LOGBOX_APPEND_EVENT,
    EVT_MESSAGE_EVENT,
    EVT_POPULATE_FOOTPRINT_LIST_EVENT,
    EVT_UNZIP_COMBINING_PROGRESS_EVENT,
    EVT_UNZIP_COMBINING_STARTED_EVENT,
    EVT_UNZIP_EXTRACTING_COMPLETED_EVENT,
    EVT_UNZIP_EXTRACTING_PROGRESS_EVENT,
    EVT_UNZIP_EXTRACTING_STARTED_EVENT,
    EVT_UPDATE_SETTING,
    BomDataChangedEvent,
    LogboxAppendEvent,
)
from .fabrication import Fabrication
from .fabrication_archive import ArchiveEntry
from .generate_hooks import format_hook_error, run_configured_hook
from .generation_review import (
    Finding,
    drc_failed_finding,
    drc_findings,
    empty_zone_findings,
    log_findings,
    needs_review,
    passive_value_findings,
    placeholder_findings,
    value_mismatch_findings,
)
from .generation_review_dialog import GenerationReviewDialog
from .helpers import (
    PLUGIN_PATH,
    GetScaleFactor,
    HighResWxSize,
    getVersion,
    loadBitmapScaled,
)
from .impedance.integration import ImpedanceControls, ImpedanceStorageError
from .impedance.model import ValidationError as ImpedanceValidationError
from .impedance.service import export_reports as export_impedance_reports
from .kicad_backend import BoardChanged, BoardSnapshot
from .kicad_backend.swig import SwigBackend
from .kicad_backend.swig.board_items import collection_items
from .kicad_backend.swig.read import board_identity, footprints_by_key
from .kicad_drc import DRCViolationCounter
from .lcsc import Lcsc, LcscDict, extract_lcsc
from .lcsc_entry_dialog import LcscEntryDialog
from .library import CorrectionState, Library, LibraryState
from .partdetails import PartDetailsDialog
from .part_preferences import PartPreferencesDialog
from .partselector import PartSelectorDialog
from .schematic_safety import (
    SchematicLockedError,
    authenticated_project_name,
    backup_schematics,
)
from .schematicexport import SchematicExport
from .search_prefill import field_prefills, prefill_search, shared_prefills
from .settings import SettingsDialog
from .store import Store
from .stock_concern import stock_concern_references
from .type_cell_tooltip import TypeCellTooltip
from .why_standard_dialog import WhyStandardDialog
from .window_layout import get_column_widths, restore_column_widths

FOOTPRINT_COLUMN_KEYS = {
    index: key
    for key, index in PartListDataModel.columns.items()
    if key not in {"TRAILING_SPACER_COL", "STANDARD_ONLY_COL", "ENRICH_COL"}
}

SCHEMATIC_PRE_WRITE_BACKUP_ZIP = "schematics-before-plugin-attributes.zip"
_OMIT_IMPEDANCE_REPORTS = object()

if TYPE_CHECKING:
    from .library import CorrectionSnapshot
    from .schematicexport import ExportOutcome

logging.getLogger("requests").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

ID_GENERATE = 0
ID_LAYERS = 1
ID_CORRECTIONS = 2
ID_PART_PREFERENCES = 3
ID_DOWNLOAD = 4
ID_SETTINGS = 5
ID_SELECT_PART = 6
ID_REMOVE_LCSC_NUMBER = 7
ID_SELECT_ALIKE = 8
ID_TOGGLE_BOM_POS = 9
ID_TOGGLE_BOM = 10
ID_TOGGLE_POS = 11
ID_PART_DETAILS = 12
ID_HIDE_BOM = 13
ID_HIDE_POS = 14
ID_CONTEXT_MENU_COPY_LCSC = wx.NewIdRef()
ID_CONTEXT_MENU_PASTE_LCSC = wx.NewIdRef()
ID_CONTEXT_MENU_ENTER_LCSC = wx.NewIdRef()
ID_CONTEXT_MENU_ADD_ROT_BY_REFERENCE = wx.NewIdRef()
ID_CONTEXT_MENU_ADD_ROT_BY_PACKAGE = wx.NewIdRef()
ID_CONTEXT_MENU_ADD_ROT_BY_NAME = wx.NewIdRef()
ID_CONTEXT_MENU_ADD_ROT_BY_LCSC = wx.NewIdRef()
ID_CONTEXT_MENU_APPLY_PART_PREFERENCES = wx.NewIdRef()
ID_CONTEXT_MENU_SAVE_PART_PREFERENCES = wx.NewIdRef()


@contextmanager
def _interactive_cursor() -> Iterator[None]:
    """Restore only the busy cursor scope that was active before the modal UI."""
    busy = wx.IsBusy()
    if busy:
        wx.EndBusyCursor()
    try:
        yield
    finally:
        if busy:
            wx.BeginBusyCursor()


def _read_impedance_for_generation(
    controls: Any, read: Callable[[], Any], logger: Any
) -> tuple[bool, Any]:
    """Recover unreadable storage or record explicit omission for this invocation."""
    while True:
        try:
            return True, read()
        except ImpedanceStorageError as error:
            with _interactive_cursor():
                action = controls.storage_error_action(error, allow_omit=True)
            if action == "omit":
                controls.verify_omission()
                logger.warning(
                    "User explicitly chose generation without impedance workbook and "
                    "HTML report this time; saved settings were preserved."
                )
                return True, _OMIT_IMPEDANCE_REPORTS
            if action != "retry":
                logger.warning(
                    "Generation cancelled: impedance settings unavailable (%s)", error
                )
                return False, None
            try:
                controls.retry_storage()
            except ImpedanceStorageError:
                continue


def _board_has_variants(board: Any) -> bool:
    """Detect native variants independently of catalog or project initialization."""
    variant_names = getattr(board, "GetVariantNamesForUI", None)
    return callable(variant_names) and len(tuple(variant_names())) > 1


class _LegacyMigrationAuditError(OSError):
    """A pending startup observation must remain available for a write retry."""


class _LegacyMigrationNoticeError(OSError):
    """Completed recovery could not be reflected in the migration notices."""


class KicadProvider:
    """KiCad implementation of the provider, see standalone_impl.py for the stub version."""

    def get_pcbnew(self):
        """Get the pcbnew instance."""
        return kicad_pcbnew


class JLCPCBTools(wx.Frame):
    """JLCPCBTools main application window."""

    def __init__(
        self,
        parent: Optional[wx.Window],
        kicad_provider: KicadProvider = KicadProvider(),
        board_action: Optional[Callable[[Callable[[], None]], None]] = None,
    ) -> None:
        self.library: Optional[Library] = None
        self._catalog_details: LcscDict[dict[str, Any]] = LcscDict()
        self._catalog_ready = False
        self._catalog_switch_pending = False
        self.store: Optional[Store] = None
        self._variant_controller = None
        self._closing = False
        self._saving_on_close = False
        self._generating = False
        self.pcbnew = kicad_provider.get_pcbnew()
        self.backend = SwigBackend(self.pcbnew)
        self._board_snapshot: Optional[BoardSnapshot] = None
        board = self.pcbnew.GetBoard()
        self._schematic_board_identity = board_identity(board)
        self._board_identity = board_identity(board)
        self._board_action = board_action
        self._board_unreliable = False
        self._ordinary_generating = False
        self._refreshing_board = False
        board_filename = str(board.GetFileName())
        if not board_filename.strip():
            raise ValueError("Save the PCB before opening the JLCPCB plugin.")
        board_suffix = os.path.splitext(board_filename)[1].lower()
        if board_suffix != ".kicad_pcb" or not os.path.isfile(board_filename):
            raise ValueError(
                "The PCB must have an existing .kicad_pcb file before opening "
                "the JLCPCB plugin."
            )
        # Catalog recovery must retain the table mode chosen at startup.
        self._variant_mode = _board_has_variants(board)
        while not wx.GetApp():
            time.sleep(1)
        wx.Frame.__init__(
            self,
            parent,
            id=wx.ID_ANY,
            title=f"JLCPCB Tools [ {getVersion()} ]",
            pos=wx.DefaultPosition,
            size=wx.Size(1300, 800),
            style=wx.DEFAULT_FRAME_STYLE,
        )
        # Host the form on a wx.Panel to retain tab navigation and native colours.
        self.content_panel = wx.Panel(self)
        self.window = wx.GetTopLevelParent(self)
        self.SetSize(HighResWxSize(self.window, wx.Size(1300, 800)))
        self.scale_factor = GetScaleFactor(self.window)
        self.project_path = os.path.split(self.pcbnew.GetBoard().GetFileName())[0]
        self.board_name = os.path.split(self.pcbnew.GetBoard().GetFileName())[1]
        self.schematic_name = f"{self.board_name.split('.')[0]}.kicad_sch"
        self.hide_bom_parts = False
        self.hide_pos_parts = False
        self.settings = {}
        self.load_settings()
        # Normalize and write-back BOM-estimator settings into the in-memory
        # dict so subsequent reads see canonical values. The on-disk JSON is
        # not rewritten here; the next settings change or window close saves it.
        general_settings = self.settings.setdefault("general", {})
        raw_board_count = general_settings.get("bom_estimator_boards", 5)
        try:
            self.bom_estimator_board_count = self._normalize_board_count(
                raw_board_count
            )
        except (TypeError, ValueError):
            self.bom_estimator_board_count = 5
        general_settings["bom_estimator_boards"] = self.bom_estimator_board_count
        self.bom_estimator_force_standard = bool(
            general_settings.get("bom_estimator_force_standard", False)
        )
        general_settings["bom_estimator_force_standard"] = (
            self.bom_estimator_force_standard
        )
        self.bom_estimator_show = bool(general_settings.get("bom_estimator_show", True))
        general_settings["bom_estimator_show"] = self.bom_estimator_show
        self.auto_select_alike = bool(
            self.settings.get("general", {}).get("select_alike_auto", False)
        )
        self.select_alike_in_progress = False
        self._part_preferences_applied_on_open = False
        self._project_storage_unavailable = False
        # Singleton reference for the modeless PartSelectorDialog. Re-invoking
        # "Select Part" while one is open re-targets it instead of opening a
        # second window.
        self._part_selector = None
        self._why_standard_dialog = None
        self.bom_estimator_decision = None
        self.assembly_lookup = AssemblyMetadataLookup(
            self._apply_assembly_metadata,
            self._refresh_bom_after_enrichment_update,
            lambda message: self.logger.warning(
                "Assembly enrichment failed: %s", message
            ),
        )
        # Latch used by on_bom_data_changed to coalesce a burst of mutations
        # into a single recompute. SQLite commits are synchronous, so async
        # event dispatch is safe to defer here.
        self._bom_recompute_scheduled = False
        self.Bind(wx.EVT_CLOSE, self.quit_dialog)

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
        # -------------------- Horizontal top buttons -------------------------
        # ---------------------------------------------------------------------

        self.upper_toolbar = wx.ToolBar(
            self.content_panel,
            wx.ID_ANY,
            wx.DefaultPosition,
            wx.Size(1300, -1),
            wx.TB_HORIZONTAL | wx.TB_TEXT | wx.TB_NODIVIDER,
        )

        self.generate_button = self.upper_toolbar.AddTool(
            ID_GENERATE,
            "Generate",
            loadBitmapScaled("fabrication.png", self.scale_factor),
            "Generate fabrication files for JLCPCB",
        )

        self.upper_toolbar.AddSeparator()

        self.layer_selection = adv.BitmapComboBox(
            self.upper_toolbar, ID_LAYERS, style=wx.CB_READONLY
        )

        layer_options = [
            "Auto",
            "1 Layer",
            "2 Layer",
            "4 Layer",
            "6 Layer",
            "8 Layer",
            "10 Layer",
            "12 Layer",
            "14 Layer",
            "16 Layer",
            "18 Layer",
            "20 Layer",
        ]

        for option in layer_options:
            self.layer_selection.Append(
                option,
                loadBitmapScaled(
                    "mdi-layers-triple-outline.png", self.scale_factor, True
                ),
            )

        self.layer_selection.SetSelection(0)

        self.upper_toolbar.AddControl(self.layer_selection)
        self._impedance = ImpedanceControls(self, self.upper_toolbar)

        self.upper_toolbar.AddStretchableSpace()

        self.correction_button = self.upper_toolbar.AddTool(
            ID_CORRECTIONS,
            "Corrections",
            loadBitmapScaled("mdi-format-rotate-90.png", self.scale_factor),
            "Manage part corrections",
        )

        self.part_preferences_button = self.upper_toolbar.AddTool(
            ID_PART_PREFERENCES,
            "Part preferences",
            loadBitmapScaled("mdi-selection.png", self.scale_factor),
            "Manage preferred LCSC parts for matching values and footprints across projects",
        )

        self.upper_toolbar.AddSeparator()

        self.download_button = self.upper_toolbar.AddTool(
            ID_DOWNLOAD,
            "Download",
            loadBitmapScaled("mdi-cloud-download-outline.png", self.scale_factor),
            "Download latest JLCPCB parts database",
        )

        self.settings_button = self.upper_toolbar.AddTool(
            ID_SETTINGS,
            "Settings",
            loadBitmapScaled("mdi-cog-outline.png", self.scale_factor),
            "Manage settings",
        )

        self.upper_toolbar.Realize()

        self.Bind(wx.EVT_TOOL, self.generate_fabrication_data, self.generate_button)
        self.Bind(wx.EVT_TOOL, self.manage_corrections, self.correction_button)
        self.Bind(
            wx.EVT_TOOL, self.manage_part_preferences, self.part_preferences_button
        )
        self.Bind(wx.EVT_TOOL, self.update_library, self.download_button)
        self.Bind(wx.EVT_TOOL, self.manage_settings, self.settings_button)

        # ---------------------------------------------------------------------
        # ------------------ Right side toolbar List --------------------------
        # ---------------------------------------------------------------------

        # An explicit width overrides GTK's content-based minimum size.
        self.right_toolbar = wx.ToolBar(
            self.content_panel,
            wx.ID_ANY,
            wx.DefaultPosition,
            wx.DefaultSize,
            wx.TB_VERTICAL | wx.TB_TEXT | wx.TB_NODIVIDER,
        )

        self.select_part_button = self.right_toolbar.AddTool(
            ID_SELECT_PART,
            "Assign LCSC number",
            loadBitmapScaled(
                "mdi-database-search-outline.png",
                self.scale_factor,
            ),
            "Assign a LCSC number to a footprint",
        )

        self.remove_lcsc_number_button = self.right_toolbar.AddTool(
            ID_REMOVE_LCSC_NUMBER,
            "Remove LCSC number",
            loadBitmapScaled(
                "mdi-close-box-outline.png",
                self.scale_factor,
            ),
            "Remove a LCSC number from a footprint",
        )

        self.select_alike_button = self.right_toolbar.AddCheckTool(
            ID_SELECT_ALIKE,
            "Auto-select alike",
            loadBitmapScaled(
                "mdi-checkbox-multiple-marked.png",
                self.scale_factor,
            ),
            wx.NullBitmap,
            "Automatically select footprints with the same value and footprint",
        )

        self.toggle_bom_pos_button = self.right_toolbar.AddTool(
            ID_TOGGLE_BOM_POS,
            "Toggle BOM & POS",
            loadBitmapScaled(
                "bom-pos.png",
                self.scale_factor,
            ),
            "Toggle exclude from BOM and POS attribute",
        )

        self.toggle_bom_button = self.right_toolbar.AddTool(
            ID_TOGGLE_BOM,
            "Toggle BOM",
            loadBitmapScaled(
                "mdi-format-list-bulleted.png",
                self.scale_factor,
            ),
            "Toggle exclude from BOM attribute",
        )

        self.toggle_pos_button = self.right_toolbar.AddTool(
            ID_TOGGLE_POS,
            "Toggle POS",
            loadBitmapScaled(
                "mdi-crosshairs-gps.png",
                self.scale_factor,
            ),
            "Toggle exclude from POS attribute",
        )

        self.part_details_button = self.right_toolbar.AddTool(
            ID_PART_DETAILS,
            "Part details",
            loadBitmapScaled(
                "mdi-text-box-search-outline.png",
                self.scale_factor,
            ),
            "Show details of an assigned LCSC part",
        )

        self.hide_bom_button = self.right_toolbar.AddCheckTool(
            ID_HIDE_BOM,
            "Hide excluded BOM",
            loadBitmapScaled(
                "mdi-eye-off-outline.png",
                self.scale_factor,
            ),
            wx.NullBitmap,
            "Hide excluded BOM parts",
        )

        self.hide_pos_button = self.right_toolbar.AddCheckTool(
            ID_HIDE_POS,
            "Hide excluded POS",
            loadBitmapScaled(
                "mdi-eye-off-outline.png",
                self.scale_factor,
            ),
            wx.NullBitmap,
            "Hide excluded POS parts",
        )

        self.Bind(wx.EVT_TOOL, self.select_part, self.select_part_button)
        self.Bind(wx.EVT_TOOL, self.remove_lcsc_number, self.remove_lcsc_number_button)
        self.Bind(wx.EVT_TOOL, self.toggle_select_alike, self.select_alike_button)
        self.Bind(wx.EVT_TOOL, self.toggle_bom_pos, self.toggle_bom_pos_button)
        self.Bind(wx.EVT_TOOL, self.toggle_bom, self.toggle_bom_button)
        self.Bind(wx.EVT_TOOL, self.toggle_pos, self.toggle_pos_button)
        self.Bind(wx.EVT_TOOL, self.get_part_details, self.part_details_button)
        self.Bind(wx.EVT_TOOL, self.OnBomHide, self.hide_bom_button)
        self.Bind(wx.EVT_TOOL, self.OnPosHide, self.hide_pos_button)

        self.right_toolbar.ToggleTool(ID_SELECT_ALIKE, self.auto_select_alike)

        self.right_toolbar.Realize()
        # Ensure the vertical toolbar is wide enough to avoid clipping tool
        # labels on Linux GTK / HiDPI without taking arbitrary extra space.
        toolbar_min_width = HighResWxSize(self.window, wx.Size(170, -1)).GetWidth()
        if hasattr(self.right_toolbar, "GetTextExtent"):
            with suppress(Exception):
                tool_labels = (
                    "Assign LCSC number",
                    "Remove LCSC number",
                    "Auto-select alike",
                    "Toggle BOM & POS",
                )
                text_widths = []
                for label in tool_labels:
                    extent = self.right_toolbar.GetTextExtent(label)
                    width = None
                    if hasattr(extent, "GetWidth") and callable(extent.GetWidth):
                        with suppress(Exception):
                            w = extent.GetWidth()
                            if isinstance(w, (int, float)):
                                width = w
                    if (
                        width is None
                        and hasattr(extent, "x")
                        and isinstance(extent.x, (int, float))
                    ):
                        width = extent.x
                    if width is None and isinstance(extent, (tuple, list)) and extent:
                        w = extent[0]
                        if isinstance(w, (int, float)):
                            width = w
                    if isinstance(width, (int, float)) and width > 0:
                        text_widths.append(width)
                if text_widths:
                    max_text_width = max(text_widths)
                    padding = HighResWxSize(self.window, wx.Size(24, -1)).GetWidth()
                    if max_text_width > 0:
                        toolbar_min_width = max(
                            toolbar_min_width, int(max_text_width + padding)
                        )
        self.right_toolbar.SetMinSize(wx.Size(toolbar_min_width, -1))

        # ---------------------------------------------------------------------
        # ----------------------- Footprint List ------------------------------
        # ---------------------------------------------------------------------

        table_sizer = wx.BoxSizer(wx.HORIZONTAL)
        table_sizer.SetMinSize(HighResWxSize(self.window, wx.Size(-1, 600)))

        self.footprint_list = dv.DataViewCtrl(
            self.content_panel,
            style=wx.BORDER_THEME | dv.DV_ROW_LINES | dv.DV_VERT_RULES | dv.DV_MULTIPLE,
        )

        reference = self.footprint_list.AppendTextColumn(
            "Ref", 0, width=50, mode=dv.DATAVIEW_CELL_INERT, align=wx.ALIGN_CENTER
        )
        value = self.footprint_list.AppendTextColumn(
            "Value (Name)",
            1,
            width=150,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )
        footprint = self.footprint_list.AppendTextColumn(
            "Footprint",
            2,
            width=250,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )
        params_renderer = HighlightedTextRenderer(
            value_decoder=self.decode_mainwindow_highlight_value,
            align=wx.ALIGN_CENTER,
        )
        params = dv.DataViewColumn(
            "LCSC Params",
            params_renderer,
            11,
            width=150,
            align=wx.ALIGN_CENTER,
        )
        self.footprint_list.AppendColumn(params)
        lcsc = self.footprint_list.AppendTextColumn(
            "LCSC", 3, width=100, mode=dv.DATAVIEW_CELL_INERT, align=wx.ALIGN_CENTER
        )
        type = self.footprint_list.AppendTextColumn(
            "Type", 4, width=100, mode=dv.DATAVIEW_CELL_INERT, align=wx.ALIGN_CENTER
        )
        self.footprint_list.AppendTextColumn(
            "Std",
            PartListDataModel.columns["STANDARD_ONLY_COL"],
            width=HighResWxSize(self.window, wx.Size(36, -1)).GetWidth(),
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
            flags=0,
        )
        stock = self.footprint_list.AppendTextColumn(
            "Stock", 5, width=100, mode=dv.DATAVIEW_CELL_INERT, align=wx.ALIGN_CENTER
        )
        bom = self.footprint_list.AppendIconTextColumn(
            "BOM", 6, width=50, mode=dv.DATAVIEW_CELL_INERT
        )
        pos = self.footprint_list.AppendIconTextColumn(
            "POS", 7, width=50, mode=dv.DATAVIEW_CELL_INERT
        )
        dnp = self.footprint_list.AppendIconTextColumn(
            "POP", 8, width=50, mode=dv.DATAVIEW_CELL_INERT
        )
        price = self.footprint_list.AppendTextColumn(
            "BOM Price",
            PartListDataModel.columns["PRICE_COL"],
            width=100,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )
        correction = self.footprint_list.AppendTextColumn(
            "Correction",
            9,
            width=120,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )
        side = self.footprint_list.AppendTextColumn(
            "Side",
            10,
            width=50,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )
        trailing_spacer = self.footprint_list.AppendTextColumn(
            " ",
            PartListDataModel.columns["TRAILING_SPACER_COL"],
            width=24,
            mode=dv.DATAVIEW_CELL_INERT,
            align=wx.ALIGN_CENTER,
        )

        reference.SetSortable(True)
        value.SetSortable(True)
        footprint.SetSortable(True)
        lcsc.SetSortable(True)
        type.SetSortable(True)
        stock.SetSortable(True)
        price.SetSortable(True)
        bom.SetSortable(True)
        pos.SetSortable(False)
        dnp.SetSortable(True)
        correction.SetSortable(True)
        side.SetSortable(True)
        params.SetSortable(True)
        trailing_spacer.SetSortable(False)

        table_sizer.Add(self.footprint_list, 20, wx.ALL | wx.EXPAND, 5)

        # Auto select alike can turn one click into hundreds of rows (#933).
        self.selection_count_label = wx.StaticText(self.content_panel, label="")
        self.update_selection_count(0)

        self.footprint_list.Bind(
            dv.EVT_DATAVIEW_SELECTION_CHANGED, self.OnFootprintSelected
        )

        self.footprint_list.Bind(dv.EVT_DATAVIEW_ITEM_ACTIVATED, self.select_part)

        self.footprint_list.Bind(dv.EVT_DATAVIEW_ITEM_CONTEXT_MENU, self.OnRightDown)

        table_sizer.Add(self.right_toolbar, 0, wx.EXPAND, 5)
        # ---------------------------------------------------------------------
        # --------------------- Bottom Logbox and Gauge -----------------------
        # ---------------------------------------------------------------------
        self.logbox = wx.TextCtrl(
            self.content_panel,
            wx.ID_ANY,
            wx.EmptyString,
            wx.DefaultPosition,
            wx.DefaultSize,
            wx.TE_MULTILINE | wx.TE_READONLY,
        )
        self.logbox.SetMinSize(HighResWxSize(self.window, wx.Size(-1, 150)))
        self.gauge = wx.Gauge(
            self.content_panel,
            wx.ID_ANY,
            100,
            wx.DefaultPosition,
            HighResWxSize(self.window, wx.Size(100, -1)),
            wx.GA_HORIZONTAL,
        )
        self.gauge.SetValue(0)
        self.gauge.SetMinSize(HighResWxSize(self.window, wx.Size(-1, 5)))

        # ---------------------------------------------------------------------
        # ---------------------- BOM Cost Estimator ---------------------------
        # ---------------------------------------------------------------------

        self.bom_widget = BomEstimatorWidget(
            self.content_panel,
            window=self.window,
            board_count=self.bom_estimator_board_count,
            force_standard=self.bom_estimator_force_standard,
            on_board_count_spin=self.on_bom_estimator_board_count_spinctrl,
            on_board_count_text=self.on_bom_estimator_board_count_text,
            on_board_count_text_timer=self.on_bom_estimator_board_count_text_timer,
            on_force_standard_changed=self.on_bom_estimator_force_standard_changed,
            on_details=self.show_assembly_mode_details,
            on_help=self.show_bom_estimator_help,
        )

        # Backward-compatible aliases while BOM logic is still in this class.
        self.estimator_sizer = self.bom_widget.sizer
        estimator_sizer = self.estimator_sizer
        self.bom_estimator_boards_input = self.bom_widget.boards_input
        self.bom_estimator_text_timer = self.bom_widget.text_timer
        self.bom_estimator_standard_checkbox = self.bom_widget.standard_checkbox
        self.bom_estimator_help_button = self.bom_widget.help_button
        self.bom_estimator_summary = self.bom_widget.summary_label

        # This status must exist before init_data() first populates the list.
        # Invalid stored corrections remain repairable through the manager.
        self.correction_status = wx.StaticText(self.content_panel, label="")
        self.project_storage_status = wx.StaticText(self.content_panel, label="")
        self.project_storage_status.Hide()
        self.correction_status.Hide()

        # ---------------------------------------------------------------------
        # ---------------------- Main Layout Sizer ----------------------------
        # ---------------------------------------------------------------------

        self.SetSizeHints(HighResWxSize(self.window, wx.Size(1000, -1)), wx.DefaultSize)
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(self.upper_toolbar, 0, wx.ALL | wx.EXPAND, 5)
        layout.Add(estimator_sizer, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 5)
        layout.Add(
            self.project_storage_status,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND,
            5,
        )
        layout.Add(
            self.correction_status,
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND,
            5,
        )
        layout.Add(table_sizer, 20, wx.ALL | wx.EXPAND, 5)
        layout.Add(self.selection_count_label, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)
        layout.Add(self.logbox, 0, wx.ALL | wx.EXPAND, 5)
        layout.Add(self.gauge, 0, wx.ALL | wx.EXPAND, 5)

        self.content_panel.SetSizer(layout)
        frame_layout = wx.BoxSizer(wx.VERTICAL)
        frame_layout.Add(self.content_panel, 1, wx.EXPAND)
        self.SetSizer(frame_layout)
        self.Layout()
        self.bom_widget.set_visible(self.bom_estimator_show)
        self.Layout()
        self.Centre(wx.BOTH)
        restore_column_widths(
            self.footprint_list,
            self.settings.get("mainwindow", {}).get("column_widths", {}),
            FOOTPRINT_COLUMN_KEYS,
        )
        self._layout_ready = True

        # ---------------------------------------------------------------------
        # ------------------------ Custom Events ------------------------------
        # ---------------------------------------------------------------------

        self.Bind(EVT_MESSAGE_EVENT, self.display_message)
        self.Bind(EVT_ASSIGN_PARTS_EVENT, self.assign_parts)
        self.Bind(EVT_POPULATE_FOOTPRINT_LIST_EVENT, self.populate_footprint_list)
        self.Bind(EVT_UPDATE_SETTING, self.update_settings)

        self.Bind(EVT_DOWNLOAD_STARTED_EVENT, self.download_started)
        self.Bind(EVT_DOWNLOAD_PROGRESS_EVENT, self.download_progress)
        self.Bind(EVT_DOWNLOAD_COMPLETED_EVENT, self.download_completed)
        self.Bind(EVT_DOWNLOAD_FINISHED_EVENT, self.download_finished)

        self.Bind(EVT_UNZIP_COMBINING_STARTED_EVENT, self.unzip_combining_started)
        self.Bind(EVT_UNZIP_COMBINING_PROGRESS_EVENT, self.unzip_combining_progress)
        self.Bind(EVT_UNZIP_EXTRACTING_STARTED_EVENT, self.unzip_extracting_started)
        self.Bind(EVT_UNZIP_EXTRACTING_PROGRESS_EVENT, self.unzip_extracting_progress)
        self.Bind(EVT_UNZIP_EXTRACTING_COMPLETED_EVENT, self.unzip_extracting_completed)

        self.Bind(EVT_LOGBOX_APPEND_EVENT, self.logbox_append)
        self.Bind(EVT_BOM_DATA_CHANGED_EVENT, self.on_bom_data_changed)

        self.enable_part_specific_toolbar_buttons(False)

        self.init_logger()
        self.partlist_data_model = PartListDataModel(
            self.scale_factor,
            simplify_stock=self.settings.get("general", {}).get("simplify_stock", True),
        )
        self.footprint_list.AssociateModel(self.partlist_data_model)
        self._assembly_tooltip_text = ""
        self._footprint_list_main_window = (
            self.footprint_list.GetMainWindow() or self.footprint_list
        )
        self._type_cell_tooltip = TypeCellTooltip(
            self.footprint_list,
            PartListDataModel.columns["TYPE_COL"],
            self.partlist_data_model.get_assembly_tooltip,
            self._set_assembly_tooltip,
        )
        self.bom_estimator_controller = BomEstimatorController(
            read_parts=self.read_assembly_parts,
            get_part_details=self._bom_get_part_details,
            get_board=self._held_board,
            is_force_standard_enabled=lambda: self.bom_estimator_force_standard,
            set_price_label=self.partlist_data_model.set_bom_price,
            set_standard_only_refs=self._set_standard_only_refs,
            set_summary_text=self.bom_widget.set_summary_text,
            set_details_button_label=self.bom_widget.set_details_button_label,
        )

        try:
            self.init_data()
        except Exception:
            root = logging.getLogger()
            for name in ("logging_handler1", "logging_handler2"):
                handler = getattr(self, name, None)
                if handler is not None:
                    root.removeHandler(handler)
            self.Destroy()
            raise
        self.Bind(wx.EVT_ACTIVATE, self.on_window_activated)

    def Layout(self) -> bool:
        """Lay out the form after resizing or changing the visible controls."""
        result = wx.Frame.Layout(self)
        panel = getattr(self, "content_panel", None)
        if panel:
            panel.Layout()
        return result

    def init_data(self, *, download_if_missing: bool = True) -> None:
        """Initialize the library and populate the main window."""
        if controller := getattr(self, "_variant_controller", None):
            controller.catalog_changed()
            return
        try:
            self.init_library()
            self.init_fabrication()
            self.init_store()
            if self.library.state == LibraryState.UPDATE_NEEDED:
                if download_if_missing:
                    self.library.update()
                else:
                    self._clear_catalog_views()
        except (sqlite3.Error, OSError, ValueError, BoardChanged) as error:
            self._set_project_storage_error(error)

        self.logger.debug("kicad version: %s", kicad_pcbnew.GetBuildVersion())

    def _legacy_board(self) -> Any:
        """Return the live SWIG board, after checking it is still the one opened.

        Transitional: for code that still plots, saves, runs DRC, reads
        drawings and variants, or checks the board through SWIG. Reads of
        footprints go through ``_read_board`` instead.
        """
        board = self.pcbnew.GetBoard()
        identity = board_identity(board)
        if identity != getattr(self, "_board_identity", identity):
            raise BoardChanged(
                "The PCB was closed, replaced, or saved under another name. "
                "Reopen JLCPCB Tools."
            )
        if getattr(self, "_board_unreliable", False):
            raise BoardChanged(
                "A board edit could not be restored. Inspect the PCB and reopen JLCPCB Tools."
            )
        if not getattr(self, "_variant_mode", False) and _board_has_variants(board):
            raise BoardChanged(
                "The PCB now contains variants. Reopen JLCPCB Tools to edit them."
            )
        return board

    def _read_board(self) -> BoardSnapshot:
        """Read the open board again through the backend and hold the snapshot.

        The live board is checked first, as for every board access, so the
        snapshot is of the board this window was opened for. Inside
        ``_reading_once`` only the first read reads the board.
        """
        self._legacy_board()
        once = getattr(self, "_read_once", None)
        if once:
            return once[0]
        snapshot = self.backend.snapshot()
        self._board_snapshot = snapshot
        if once is not None:
            once.append(snapshot)
        return snapshot

    @contextmanager
    def _reading_once(
        self,
        snapshot: Optional[BoardSnapshot] = None,  # noqa: UP045
    ) -> Iterator[list[BoardSnapshot]]:
        """Read the board at most once in the block; later reads take that read.

        A refresh runs on the main thread and edits nothing, so nothing can
        change the board before it ends: the parts list, enrichment, stock
        concerns and the estimate can share one read. ``snapshot`` is a read
        the block starts from instead. The block gets the read, once made.
        """
        if getattr(self, "_read_once", None) is not None:
            yield self._read_once
            return
        self._read_once = [] if snapshot is None else [snapshot]
        try:
            yield self._read_once
        finally:
            self._read_once = None

    def _legacy_footprints(self, keys: Iterable[str]) -> dict[str, Any]:
        """Return live SWIG footprints by key, for edits and the editor selection.

        Transitional, until edits and selection go through the backend.
        """
        return footprints_by_key(self._legacy_board(), keys)

    def _held_board(self) -> BoardSnapshot:
        """Return the snapshot last read, once the board is checked to be open.

        The window reads the board again when the parts list is rebuilt,
        which activation does, and after each of its own edits.
        """
        self._legacy_board()
        snapshot = getattr(self, "_board_snapshot", None)
        return snapshot if snapshot is not None else self._read_board()

    def on_window_activated(self, event: wx.ActivateEvent) -> None:
        """Refresh external PCB edits and undo without applying opening preferences."""
        event.Skip()
        if not event.GetActive():
            # The board can change while another window is active, so the
            # next list rebuild says again what it finds, and no estimate
            # reuses this activation's read.
            self._repeated_fields_noted = False
            self._activation_read = None
        if (
            not event.GetActive()
            or getattr(self, "_closing", False)
            or getattr(self, "_refreshing_board", False)
            or getattr(self, "_ordinary_generating", False)
            or getattr(self, "_variant_controller", None)
            or self.store is None
        ):
            return
        self._refreshing_board = True
        try:
            with self._reading_once() as read:
                self._legacy_board()
                self._refresh_footprints_preserving_selection()
                self.start_assembly_enrichment()
                self.recompute_stock_concerns()
                self.recompute_bom_estimate()
            # The estimate the list rebuild schedules finishes this refresh.
            self._activation_read = read[0] if read else None
        except (BoardChanged, OSError, sqlite3.Error) as error:
            self._set_project_storage_error(error)
        finally:
            self._refreshing_board = False

    def _refresh_footprints_preserving_selection(self) -> None:
        """Rebuild native rows while retaining selected component references.

        A rebuild that keeps the rows, rewriting them in place, leaves the
        view and its selection as they are. One that replaces them resets the
        view, so the selection is put back.
        """
        selected = {
            self.partlist_data_model.get_reference(item)
            for item in self.footprint_list.GetSelections()
        }
        before = list(self.partlist_data_model.get_all())
        self.populate_footprint_list()
        after = self.partlist_data_model.get_all()
        if len(after) == len(before) and all(
            new is old for new, old in zip(after, before)
        ):
            return
        for row in after:
            if row[PartListDataModel.columns["REF_COL"]] in selected:
                self.footprint_list.Select(self.partlist_data_model.ObjectToItem(row))
        self.update_selection_count()

    def _apply_board_change(
        self,
        change: Callable[[], None],
        action: str,
        *,
        needs_change: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Execute one native edit before publishing its dependent UI state."""
        try:
            self._legacy_board()
            if getattr(self, "_ordinary_generating", False):
                raise RuntimeError("Finish generation before editing part assignments.")
            if needs_change is not None and not needs_change():
                return True

            def apply() -> None:
                self._legacy_board()
                change()

            callback = getattr(self, "_board_action", None)
            if callback is None:
                apply()
            else:
                callback(apply)
            self._read_board()
        except (BoardChanged, BoardEditRecoveryError) as error:
            self._board_unreliable = True
            self._set_project_storage_error(error)
            return False
        except Exception as error:
            self.logger.warning("Unable to %s: %s", action, error)
            return False
        # Redraw failure cannot undo a verified native transaction or suppress
        # publication of its current assignment in the plugin's own controls.
        try:
            refresh = getattr(self.pcbnew, "Refresh", None)
            if callable(refresh):
                refresh()
        except Exception as error:
            self.logger.warning("Unable to redraw the PCB after %s: %s", action, error)
        return True

    def _set_standard_only_refs(self, refs: Iterable[str]) -> None:
        """Update computed Standard-only cells and refresh the current row help."""
        self.partlist_data_model.set_standard_only_refs(refs)
        self.footprint_list.Refresh()
        self._refresh_assembly_tooltip()

    def _refresh_assembly_tooltip(self) -> None:
        """Re-hit-test row help after metadata changes without retaining stale items."""
        tooltip = getattr(self, "_type_cell_tooltip", None)
        if tooltip is not None:
            tooltip.refresh()

    def _set_assembly_tooltip(self, text: str) -> None:
        """Replace changed row help while leaving an unchanged tooltip visible."""
        if text == self._assembly_tooltip_text:
            return
        self._assembly_tooltip_text = text
        if text:
            self._footprint_list_main_window.SetToolTip(wx.ToolTip(text))
        else:
            self._footprint_list_main_window.UnsetToolTip()

    def is_catalog_available(self) -> bool:
        """Report whether the selected catalog has completed initialization."""
        return self.library is not None and getattr(self, "_catalog_ready", True)

    def _invalidate_catalog_details(self) -> None:
        """Start a fresh raw-details snapshot for the current catalog."""
        # Part-keyed and strict, so a string key fails where it is used
        # rather than being written and never read.
        self._catalog_details = LcscDict()

    def _catalog_get_part_details(
        self,
        lcsc: Union[Lcsc, str],
        *,
        strict: bool = False,
        refresh_rows: bool = True,
    ) -> dict[str, Any]:
        """Reuse raw catalog records, distinguishing confirmed misses from failures.

        A record read for the first time is shown in the rows that carry its
        number, unless ``refresh_rows`` is false: a list rebuild passes that,
        since it is about to rewrite every row with the records it reads.
        """
        # Keyed on the parsed part, so every key names a part and a value that
        # names none is neither looked up nor cached.
        part = Lcsc.parse(lcsc)
        if part is None or not self.is_catalog_available():
            return {}
        if not hasattr(self, "_catalog_details"):
            self._invalidate_catalog_details()
        if part not in self._catalog_details:
            if self.library.is_download_running():
                # Update library rewrites the catalog file in place while it stays
                # published, so a number not read before is unknown until the new
                # catalog replaces it. Nothing is cached for it meanwhile.
                return {}
            try:
                self._catalog_details[part] = deepcopy(
                    self.library.get_part_details(str(part))
                )
            except (sqlite3.Error, OSError) as error:
                if strict:
                    raise
                self.logger.warning("Unable to read catalog part %s: %s", part, error)
                return {}
            details = self._catalog_details[part]
            if refresh_rows:
                self.partlist_data_model.set_catalog_details(
                    str(part),
                    details.get("type", ""),
                    details.get("stock", ""),
                    params_for_part(details),
                )
        return deepcopy(self._catalog_details[part])

    def _bom_get_part_details(self, lcsc: str) -> dict[str, Any]:
        """Share the current raw catalog snapshot with estimator callbacks."""
        return self._catalog_get_part_details(lcsc)

    def _refresh_catalog_views(self) -> None:
        """Replace catalog-dependent display, concerns, prices and selector results."""
        if not getattr(self, "_variant_controller", None):
            self.populate_footprint_list()
        self._refresh_catalog_outputs()

    def _refresh_catalog_outputs(self) -> None:
        """Refresh computed catalog values and the open selector after row changes."""
        if controller := getattr(self, "_variant_controller", None):
            controller.catalog_changed()
        else:
            self.recompute_stock_concerns()
            self.recompute_bom_estimate()
        selector = getattr(self, "_part_selector", None)
        if selector is not None:
            selector.refresh_catalog()

    def _clear_catalog_views(self) -> None:
        """Discard supply and prices when catalog replacement cannot be trusted."""
        self._catalog_ready = False
        self._invalidate_catalog_details()
        self._refresh_catalog_views()

    def _publish_catalog(self) -> None:
        """Validate catalog consumers before publishing a fresh initialized snapshot."""
        self._catalog_ready = False
        self._invalidate_catalog_details()
        try:
            if not self.library.has_usable_parts_catalog(check_integrity=False):
                raise sqlite3.DatabaseError(
                    "The parts catalog is unreadable or incomplete. Download it again."
                )
            self._update_library_title()
            self.library.category_map = {}
            self._catalog_ready = True
            if self.store is None:
                self.init_store()
                if self.store is None:
                    return
            else:
                self._initialize_catalog_parts()
            self._refresh_catalog_outputs()
        except (sqlite3.Error, OSError, ValueError) as error:
            self.library.state = LibraryState.UPDATE_NEEDED
            self._set_project_storage_error(error)
            self._clear_catalog_views()

    def quit_dialog(self, event: Optional[wx.Event] = None) -> None:
        """Save the schematic before releasing any resources needed for a retry."""
        close_event = event if callable(getattr(event, "CanVeto", None)) else None
        forced = close_event is not None and not close_event.CanVeto()

        def veto() -> None:
            """Let native Close() report that the window remains open."""
            if close_event is not None and close_event.CanVeto():
                close_event.Veto()

        if getattr(self, "_closing", False):
            return
        if getattr(self, "_saving_on_close", False):
            if forced:
                self._forced_close_pending = True
                for child in self.GetChildren():
                    if isinstance(child, wx.Dialog) and child.IsModal():
                        child.EndModal(wx.ID_CANCEL)
            else:
                veto()
            return
        # Modal callers still need their dialog and parent after ShowModal returns.
        modal_children = [
            child
            for child in self.GetChildren()
            if isinstance(child, wx.Dialog) and child.IsModal()
        ]
        logger = logging.getLogger(__name__)
        logger.info("quit_dialog()")
        controller = getattr(self, "_variant_controller", None)

        def is_generating() -> bool:
            return getattr(self, "_generating", False) or (
                controller is not None and controller.session.generating
            )

        if modal_children or is_generating():
            if forced:
                self._forced_close_pending = True
                if not getattr(self, "_forced_close_waiting", False):
                    self._forced_close_waiting = True

                    def finish_close() -> None:
                        # Wait for modal callers and generation finally blocks to
                        # finish using the controls before destroying their parent.
                        if not self or self._closing:
                            return
                        if any(modal_children) or is_generating():
                            wx.CallLater(25, finish_close)
                        else:
                            self._forced_close_waiting = False
                            self.Close(force=True)

                    wx.CallLater(25, finish_close)
                for child in modal_children:
                    child.EndModal(wx.ID_CANCEL)
            else:
                veto()
            return
        if getattr(self, "store", None) is not None and not getattr(
            self, "_project_storage_unavailable", False
        ):
            self._saving_on_close = True
            try:
                saved = self.export_to_schematic(interactive=not forced)
            finally:
                self._saving_on_close = False
            forced = forced or getattr(self, "_forced_close_pending", False)
            if saved is False and not forced:
                veto()
                return
        if lookup := getattr(self, "assembly_lookup", None):
            lookup.close()
        tooltip = getattr(self, "_type_cell_tooltip", None)
        if tooltip is not None:
            tooltip.stop()
        self._closing = True
        layout_ready = getattr(self, "_layout_ready", False)
        selector = getattr(self, "_part_selector", None)
        try:
            impedance = getattr(self, "_impedance", None)
            close_impedance = getattr(impedance, "close", None)
            if callable(close_impedance):
                close_impedance()
            if controller is not None:
                controller.close()
            if layout_ready:
                self.settings.setdefault("mainwindow", {})["column_widths"] = (
                    get_column_widths(self.footprint_list, FOOTPRINT_COLUMN_KEYS)
                )
                if not selector:
                    self.save_settings()
        except OSError:
            logger.exception("Unable to save window layout")
        finally:
            try:
                if selector:
                    # Its close handler saves both windows' updated settings once.
                    selector.Close()
            finally:
                try:
                    why_standard_dialog = getattr(self, "_why_standard_dialog", None)
                    if why_standard_dialog:
                        why_standard_dialog.Close()
                finally:
                    root = logging.getLogger()
                    with suppress(AttributeError):
                        root.removeHandler(self.logging_handler1)
                    with suppress(AttributeError):
                        root.removeHandler(self.logging_handler2)
                    self.Destroy()

    def init_library(self) -> None:
        """Initialize the parts library and start a new catalog snapshot."""
        self._catalog_ready = False
        self._invalidate_catalog_details()
        self.library = Library(self)
        try:
            if (
                self.library.state == LibraryState.INITIALIZED
                and not self.library.has_usable_parts_catalog(check_integrity=False)
            ):
                raise sqlite3.DatabaseError(
                    "The parts catalog is unreadable or incomplete. Download it again."
                )
            self._update_library_title()
        except (sqlite3.Error, OSError, ValueError):
            self.library.state = LibraryState.UPDATE_NEEDED
            raise
        self._catalog_ready = self.library.state == LibraryState.INITIALIZED

    def _update_library_title(self) -> None:
        """Show metadata from the currently active catalog after initialization."""
        meta = self.library.get_parts_db_info()
        if meta is not None:
            if not isinstance(meta.last_update, str):
                raise ValueError(
                    "The parts catalog update date must be an ISO date string."
                )
            last_update = dt.fromisoformat(meta.last_update).strftime("%Y-%m-%d %H:%M")
            self.SetTitle(
                f"JLCPCB Tools [ {getVersion()} ] | Last database update: {last_update}",
            )
            self.logger.debug(
                "JLCPCB version %s, last database update %s, part count %d, size (bytes) %d",
                getVersion(),
                meta.last_update,
                meta.part_count,
                meta.size,
            )
        else:
            self.SetTitle(
                f"JLCPCB Tools [ {getVersion()} ] | Last database update: No DB found",
            )
            self.logger.debug("JLCPCB version %s, no parts db info found", getVersion())

    def init_store(self) -> None:
        """Initialize fabrication and the appropriate native or ordinary assignments."""
        project_db_preexisted = Path(
            os.path.join(self.project_path, "jlcpcb", "project.db")
        ).is_file()
        if controller := getattr(self, "_variant_controller", None):
            try:
                controller.session._check_board()
                self.store = controller.cache
                self._migrate_legacy_assignments()
                if getattr(self, "_board_unreliable", False):
                    return
                controller.refresh()
                if not controller.session.reliable:
                    raise ValueError(
                        "Variant data is unavailable. Reopen JLCPCB Tools before continuing."
                    )
                self.store = controller.cache
                self._set_project_storage_error(None)
                self._impedance.attach_store(self.store)
                controller._update_enabled()
                self._maybe_show_schematic_storage_notice(project_db_preexisted)
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
                self._set_project_storage_error(error)
                controller._update_enabled()
            return
        try:
            if getattr(self, "fabrication", None) is None:
                self.init_fabrication()
            board = self._legacy_board()
            if not self._variant_mode and _board_has_variants(board):
                raise ValueError(
                    "The PCB now contains variants. Reopen JLCPCB Tools to edit them."
                )
            self.assembly_lookup.invalidate()
            if self._variant_mode:
                from .variant.store import VariantStore

                self.store = VariantStore(
                    self,
                    self.project_path,
                    board,
                    assembly_metadata=self._assembly_metadata_cache(),
                )
            else:
                self.store = Store(
                    self,
                    self.project_path,
                    assembly_metadata=self._assembly_metadata_cache(),
                )
            self._set_project_storage_error(None)
            self._migrate_legacy_assignments()
            if getattr(self, "_board_unreliable", False):
                return
            self._impedance.attach_store(self.store)
            self._maybe_show_schematic_storage_notice(project_db_preexisted)
            if self._variant_mode:
                from .variant.controller import VariantMainController

                self._variant_controller = VariantMainController(self, self.store)
                self._variant_controller.start_enrichment()
                return
            self._initialize_catalog_parts()
        except (sqlite3.Error, OSError, ValueError, BoardChanged) as error:
            self._set_project_storage_error(error)

    def _assembly_metadata_path(self) -> Optional[str]:
        """Return the current data folder's global.db, or None without one."""
        path = getattr(getattr(self, "library", None), "global_db_file", "")
        return path if isinstance(path, str) and path.strip() else None

    def _assembly_metadata_cache(self) -> AssemblyMetadataCache:
        """Open the supplier facts saved in the current data folder's global.db.

        Without a library or its database path the facts last only as long as
        the store, as they did before they were saved.
        """
        return AssemblyMetadataCache(
            self._assembly_metadata_path(), getattr(self, "logger", None)
        )

    def _rebind_assembly_metadata(self) -> None:
        """Move the open store to the facts of a newly chosen data folder.

        Lookups still in flight then record their facts in the new folder,
        which is right because the facts belong to the part, not the board.
        A design-variant window keeps its store on the controller while a
        storage error has cleared ``self.store``; that store moves too, so the
        recovery that restores it reads the new folder.
        """
        store = getattr(self, "store", None) or getattr(
            getattr(self, "_variant_controller", None), "cache", None
        )
        if (
            store is not None
            and store.assembly_metadata.path != self._assembly_metadata_path()
        ):
            store.assembly_metadata = self._assembly_metadata_cache()

    def _migration_footprints(
        self, board: BoardSnapshot
    ) -> tuple[tuple[MigrationFootprint, ...], Any, dict[str, Any]]:
        """Capture detached recovery values, and the live footprints to edit."""
        snapshot = capture_board(board)
        parts = migration_footprints(snapshot.parts, board)
        # The capture refuses footprints sharing a UUID, so each UUID is a key.
        footprints = self._legacy_footprints(part.component_id for part in parts)
        return parts, snapshot, footprints

    def _legacy_migration_state(
        self,
    ) -> tuple[LegacyMigrationPlan, tuple[object, ...], dict[str, Any]]:
        """Read current recovery coverage without changing native or stored values."""
        dbfile = self.store.dbfile
        initial = plan_legacy_migration(dbfile, (), lambda _component_id: None)
        if not initial.active_table:
            return initial, (), {}
        if not initial.rows or all(row.status == "ignored" for row in initial.rows):
            return initial, ((),), {}
        board = self._read_board()
        parts, snapshot, footprints = self._migration_footprints(board)
        project_name = authenticated_project_name(self.pcbnew, self.project_path)
        discovery = discover_project_schematics(
            self.project_path,
            getattr(self, "board_name", os.path.basename(board.info.file_name)),
            project_name,
        )
        if discovery.status == "unresolved":
            raise ValueError("; ".join(discovery.diagnostics))
        root_uuids = dict(getattr(discovery, "root_uuids", ()))
        index_options = {"shared_project": bool(project_name) or bool(root_uuids)}
        if root_uuids:
            index_options["root_uuids"] = root_uuids
        index = SchematicIndex.from_paths(discovery.paths, **index_options)
        links = {}
        for part in snapshot.parts:
            if discovery.status == "absent":
                links[part.component_id] = MigrationLink("no_schematic")
            elif part.schematic_path in {"", "/"}:
                links[part.component_id] = MigrationLink("pcb_only")
            else:
                component = index.resolve_component(part.schematic_path)
                if not component.resolved:
                    links[part.component_id] = MigrationLink(
                        "unresolved", reason="; ".join(component.issues)
                    )
                    continue
                links[part.component_id] = MigrationLink(
                    "linked",
                    members=tuple(
                        (member.target.assignment, member.target.lcsc)
                        for member in component.members
                    ),
                    target_ids=tuple(
                        sorted({member.target.key for member in component.members})
                    ),
                    covered_occurrences=tuple(
                        sorted(
                            {
                                (*member.target.key, member.path)
                                for member in component.members
                            }
                        )
                    ),
                    expected_occurrences=tuple(
                        sorted(
                            {
                                (*member.target.key, path)
                                for member in component.members
                                for path in member.target.instance_paths
                            }
                        )
                    ),
                )
        plan = plan_legacy_migration(
            dbfile,
            parts,
            lambda key: links[key],
            imported_assignments=getattr(self, "_legacy_imported_assignments", {}),
        )
        native_links = tuple(
            (part.component_id, part.schematic_path) for part in snapshot.parts
        )
        # Recheck actual members, their provenance, discovery state and PCB links
        # when entering the native action, not just the displayed references.
        linked_targets = tuple(sorted(links.items()))
        return (
            plan,
            (
                parts,
                native_links,
                linked_targets,
                discovery.source_state,
                tuple(sorted(index.texts.items())),
            ),
            footprints,
        )

    def _migrate_legacy_assignments(self) -> None:
        """Recover absent Default fields once, before preferences or initial display."""
        if getattr(self, "_legacy_migration_completed", False):
            if getattr(self, "_legacy_audit_pending_plan", None) is not None:
                self._persist_legacy_migration_audit(
                    self._legacy_audit_pending_plan, provenance_only=True
                )
            return
        self._legacy_audit_provenance_order = time.time_ns()
        self._legacy_migration_failed = False
        self._legacy_migration_block_preferences = False
        try:
            plan, state, _footprints = self._legacy_migration_state()
            self._legacy_migration_blocked_ids = set(plan.blocked_component_ids)
            for row in plan.unresolved:
                self.logger.warning(
                    "Legacy assignment retained for %s [%s]: %s",
                    row.reference,
                    ", ".join(row.component_ids),
                    row.reason,
                )
            if plan.assignments:

                def apply() -> None:
                    current_plan, current_state, current_footprints = (
                        self._legacy_migration_state()
                    )
                    if current_plan != plan or current_state != state:
                        raise RuntimeError(
                            "Legacy recovery sources changed; retry initialization."
                        )
                    apply_board_part_edits(
                        [
                            (current_footprints[key], {"lcsc": code})
                            for key, code in plan.assignments
                        ]
                    )

                if not self._apply_board_change(
                    apply,
                    "recover legacy assignments",
                    needs_change=lambda: board_part_edits_needed(
                        [
                            (_footprints[key], {"lcsc": code})
                            for key, code in plan.assignments
                        ]
                    ),
                ):
                    self._legacy_migration_failed = True
                    self._legacy_migration_blocked_ids.update(
                        key for key, _code in plan.assignments
                    )
                    return
                imported = dict(getattr(self, "_legacy_imported_assignments", {}))
                imported.update(plan.assignments)
                self._legacy_imported_assignments = imported
                self.logger.info(
                    "Recovered %d legacy assignment(s) into the native board. Save the PCB in KiCad to retain them.",
                    len(plan.assignments),
                )
            self._legacy_migration_completed = True
            self._persist_legacy_migration_audit(plan, provenance_only=True)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
            self._legacy_migration_failed = True
            self._legacy_migration_block_preferences = True
            self.logger.warning(
                "Unable to recover legacy assignments; recovery data retained: %s",
                error,
            )

    def _persist_legacy_migration_audit(
        self,
        plan: LegacyMigrationPlan,
        *,
        provenance_only: bool = False,
        retention_messages: Optional[Sequence[str]] = None,
    ) -> bool:
        """Retain startup decisions before archival without replaying a native import."""
        if not plan.active_table:
            return True
        if provenance_only:
            self._legacy_audit_pending_plan = plan
        try:
            record_legacy_migration_report(
                self.project_path,
                self.store.dbfile,
                plan,
                board_name=os.path.basename(getattr(self, "board_name", "")),
                imported_assignments=getattr(self, "_legacy_imported_assignments", {}),
                provenance_only=provenance_only,
                provenance_order=(
                    getattr(self, "_legacy_audit_provenance_order", None)
                    if provenance_only
                    else None
                ),
                retention_messages=retention_messages,
            )
        except (OSError, ValueError) as error:
            self._legacy_audit_error = str(error)
            self.logger.warning(
                "Unable to preserve the legacy migration audit: %s", error
            )
            return False
        if provenance_only:
            self._legacy_audit_pending_plan = None
        self._legacy_audit_error = None
        return True

    def _show_pending_legacy_migration_audit(self, *, interactive: bool) -> None:
        """Acknowledge old values only after a completed interactive notification."""
        if not interactive or getattr(self, "_forced_close_pending", False):
            return
        try:
            # Another window can archive after this window's finalization,
            # including before it has refreshed the shared migration notices.
            self._mark_legacy_migration_retired()
            pending = load_pending_legacy_migration_reports(self.project_path)
        except (OSError, ValueError) as error:
            self.logger.warning("Unable to read the legacy migration audit: %s", error)
            return
        for report in pending:
            messages = report.messages
            if not messages:
                continue
            explanations = []
            if report.override_messages:
                explanations.append(
                    "These legacy assignments were superseded by native PCB values "
                    "or explicit clears. The original values remain in the migration "
                    "audit and legacy archive."
                )
            if report.retention_messages:
                explanations.append(
                    "The saved PCB files below still need legacy assignment recovery. "
                    "Open and save the affected boards, or remove unwanted PCB copies. "
                    "Recovery data remains active until saved assignments are safe; "
                    "acknowledgment does not allow archival."
                )
            dialog = wx.GenericMessageDialog(
                self,
                "\n\n".join(explanations)
                + "\n\n"
                + "\n".join(messages)
                + f"\n\nComplete migration audit:\n{report.path}",
                "Legacy assignment migration",
                wx.OK | wx.ICON_INFORMATION | wx.CENTER,
            )
            try:
                result = dialog.ShowModal()
            finally:
                dialog.Destroy()
            if result != wx.ID_OK or getattr(self, "_forced_close_pending", False):
                return
            try:
                acknowledge_legacy_migration_report(
                    self.project_path,
                    report.generation_id,
                    messages=messages,
                )
            except (OSError, ValueError) as error:
                self.logger.warning(
                    "Unable to record migration audit acknowledgment: %s", error
                )
                return

    def _maybe_show_schematic_storage_notice(self, project_db_preexisted: bool) -> None:
        """Explain once that closing writes fabrication attributes into schematics."""
        store = getattr(self, "store", None)
        if store is None:
            return
        if not project_db_preexisted:
            # Greenfield projects never migrate old attributes; ack immediately so
            # the second open (after project.db exists) does not show this notice.
            try:
                store.set_schematic_storage_notice_acked()
            except (sqlite3.Error, OSError) as error:
                self.logger.warning(
                    "Unable to record schematic storage notice acknowledgment: %s",
                    error,
                )
            return
        try:
            if store.is_schematic_storage_notice_acked():
                return
        except (sqlite3.Error, OSError) as error:
            self.logger.warning(
                "Unable to read schematic storage notice state: %s", error
            )
            return
        dialog = wx.MessageDialog(
            self,
            "Closing JLCPCB Tools saves LCSC assignments and BOM exclusions to "
            "this project's schematics. On KiCad 10 sheets it also saves "
            "Exclude from position files (POS). This may overwrite "
            "fabrication attributes that were never written to the schematic, or "
            "that have not been saved there for a long time.\n\n"
            "The schematic is where these settings live from now on.\n\n"
            "Before the first automatic write, a one-time zip backup is kept at "
            f"jlcpcb/{SCHEMATIC_PRE_WRITE_BACKUP_ZIP}. An already-open Schematic "
            "Editor does not reload exported files and can overwrite them if you "
            "choose Save Anyway.",
            "Schematic storage",
            wx.OK | wx.ICON_INFORMATION | wx.CENTER,
        )
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()
        try:
            store.set_schematic_storage_notice_acked()
        except (sqlite3.Error, OSError) as error:
            self.logger.warning(
                "Unable to record schematic storage notice acknowledgment: %s",
                error,
            )

    def _backup_schematics_before_first_write(
        self,
        *,
        interactive: bool,
        approved_locks: Collection[str] = (),
    ) -> Optional[bool]:
        """Create a one-time zip escape hatch before the first force-write.

        Returns True to proceed with the schematic write, False to keep the
        window open, or None to close without saving.
        """
        try:
            backup_schematics(
                self.project_path,
                self.board_name,
                SCHEMATIC_PRE_WRITE_BACKUP_ZIP,
                project_name=authenticated_project_name(
                    getattr(self, "pcbnew", None), self.project_path
                ),
                approved_locks=approved_locks,
            )
        except FileExistsError:
            return True
        except SchematicLockedError as error:
            # Lock approval belongs to the schematic write path. Prompting here as
            # well would double the "Schematic Locked" dialog before export runs.
            self.logger.warning(
                "Schematic pre-write backup skipped while locked: %s", error
            )
            return True
        except (OSError, ValueError) as error:
            self.logger.warning("Schematic pre-write backup failed: %s", error)
            if not interactive:
                return False
            dialog = wx.GenericMessageDialog(
                self,
                f"Could not create the one-time schematic backup:\n\n{error}\n\n"
                "Save without a backup to continue writing fabrication attributes "
                "into the schematic, keep this window open, or close without saving.",
                "Schematic backup failed",
                wx.YES_NO | wx.CANCEL | wx.CANCEL_DEFAULT | wx.ICON_WARNING | wx.CENTER,
            )
            try:
                dialog.SetYesNoCancelLabels(
                    "Save without backup", "Close without saving", "Keep open"
                )
                result = dialog.ShowModal()
            finally:
                dialog.Destroy()
            return (
                True if result == wx.ID_YES else None if result == wx.ID_NO else False
            )
        return True

    def _initialize_catalog_parts(self) -> None:
        """Apply opening preferences once whenever project and catalog first meet."""
        if getattr(self, "_variant_controller", None) or self.store is None:
            return
        if (
            self.library.state != LibraryState.INITIALIZED
            or not self.is_catalog_available()
        ):
            # The board's parts do not depend on the catalog. List them with blank
            # catalog columns, so a number can be entered while the first download
            # runs; preferences and enrichment wait for the catalog.
            self.populate_footprint_list()
            return
        if not getattr(self, "_part_preferences_applied_on_open", False):
            self._part_preferences_applied_on_open = True
            if self.settings.get("part_preferences", {}).get(
                "fill_empty_lcsc_assignments_on_open", True
            ):
                self._fill_empty_lcsc_assignments_from_part_preferences()
        self.populate_footprint_list()
        if self.store is not None:
            self.start_assembly_enrichment()
            self.recompute_bom_estimate()

    def _set_project_storage_error(self, error: Optional[BaseException]) -> None:
        """Keep Settings usable while unavailable project data disables assignments."""
        unavailable = error is not None
        self._project_storage_unavailable = unavailable
        if unavailable:
            self.logger.warning("Part assignments are unavailable: %s", error)
            self.store = None
            tooltip = getattr(self, "_type_cell_tooltip", None)
            if tooltip is not None:
                tooltip.dismiss()
            self.partlist_data_model.RemoveAll()
            self.update_selection_count()
            self.assembly_lookup.invalidate()
            impedance = getattr(self, "_impedance", None)
            if impedance is not None:
                impedance.checkbox.Enable(False)
                impedance.configure_button.Enable(False)
        self.project_storage_status.SetLabel(
            "Part assignments are unavailable; assignment actions and generation are disabled.\n"
            "Check the log, close other windows using this project, then reopen. Settings remains available."
            if unavailable
            else ""
        )
        self.project_storage_status.SetToolTip(str(error) if unavailable else "")
        self.project_storage_status.Show(unavailable)
        self.footprint_list.Enable(not unavailable)
        self.right_toolbar.Enable(not unavailable)
        self.upper_toolbar.EnableTool(ID_GENERATE, not unavailable)
        for tool in (ID_DOWNLOAD, ID_CORRECTIONS, ID_PART_PREFERENCES):
            self.upper_toolbar.EnableTool(tool, self.library is not None)
        self.Layout()

    def init_fabrication(self) -> None:
        """Initialize the fabrication."""
        self.fabrication = Fabrication(self, self._legacy_board())

    def reset_gauge(self, *_):
        """Initialize the gauge."""
        self.gauge.SetRange(100)
        self.gauge.SetValue(0)

    def report_generation_step(self, text: str):
        """Report fabrication generation progress to the log and gauge."""
        self.logger.info("[Generate] %s", text)
        self.gauge.Pulse()
        self.flush_generation_ui()

    def flush_generation_ui(self):
        """Force pending log/gauge UI updates to be painted."""
        for handler in logging.getLogger().handlers:
            if hasattr(handler, "flush"):
                with suppress(Exception):
                    handler.flush()

        if hasattr(self, "logbox") and self.logbox is not None:
            with suppress(Exception):
                self.logbox.SetInsertionPointEnd()
                self.logbox.ShowPosition(self.logbox.GetLastPosition())
                self.logbox.Refresh()
                self.logbox.Update()

        if hasattr(self, "gauge") and self.gauge is not None:
            with suppress(Exception):
                self.gauge.Refresh()
                self.gauge.Update()

        with suppress(Exception):
            self.Refresh()
            self.Update()

    @contextmanager
    def generation_step(self, description: str):
        """Wrap a fabrication generation step with start/end feedback."""
        self._current_generation_step = description
        self.report_generation_step(f"{description}...")
        start = time.perf_counter()
        completed = False
        try:
            yield
            completed = True
        finally:
            if completed:
                elapsed = time.perf_counter() - start
                self.report_generation_step(f"{description} done ({elapsed:.1f}s)")

    def run_generation_step(
        self,
        description: str,
        func,
        *args,
    ):
        """Run a callable inside a timed generation step wrapper."""
        with self.generation_step(description):
            return func(*args)

    def download_started(self, *_):
        """Initialize the gauge."""
        self.reset_gauge()

    def download_progress(self, e):
        """Update the gauge."""
        self.gauge.SetValue(int(e.value))

    def _is_current_catalog_event(self, event: Any) -> bool:
        """Reject queued completions from an earlier library or source."""
        if self.library is None:
            return False
        source = (self.library.selected_library, self.library.partsdb_file)
        return (
            getattr(event, "library", self.library) is self.library
            and getattr(event, "source", source) == source
            and getattr(event, "attempt", self.library.download_attempt)
            == self.library.download_attempt
        )

    def download_completed(self, event: Any = None) -> None:
        """Publish a successful replacement only if its source is still selected."""
        if (
            not self._is_current_catalog_event(event)
            or self.library.is_download_running()
            or getattr(self, "_catalog_switch_pending", False)
        ):
            return
        self._publish_catalog()

    def download_finished(self, event: Any) -> None:
        """Apply deferred catalog settings after either download success or failure."""
        if not self._is_current_catalog_event(event):
            return
        if getattr(self, "_catalog_switch_pending", False):
            self._apply_library_settings()
        elif not event.succeeded:
            if self.library.state == LibraryState.INITIALIZED:
                self._publish_catalog()
            else:
                self._clear_catalog_views()

    def unzip_combining_started(self, *_):
        """Initialize the gauge."""
        self.reset_gauge()

    def unzip_combining_progress(self, e):
        """Update the gauge."""
        self.gauge.SetValue(int(e.value))

    def unzip_extracting_started(self, *_):
        """Initialize the gauge."""
        self.reset_gauge()

    def unzip_extracting_progress(self, e):
        """Update the gauge."""
        self.gauge.SetValue(int(e.value))

    def unzip_extracting_completed(self, *_: object) -> None:
        """Update progress; source-tagged completion publishes the extracted catalog."""
        self.reset_gauge()

    def _can_apply_user_assignments(self, *, require_catalog: bool = True) -> bool:
        """Explain unavailable assignment dependencies for a user-initiated action.

        Only a typed LCSC number may be assigned without a catalog: it names its
        part itself, while every other assignment path reads the catalog.
        """
        if self.store is None:
            self.logger.warning(
                "Cannot apply LCSC assignments while project storage is unavailable. "
                "Check the storage error, then retry after recovery or reopen the dialog."
            )
            return False
        if require_catalog and not self.is_catalog_available():
            self.logger.warning(
                "Cannot apply LCSC assignments: the selected parts catalog is unavailable. "
                "Download it or select an available catalog in Settings."
            )
            return False
        return True

    def assign_parts(self, e: Any) -> None:
        """Assign the selected catalog part and remember its preferences."""
        if not self._can_apply_user_assignments():
            return
        if controller := getattr(self, "_variant_controller", None):
            return controller.assign_parts(e)
        try:
            details = self._catalog_get_part_details(e.lcsc, strict=True)
            # An unlisted number must stay a cached miss, or it reads as listed.
            listed = bool(details)
            details.update(type=e.type, stock=e.stock)
            assigned = self._apply_lcsc_assignments(
                dict.fromkeys(e.references, e.lcsc),
                details={e.lcsc: details},
                remember_part_preferences=True,
            )
            if assigned and listed and (part := Lcsc.parse(e.lcsc)) is not None:
                self._catalog_details[part] = deepcopy(details)
                self.partlist_data_model.set_catalog_details(
                    str(part),
                    details.get("type", ""),
                    details.get("stock", ""),
                    params_for_part(details),
                )
        except (sqlite3.Error, OSError) as error:
            self.logger.warning("Unable to read the selected part: %s", error)

    def _apply_lcsc_assignments(
        self,
        assignments: dict[str, str],
        *,
        details: Optional[dict[str, dict[str, Any]]] = None,
        remember_part_preferences: bool = False,
        notify: bool = True,
        require_catalog: bool = True,
    ) -> list[str]:
        """Apply a verified native batch before publishing assignments or preferences.

        Assignments arrive as strings from the part selector, the clipboard,
        the Enter LCSC prompt and saved preferences, so they are parsed once
        here, at the boundary. What the board field, the model and the saved
        preferences see below is the canonical number of a part that is known
        to be one.
        """
        if self.store is None or (require_catalog and not self.is_catalog_available()):
            return []
        try:
            board = self._read_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return []
        parts = {}
        for reference, number in assignments.items():
            # Skipped like a reference the board no longer has: one bad entry
            # is not a reason to abandon the rest of the action.
            if (part := Lcsc.parse(number)) is None:
                self.logger.warning(
                    "Skipped %s: %r does not name an LCSC part.", reference, number
                )
            else:
                parts[reference] = part
        footprints = find_components(board, parts)
        if not footprints:
            return []
        # The caller's details are keyed by whatever string it holds, so they
        # are parsed too rather than compared against a canonical key.
        supplied = {
            part: row
            for number, row in (details or {}).items()
            if (part := Lcsc.parse(number)) is not None
        }
        catalog = {}
        try:
            for part in dict.fromkeys(parts[ref] for ref in footprints):
                row = supplied.get(part)
                if row is None:
                    row = self._catalog_get_part_details(part, strict=True)
                catalog[part] = (row, params_for_part(row))
        except (sqlite3.Error, OSError) as error:
            self.logger.warning("Unable to apply LCSC assignments: %s", error)
            return []

        live = self._legacy_footprints(fp.key for fp in footprints.values())
        edits = [
            (live[fp.key], {"lcsc": str(parts[ref])}) for ref, fp in footprints.items()
        ]
        if not self._apply_board_change(
            lambda: apply_board_part_edits(edits),
            "apply LCSC assignments",
            needs_change=lambda: board_part_edits_needed(edits),
        ):
            return []

        preferences = []
        for reference, footprint in footprints.items():
            try:
                current_part = self.store.get_part(reference)
            except BoardChanged as error:
                self._set_project_storage_error(error)
                return []
            part = parts[reference]
            lcsc = str(part)
            row, params = catalog[part]
            stock = row.get("stock")
            self.partlist_data_model.set_lcsc(
                reference,
                lcsc,
                row.get("type", ""),
                stock if stock is not None else "",
                params,
            )
            # Assigning clears the row's old facts. A cached code needs no
            # supplier callback, so publish its current facts immediately.
            if current_part is not None:
                self.partlist_data_model.set_assembly_metadata(
                    reference,
                    current_part,
                    pending=current_part["lcsc"] in self.assembly_lookup.pending,
                )
            preferences.append(
                (
                    library_item_name(footprint.footprint_lib_id),
                    value_text(footprint),
                    lcsc,
                )
            )
        if remember_part_preferences and self.settings.get("part_preferences", {}).get(
            "remember_lcsc_assignments", True
        ):
            self._save_part_preferences(preferences, automatic=True)
        assigned = list(footprints)
        if notify:
            self.start_assembly_enrichment(assigned)
            self.refresh_corrections(assigned)
            wx.PostEvent(self, BomDataChangedEvent(source="assign_parts"))
        return assigned

    def _save_part_preferences(
        self, preferences: Iterable[tuple[str, str, str]], *, automatic: bool = False
    ) -> int:
        """Remember one action's complete preferences without losing its assignments."""
        complete = [
            preference
            for preference in preferences
            if all(isinstance(text, str) and text.strip() for text in preference[:2])
        ]
        if not complete:
            return 0
        try:
            saved = self.library.save_part_preferences(complete)
        except sqlite3.Error as error:
            self.logger.warning("Unable to save part preferences: %s", error)
            return 0
        if saved:
            message = "Saved %d part preference(s)."
            if automatic:
                message += (
                    " To disable automatic remembering, clear 'Remember my part preferences'"
                    " in Settings > Part preferences."
                )
            self.logger.info(message, saved)
        return saved

    def _fill_empty_lcsc_assignments_from_part_preferences(self) -> None:
        """Fill truly empty eligible native fields once per plugin opening."""
        if getattr(self, "_variant_controller", None) or getattr(
            self, "_legacy_migration_block_preferences", False
        ):
            return
        board = self._read_board()
        part_preferences = {}
        assignments = {}
        try:
            for part in self.store.rows(board):
                if part["lcsc"] or not part["footprint"] or not part["value"]:
                    continue
                footprint = find_component(board, part["reference"])
                if (
                    footprint is None
                    or (
                        getattr(self, "_legacy_migration_blocked_ids", ())
                        and footprint.uuid in self._legacy_migration_blocked_ids
                    )
                    or footprint.default.exclude_from_bom
                    or footprint.default.exclude_from_pos
                    or footprint.default.dnp
                ):
                    continue
                key = (part["footprint"], part["value"])
                if key not in part_preferences:
                    part_preferences[key] = self.library.get_part_preference(*key)
                if lcsc := part_preferences[key]:
                    occupied = occupied_assignment(footprint)
                    if occupied:
                        self.logger.info(
                            "Skipped part preference for %s: field %r already contains %r.",
                            part["reference"],
                            *occupied,
                        )
                    else:
                        assignments[part["reference"]] = lcsc
            assigned = self._apply_lcsc_assignments(assignments, notify=False)
        except sqlite3.Error as error:
            self.logger.warning(
                "Unable to fill assignments from part preferences: %s", error
            )
            return
        if assigned:
            self.logger.info(
                "Filled %d empty LCSC assignment(s) from part preferences. "
                "To disable, clear 'Parts preferences fill in empty LCSC assignments' "
                "in Settings > Part preferences.",
                len(assigned),
            )

    def _set_bom_estimator_board_count(self, value: int) -> None:
        """Persist board count and update estimate when value changed."""
        if value == self.bom_estimator_board_count:
            return
        self.bom_estimator_board_count = value
        self.settings.setdefault("general", {})["bom_estimator_boards"] = value
        self.save_settings()
        self.recompute_stock_concerns()
        self.recompute_bom_estimate()

    def on_bom_estimator_board_count_spinctrl(self, e: Any) -> None:
        """Handle SpinCtrl arrows immediately, using step=5 increments."""
        value = self._normalize_board_count(e.GetEventObject().GetValue())
        if e.GetEventObject().GetValue() != value:
            e.GetEventObject().SetValue(value)
        self._set_bom_estimator_board_count(value)

    def on_bom_estimator_board_count_text(self, *_: object) -> None:
        """Debounce manual text entry to avoid recompute flicker while typing."""
        if hasattr(self.bom_estimator_text_timer, "StartOnce"):
            self.bom_estimator_text_timer.StartOnce(300)
        else:
            self.bom_estimator_text_timer.Start(300, oneShot=True)

    def on_bom_estimator_board_count_text_timer(self, *_: object) -> None:
        """Apply board count from text field after debounce delay."""
        value = self._normalize_board_count(self.bom_estimator_boards_input.GetValue())
        if self.bom_estimator_boards_input.GetValue() != value:
            self.bom_estimator_boards_input.SetValue(value)
        self._set_bom_estimator_board_count(value)

    def _normalize_board_count(self, value: Any) -> int:
        """Normalize board count to a minimum of 5 boards."""
        return max(5, int(value))

    def on_bom_estimator_force_standard_changed(self, e):
        """Persist standard override preference and update BOM estimate."""
        value = bool(e.GetEventObject().GetValue())
        if value == self.bom_estimator_force_standard:
            return
        self.bom_estimator_force_standard = value
        self.settings.setdefault("general", {})["bom_estimator_force_standard"] = value
        self.save_settings()
        self.recompute_bom_estimate()

    def show_bom_estimator_help(self, *_):
        """Show shared BOM estimator help text via the help_text helper."""
        show_bom_estimator_help(self)

    def read_assembly_parts(self) -> list[dict[str, Any]]:
        """Read native output rows or ordinary assignments for assembly consumers."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.output_rows()
        return self.store.read_all() if getattr(self, "store", None) else []

    def show_assembly_mode_details(self, *_: Any) -> None:
        """Open or raise the modeless assembly-mode details dialog."""
        if getattr(self, "_closing", False):
            return
        controller = getattr(self, "_variant_controller", None)
        parts = None
        if controller is not None:
            # Validate an existing details window too, before raising stale content.
            try:
                parts = self.read_assembly_parts()
            except Exception as error:
                if self._why_standard_dialog is not None:
                    self._why_standard_dialog.Close()
                controller._error(error)
                return
        else:
            try:
                parts = self.read_assembly_parts()
            except (BoardChanged, sqlite3.Error, OSError) as error:
                if self._why_standard_dialog is not None:
                    self._why_standard_dialog.Close()
                self._set_project_storage_error(error)
                return
        if self.bom_estimator_decision is None:
            self.recompute_bom_estimate()
        if self._why_standard_dialog is None:
            self._why_standard_dialog = WhyStandardDialog(
                self,
                self.bom_estimator_decision,
                parts if parts is not None else self.read_assembly_parts(),
            )
            self._why_standard_dialog.Show()
        self._why_standard_dialog.Raise()

    def recompute_bom_estimate(self) -> None:
        """Recompute and display estimated BOM+assembly cost."""
        if getattr(self, "_closing", False):
            return
        if controller := getattr(self, "_variant_controller", None):
            if not controller.session.generating:
                controller.recompute()
            return
        try:
            board_count = self._normalize_board_count(self.bom_estimator_board_count)
            self.bom_estimator_decision = self.bom_estimator_controller.recompute(
                board_count
            )
            if self._why_standard_dialog is not None:
                parts = self.read_assembly_parts()
                self._why_standard_dialog.update_content(
                    self.bom_estimator_decision,
                    parts,
                )
        except BoardChanged as error:
            self._set_project_storage_error(error)

    def on_bom_data_changed(self, _e):
        """Coalesce a burst of BomDataChangedEvent posts into one recompute.

        Mutation handlers signal "BOM data changed" by posting an event rather
        than calling recompute directly. Many UI actions (e.g. multi-select
        toggle, populate_footprint_list) emit several posts in one event tick;
        the latch + CallAfter pattern collapses them so we recompute once per
        idle drain instead of once per mutation.
        """
        if self._bom_recompute_scheduled:
            return
        self._bom_recompute_scheduled = True
        wx.CallAfter(self._run_coalesced_bom_recompute)

    def _run_coalesced_bom_recompute(self) -> None:
        """Drain the coalesced recompute latch and run a single estimate."""
        self._bom_recompute_scheduled = False
        if getattr(self, "_closing", False):
            return
        # Right after an activation, with no read since, the refresh's read
        # still stands; otherwise stock concerns and the estimate share one.
        snapshot = getattr(self, "_activation_read", None)
        self._activation_read = None
        if snapshot is not getattr(self, "_board_snapshot", None):
            snapshot = None
        with self._reading_once(snapshot):
            self.recompute_stock_concerns()
            self.recompute_bom_estimate()

    def recompute_stock_concerns(self) -> None:
        """Refresh Stock attributes from all live BOM parts, before view filtering."""
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_variant_controller", None):
            # The matrix computes availability from each variant's own population.
            return
        model = self.partlist_data_model
        if (
            not self.settings.get("highlighting", {}).get("stock_concern", True)
            or self.store is None
            or not self.is_catalog_available()
        ):
            model.set_stock_concern_refs(set())
            return
        try:
            board = self._read_board()
            parts = with_current_flags(self.store.rows(board), board)
            refs = stock_concern_references(
                parts,
                lambda lcsc: self._catalog_get_part_details(lcsc).get("stock"),
                board_count=self._normalize_board_count(
                    getattr(self, "bom_estimator_board_count", 5)
                ),
            )
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        except (sqlite3.Error, OSError) as error:
            self.logger.warning("Unable to update stock concerns: %s", error)
            refs = set()
        model.set_stock_concern_refs(refs)

    def _get_enrichment_status_label(self, part: dict[str, Any]) -> str:
        """Build UI status text for per-part assembly enrichment state."""
        lcsc = str(part.get("lcsc") or "")
        if not lcsc:
            return ""
        if lcsc in self.assembly_lookup.pending:
            return "Pending"
        if (
            classify_component_product_type(part.get("component_product_type"))
            is not None
        ):
            return "Done"
        return "Class missing"

    def start_assembly_enrichment(
        self, references: Optional[Iterable[str]] = None
    ) -> None:
        """Start background enrichment for missing assembly process metadata."""
        if getattr(self, "_closing", False):
            return
        if controller := getattr(self, "_variant_controller", None):
            return controller.start_enrichment()
        if self.store is None:
            return
        try:
            targets = self.store.get_assembly_enrichment_targets(references)
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        except sqlite3.Error as error:
            self.logger.warning("Unable to start assembly enrichment: %s", error)
            return
        # Lookups are made once per LCSC; the store saves their facts in global.db.
        self.assembly_lookup.request(targets, retry=True)
        for lcsc, refs in targets.items():
            if lcsc in self.assembly_lookup.pending:
                for reference in refs:
                    self.partlist_data_model.set_enrichment_status(reference, "Pending")
        self._refresh_assembly_tooltip()

    def _apply_assembly_metadata(self, lcsc: str, metadata: dict[str, Any]) -> None:
        """Apply results to current recipients, including assignments made in flight."""
        if getattr(self, "_closing", False) or self.store is None:
            return
        try:
            self._legacy_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        assembly_process = metadata.get("assembly_process", "")
        component_product_type = metadata.get("component_product_type")
        self.store.cache_lcsc_metadata(lcsc, assembly_process, component_product_type)
        for part in self.store.read_all():
            if part["lcsc"] == lcsc:
                self.partlist_data_model.set_assembly_metadata(part["reference"], part)
        self._refresh_assembly_tooltip()
        # Lookups arrive about a second apart, so the estimate follows each one
        # instead of waiting for the whole batch; on_bom_data_changed coalesces.
        wx.PostEvent(self, BomDataChangedEvent(source="enrichment_result"))

    def _refresh_bom_after_enrichment_update(self) -> None:
        """Clear finished status even after failures, then refresh the BOM once."""
        if getattr(self, "_closing", False) or self.store is None:
            return
        try:
            for part in self.store.read_all():
                self.partlist_data_model.set_assembly_metadata(
                    part["reference"],
                    part,
                    pending=self._get_enrichment_status_label(part) == "Pending",
                )
        except (sqlite3.Error, OSError, BoardChanged) as error:
            self._set_project_storage_error(error)
        finally:
            self._refresh_assembly_tooltip()
            wx.PostEvent(self, BomDataChangedEvent(source="enrichment_update"))

    def display_message(self, e):
        """Display a message with the data from the event."""
        styles = {
            "info": wx.ICON_INFORMATION,
            "warning": wx.ICON_WARNING,
            "error": wx.ICON_ERROR,
        }
        wx.MessageBox(e.text, e.title, style=styles.get(e.style, wx.ICON_INFORMATION))

    def get_correction(
        self, part: dict[str, Any], corrections: Sequence[Correction]
    ) -> str:
        """Display the same complete correction rule used for fabrication."""
        match = match_correction(
            corrections,
            str(part["reference"]),
            str(part["value"]),
            str(part["footprint"]),
            part["lcsc"],
        )
        if match is None:
            return "0°, 0.0/0.0"
        return f"{match.correction} ({match.source})"

    def refresh_corrections(self, references: Iterable[str]) -> None:
        """Recompute the Correction cells of parts whose LCSC number changed.

        The rule selected for a part depends on its part number as well as
        its reference, value and footprint, so the cell has to follow the
        store whenever the number is assigned, pasted, applied from a part
        preference or removed. Only the affected rows change; the list is
        not repopulated.
        """
        if self.store is None:
            return
        references = list(references)
        if not references:
            return
        snapshot = self.library.read_correction_data()
        self.update_correction_status(snapshot)
        for reference in references:
            part = self.store.get_part(reference)
            if not part:
                continue
            self.partlist_data_model.set_correction(
                reference,
                str(self.get_correction(part, snapshot.corrections))
                if snapshot.corrections is not None
                else "Unresolved",
            )

    def update_correction_status(self, snapshot: CorrectionSnapshot) -> None:
        """Show aggregate readiness; detailed repair diagnostics stay in the manager."""
        unresolved = snapshot.corrections is None
        if unresolved:
            reason = (
                "unavailable"
                if snapshot.state == CorrectionState.UNAVAILABLE
                else "unresolved"
            )
            problem = (
                "Could not determine whether this project uses global or local corrections."
                if snapshot.scope == "unknown"
                else f"Corrections {reason} in the active {snapshot.scope} database."
            )
            label = f"{problem}\nOpen Corrections Manager to repair or retry loading before generating fabrication files."
            details = str(snapshot.db_path)
        else:
            label = ""
            details = ""
        self.correction_status.SetLabel(label)
        self.correction_status.SetToolTip(details)
        self.correction_status.Show(unresolved)
        self.Layout()

    def read_valid_corrections_for_generation(self) -> tuple[Correction, ...]:
        """Read a fresh complete snapshot before any generation side effects."""
        snapshot = self.library.read_correction_data()
        self.update_correction_status(snapshot)
        if snapshot.corrections is None:
            problem = (
                "The correction scope could not be determined"
                if snapshot.scope == "unknown"
                else f"Corrections are unresolved in the active {snapshot.scope} database"
            )
            raise ValueError(
                f"{problem} ({snapshot.db_path}). Open Corrections Manager "
                "to repair or retry loading before generating fabrication files."
            )
        return snapshot.corrections

    def populate_footprint_list(self, *_: object) -> None:
        """Populate list of footprints."""
        tooltip = getattr(self, "_type_cell_tooltip", None)
        if tooltip is not None:
            tooltip.dismiss()
        if controller := getattr(self, "_variant_controller", None):
            return controller.refresh()
        # A reset drops the selection without an event on every port, so the
        # count is shown again after each rebuild.
        if not self.store:
            if not self._project_storage_unavailable and self.is_catalog_available():
                self.init_store()
            else:
                self.partlist_data_model.RemoveAll()
            self.update_selection_count()
            return
        try:
            self._populate_footprint_rows()
        except (sqlite3.Error, OSError, BoardChanged) as error:
            self._set_project_storage_error(error)
        self.update_selection_count()

    def _populate_footprint_rows(self) -> None:
        """Read a complete project view, allowing the caller to recover storage errors."""
        board = self._read_board()
        parts = self.store.rows(board)
        snapshot = self.library.read_correction_data()
        self.update_correction_status(snapshot)
        corrections = snapshot.corrections
        entries = []
        for part in parts:
            # Each row comes from this read, so its reference finds a footprint:
            # the first with that reference, whose DNP and side the row shows.
            fp = find_component(board, part["reference"])
            is_dnp = fp.default.dnp
            # Warm all live assignments before view filters, for every stock consumer.
            details = self._catalog_get_part_details(part["lcsc"], refresh_rows=False)
            # don't show the part if hide BOM is set
            if self.hide_bom_parts and part["exclude_from_bom"]:
                continue
            # don't show the part if hide POS is set
            if self.hide_pos_parts and part["exclude_from_pos"]:
                continue
            enrichment_status = self._get_enrichment_status_label(part)
            row = [
                part["reference"],
                part["value"],
                part["footprint"],
                part["lcsc"],
                details.get("type", ""),  # type
                details.get("stock", ""),  # stock
                part["exclude_from_bom"],
                part["exclude_from_pos"],
                int(is_dnp),
                (
                    str(self.get_correction(part, corrections))
                    if corrections is not None
                    else "Unresolved"
                ),
                # The model shows layer "0" as TOP and any other as BOT. B.Cu
                # is 2 from KiCad 9 on (31 before), but only the zero matters.
                "0" if fp.side == "top" else "2",
                params_for_part(details),
                enrichment_status,
                "",  # bom price label
            ]
            entries.append((row, part, enrichment_status == "Pending"))
        self.partlist_data_model.ReplaceAll(entries)
        wx.PostEvent(self, BomDataChangedEvent(source="populate_footprint_list"))
        self._note_repeated_field_names()

    def _note_repeated_field_names(self) -> None:
        """Log, once per activation, each footprint holding two fields of one name.

        KiCad's footprint dialog accepts a second field with a name the
        footprint already has. The list and every action keep working, so
        this is a note in the log rather than a stop; the first list rebuild
        after the window is activated gives it, and later rebuilds and
        actions do not repeat it.
        """
        snapshot = getattr(self, "_board_snapshot", None)
        if snapshot is None or getattr(self, "_repeated_fields_noted", False):
            return
        self._repeated_fields_noted = True
        for reference, name in repeated_field_names(snapshot):
            self.logger.warning(
                'Footprint %s has more than one field named "%s". KiCad keeps '
                "only the last one when the board is reopened. Remove the extra "
                "field from the footprint.",
                reference,
                name,
            )

    def OnBomHide(self, *_):
        """Hide all parts from the list that have 'in BOM' set to No."""
        self.hide_bom_parts = not self.hide_bom_parts
        if self.hide_bom_parts:
            self.hide_bom_button.SetNormalBitmap(
                loadBitmapScaled(
                    "",
                    self.scale_factor,
                )
            )
            self.hide_bom_button.SetNormalBitmap(
                loadBitmapScaled(
                    "mdi-eye-outline.png",
                    self.scale_factor,
                )
            )
            self.hide_bom_button.SetLabel("Show excluded BOM")
        else:
            self.hide_bom_button.SetNormalBitmap(
                loadBitmapScaled(
                    "",
                    self.scale_factor,
                )
            )
            self.hide_bom_button.SetNormalBitmap(
                loadBitmapScaled(
                    "mdi-eye-off-outline.png",
                    self.scale_factor,
                )
            )
            self.hide_bom_button.SetLabel("Hide excluded BOM")
        self.populate_footprint_list()

    def OnPosHide(self, *_):
        """Hide all parts from the list that have 'in pos' set to No."""
        self.hide_pos_parts = not self.hide_pos_parts
        if self.hide_pos_parts:
            self.hide_pos_button.SetNormalBitmap(
                loadBitmapScaled(
                    "",
                    self.scale_factor,
                )
            )
            self.hide_pos_button.SetNormalBitmap(
                loadBitmapScaled(
                    "mdi-eye-outline.png",
                    self.scale_factor,
                )
            )
            self.hide_pos_button.SetLabel("Show excluded POS")
        else:
            self.hide_pos_button.SetNormalBitmap(
                loadBitmapScaled(
                    "",
                    self.scale_factor,
                )
            )
            self.hide_pos_button.SetNormalBitmap(
                loadBitmapScaled(
                    "mdi-eye-off-outline.png",
                    self.scale_factor,
                )
            )
            self.hide_pos_button.SetLabel("Hide excluded POS")
        self.populate_footprint_list()

    def OnFootprintSelected(self, *_: object) -> None:
        """Enable the toolbar buttons when a selection was made."""
        if self.select_alike_in_progress or getattr(self, "_closing", False):
            return
        self.update_selection_count()
        if getattr(self, "_project_storage_unavailable", False):
            return
        try:
            board = self._held_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return

        self.enable_part_specific_toolbar_buttons(
            self.footprint_list.GetSelectedItemsCount() > 0
        )

        if self.auto_select_alike and self.footprint_list.GetSelectedItemsCount() == 1:
            self.select_alike_parts()

        # clear the present selections
        selection = self.pcbnew.GetCurrentSelection()
        for selected in selection:
            selected.ClearSelected()

        # select all of the selected items in the footprint_list
        if self.footprint_list.GetSelectedItemsCount() > 0:
            references = [
                self.partlist_data_model.get_reference(item)
                for item in self.footprint_list.GetSelections()
            ]
            selected = find_components(board, references).values()
            for fp in self._legacy_footprints(fp.key for fp in selected).values():
                fp.SetSelected()
            # cause pcbnew to refresh the board with the changes to the selected footprint(s)
            self.pcbnew.Refresh()

    def enable_part_specific_toolbar_buttons(self, state: bool) -> None:
        """Enable toolbar actions that operate on selected footprints."""
        for button in (
            ID_SELECT_PART,
            ID_REMOVE_LCSC_NUMBER,
            ID_TOGGLE_BOM_POS,
            ID_TOGGLE_BOM,
            ID_TOGGLE_POS,
            ID_PART_DETAILS,
        ):
            self.right_toolbar.EnableTool(button, state)

    def update_selection_count(self, count: Optional[int] = None) -> None:
        """Show how many components are selected, by default in the footprint list."""
        # A window assembled without the full layout has no label to update.
        label = getattr(self, "selection_count_label", None)
        if label is None:
            return
        if count is None:
            if getattr(self, "_variant_controller", None):
                # The matrix replaces the list and reports its own count.
                return
            count = self.footprint_list.GetSelectedItemsCount()
        label.SetLabel(f"Selected components: {count}")

    def toggle_bom_pos(self, *_: object) -> None:
        """Toggle the exclude from BOM/POS attribute of a footprint."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.toggle(("bom", "pos"))
        self._toggle_exclusions(bom=True, pos=True)

    def toggle_bom(self, *_: object) -> None:
        """Toggle the exclude from BOM attribute of a footprint."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.toggle(("bom",))
        self._toggle_exclusions(bom=True, pos=False)

    def toggle_pos(self, *_: object) -> None:
        """Toggle the exclude from POS attribute of a footprint."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.toggle(("pos",))
        self._toggle_exclusions(bom=False, pos=True)

    def _toggle_exclusions(self, *, bom: bool, pos: bool) -> None:
        """Change each selected native footprint's flags as one reversible batch."""
        if self.store is None:
            return
        try:
            board = self._read_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        selected = []
        selections = self.footprint_list.GetSelections()
        for item in selections:
            reference = self.partlist_data_model.get_reference(item)
            footprint = find_component(board, reference)
            if footprint is not None:
                selected.append((item, footprint))
        live = self._legacy_footprints(footprint.key for _item, footprint in selected)
        edits = []
        for _item, footprint in selected:
            changes = {}
            if bom:
                changes["exclude_from_bom"] = not footprint.default.exclude_from_bom
            if pos:
                changes["exclude_from_pos"] = not footprint.default.exclude_from_pos
            edits.append((live[footprint.key], changes))
        if not edits or not self._apply_board_change(
            lambda: apply_board_part_edits(edits),
            "change assembly exclusions",
            needs_change=lambda: board_part_edits_needed(edits),
        ):
            return
        for item, _footprint in selected:
            if bom and pos:
                self.partlist_data_model.toggle_bom_pos(item)
            elif bom:
                self.partlist_data_model.toggle_bom(item)
            else:
                self.partlist_data_model.toggle_pos(item)
        wx.PostEvent(self, BomDataChangedEvent(source="toggle_exclusions"))

    def remove_lcsc_number(self, *_: object) -> None:
        """Clear native assignments before changing displayed rows."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.remove()
        if self.store is None:
            return
        try:
            board = self._read_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        selected = []
        # wx selection items borrow storage from this native array. Keep it
        # alive until the post-commit model updates have finished using them.
        selections = self.footprint_list.GetSelections()
        for item in selections:
            ref = self.partlist_data_model.get_reference(item)
            fp = find_component(board, ref)
            if fp is None:
                continue
            selected.append((item, ref, fp))
        if not selected:
            return
        live = self._legacy_footprints(fp.key for _, _, fp in selected)
        edits = [(live[fp.key], {"lcsc": ""}) for _, _, fp in selected]
        if not self._apply_board_change(
            lambda: apply_board_part_edits(edits),
            "clear LCSC assignments",
            needs_change=lambda: board_part_edits_needed(edits),
        ):
            return
        for item, _ref, _fp in selected:
            self.partlist_data_model.remove_lcsc_number(item)
        self.refresh_corrections([ref for _item, ref, _fp in selected])
        wx.PostEvent(self, BomDataChangedEvent(source="remove_lcsc_number"))

    def select_alike_parts(self, *_: object) -> None:
        """Select all alike parts, starting from a single selected part."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.select_alike()
        if self.footprint_list.GetSelectedItemsCount() > 1:
            self.logger.warning("Select only one component, please.")
            return
        selected_item = self.footprint_list.GetSelection()
        # The focused row is the one the user last clicked, which is not
        # always the selected one: ctrl-clicking a row out of a two-row
        # selection leaves the other row selected but the focus on the row
        # that was clicked. The list scrolls the focused row into view once
        # the click has been handled, so the focus is what has to be put
        # back to keep the viewport still.
        focused_item = self.footprint_list.GetCurrentItem()
        already_selected = []
        to_select = []
        for alike_item in self.partlist_data_model.select_alike(selected_item):
            if self.footprint_list.IsSelected(alike_item):
                already_selected.append(alike_item)
            else:
                to_select.append(alike_item)
        if not to_select:
            # Nothing to add. Replacing the selection with itself is not free:
            # on GTK it moves the selection anchor onto the survivor, so a
            # following shift-click ranges from the wrong row. Leave the
            # control's native state alone.
            return
        # SetSelections() selects every row again, and GTK leaves the
        # shift-click anchor on the last row it selects, so the new rows go
        # last: the anchor lands where selecting only them would leave it.
        alike = dv.DataViewItemArray()
        for alike_item in already_selected + to_select:
            alike.append(alike_item)
        self.select_alike_in_progress = True
        try:
            self.footprint_list.SetSelections(alike)
            # wxOSX moves the focus onto the highest row of the new selection,
            # so it goes back. GTK never moves its cursor here, and focusing a
            # row there scrolls it into view even when the focus is unchanged,
            # so the focus is only put back when it actually moved.
            if (
                focused_item.IsOk()
                and self.footprint_list.GetCurrentItem() != focused_item
            ):
                self.footprint_list.SetCurrentItem(focused_item)
        finally:
            self.select_alike_in_progress = False
            # The expansion's own selection events were ignored above.
            self.update_selection_count()

    def toggle_select_alike(self, e: Any) -> None:
        """Toggle auto-selecting alike parts on selection."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.select_alike()
        self.auto_select_alike = bool(e.IsChecked())
        self.settings.setdefault("general", {})["select_alike_auto"] = (
            self.auto_select_alike
        )
        self.save_settings()
        if self.auto_select_alike and self.footprint_list.GetSelectedItemsCount() == 1:
            self.select_alike_parts()

    def get_part_details(self, *_: object) -> None:
        """Show one modeless Part Details window per selected LCSC number."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.part_details()
        seen: set[str] = set()
        for item in self.footprint_list.GetSelections():
            lcsc = self.partlist_data_model.get_lcsc(item)
            if not lcsc or lcsc in seen:
                continue
            seen.add(lcsc)
            self.show_part_details_dialog(lcsc)

    def show_part_details_dialog(self, part):
        """Show the part details dialog (modeless so it doesn't block the app)."""
        dialog = PartDetailsDialog(self, part)
        dialog.Show()

    def update_library(self, *_: object) -> None:
        """Update the library from the JLCPCB CSV file."""
        if self.library is not None:
            self.library.update()

    def manage_corrections(self, *_: object) -> None:
        """Refresh displayed corrections after the manager's recovery attempts."""
        with CorrectionManagerDialog(self, "") as dialog:
            dialog.ShowModal()
        self.populate_footprint_list()

    def manage_part_preferences(self, *_: object) -> None:
        """Manage shared part preferences."""
        with PartPreferencesDialog(self) as dialog:
            dialog.ShowModal()

    def manage_settings(self, *_: object) -> None:
        """Manage settings."""
        with SettingsDialog(self) as dialog:
            dialog.ShowModal()

    def update_settings(self, e: Any) -> None:
        """Update the settings on change."""
        if e.section not in self.settings:
            self.settings[e.section] = {}
        self.settings[e.section][e.setting] = e.value

        if e.section == "general":
            if e.setting == "simplify_stock":
                self.partlist_data_model.set_simplify_stock(bool(e.value))
                selector = getattr(self, "_part_selector", None)
                if selector is not None:
                    selector.part_list_model.set_simplify_stock(bool(e.value))
            elif e.setting == "bom_estimator_show":
                self.bom_estimator_show = bool(e.value)
                self.bom_widget.set_visible(self.bom_estimator_show)
                if (
                    not self.bom_estimator_show
                    and self._why_standard_dialog is not None
                ):
                    self._why_standard_dialog.Close()
                self.Layout()
        elif e.section == "highlighting":
            if e.setting == "matches":
                if controller := getattr(self, "_variant_controller", None):
                    controller.view.ForceRefresh()
                else:
                    self.footprint_list.Refresh()
            elif e.setting == "stock_concern":
                self.recompute_stock_concerns()

        self.save_settings()

        if e.section == "library" and e.setting in ["selected_library", "data_path"]:
            self._apply_library_settings()

    def _apply_library_settings(self) -> None:
        """Switch catalogs after any active download has released its source paths."""
        self._catalog_ready = False
        self._invalidate_catalog_details()
        if self.library is not None and self.library.is_download_running():
            self._catalog_switch_pending = True
            self._refresh_catalog_views()
            return
        self._catalog_switch_pending = False
        try:
            if self.library is None:
                self.init_data(download_if_missing=False)
            else:
                if self.library.refresh_library_config() is False:
                    self._catalog_switch_pending = True
                    self._refresh_catalog_views()
                    return
                # Corrections and part preferences follow the new data folder
                # at once; the supplier facts follow before the repaint below.
                self._rebind_assembly_metadata()
                if self.library.state == LibraryState.INITIALIZED:
                    self._publish_catalog()
                else:
                    if self._project_storage_unavailable:
                        self.init_store()
                    self._clear_catalog_views()
        except (sqlite3.Error, OSError, ValueError) as error:
            self._set_project_storage_error(error)
            self._clear_catalog_views()

    def logbox_append(self, e):
        """Write text to the logbox."""
        self.logbox.WriteText(e.msg)

    def load_settings(self) -> None:
        """Load settings, seeding anything unset from default_settings.json."""
        self.settings = load_settings_document(PLUGIN_PATH)

    def decode_mainwindow_highlight_value(self, value: str) -> tuple[str, list[str]]:
        """Decode params cell text, optionally disabling highlight terms by setting."""
        text, terms = decode_highlighted_value(value)
        if not self.settings.get("highlighting", {}).get("matches", True):
            return text, []
        return text, terms

    def save_settings(
        self, variant_patch: Optional[VariantPreferencePatch] = None
    ) -> None:
        """Merge explicit variant changes without overwriting other windows' choices."""
        saved = save_settings_document(PLUGIN_PATH, self.settings, variant_patch)
        # Modeless children share this dictionary with the main window.
        self.settings.clear()
        self.settings.update(saved)

    def select_part(self, *_: object) -> None:
        """Select a part from the library and assign it to the selected footprint(s)."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.select_part()
        try:
            board = self._held_board()
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        selection = {}
        for item in self.footprint_list.GetSelections():
            ref = self.partlist_data_model.get_reference(item)
            selection[ref] = prefill_search(
                ref,
                self.partlist_data_model.get_value(item),
                self.partlist_data_model.get_footprint(item),
            )
        # A part the board no longer has offers no field search, so a
        # selection including it shares none.
        components = find_components(board, selection)
        prefill = shared_prefills(
            [
                field_prefills(
                    (field.name, field.text)
                    for field in components[ref].default.fields.values()
                )
                if ref in components
                else ()
                for ref in selection
            ]
        )
        if self._part_selector is not None:
            # Already open — re-target it at the new selection rather than
            # spawning a second window.
            self._part_selector.update_for(selection, prefill=prefill)
            self._part_selector.Raise()
            return
        # The selector clears self._part_selector itself from its EVT_CLOSE
        # handler before it destroys — no need for a destroy hook here.
        self._part_selector = PartSelectorDialog(self, selection, prefill=prefill)
        self._part_selector.Show()
        self._part_selector.Raise()

    def count_order_number_placeholders(self):
        """Count the JLC order/serial number placeholders."""
        count = 0
        for drawing in collection_items(self._legacy_board(), "GetDrawings"):
            if drawing.IsOnLayer(kicad_pcbnew.F_SilkS) or drawing.IsOnLayer(
                kicad_pcbnew.B_SilkS
            ):
                if isinstance(drawing, kicad_pcbnew.PCB_TEXT):
                    if drawing.GetText().strip() == "JLCJLCJLCJLC":
                        self.logger.info(
                            "Found placeholder for order number at %.1f/%.1f.",
                            kicad_pcbnew.ToMM(drawing.GetCenter().x),
                            kicad_pcbnew.ToMM(drawing.GetCenter().y),
                        )
                        count += 1

                if (
                    isinstance(drawing, kicad_pcbnew.PCB_SHAPE)
                    and drawing.GetShape() == kicad_pcbnew.S_RECT
                    and (
                        (hasattr(drawing, "IsFilled") and drawing.IsFilled())
                        or (hasattr(drawing, "IsSolidFill") and drawing.IsSolidFill())
                    )
                ):
                    corners = drawing.GetRectCorners()

                    top_left_x = min([p.x for p in corners], default=0)
                    top_left_y = min([p.y for p in corners], default=0)
                    bottom_right_x = max([p.x for p in corners], default=0)
                    bottom_right_y = max([p.y for p in corners], default=0)
                    width = kicad_pcbnew.ToMM(bottom_right_x - top_left_x)
                    height = kicad_pcbnew.ToMM(bottom_right_y - top_left_y)

                    if (
                        (width == 5 and height == 5)
                        or (width == 8 and height == 8)
                        or (width == 10 and height == 10)
                    ):
                        self.logger.info(
                            "Found placeholder for 2D barcode (%dmm x %dmm) at %.1f/%.1f.",
                            width,
                            height,
                            kicad_pcbnew.ToMM(drawing.GetCenter().x),
                            kicad_pcbnew.ToMM(drawing.GetCenter().y),
                        )
                        count += 1

                    if (width == 10 and height == 2) or (width == 2 and height == 10):
                        self.logger.info(
                            "Found placeholder for serial number at %.1f/%.1f.",
                            kicad_pcbnew.ToMM(drawing.GetCenter().x),
                            kicad_pcbnew.ToMM(drawing.GetCenter().y),
                        )
                        count += 1

        return count

    def build_generate_hook_env(
        self, stage: str, placeholder_count: int, generation_count: int
    ) -> dict[str, str]:
        """Build environment variables for configured generation hooks."""
        board_filename = self._legacy_board().GetFileName()
        artifact_paths = self.fabrication.get_artifact_paths()
        env = os.environ.copy()
        env.update(
            {
                "JLCPCB_HOOK_STAGE": stage,
                "JLCPCB_BOARD_PATH": board_filename,
                "JLCPCB_PROJECT_DIR": self.project_path,
                "JLCPCB_OUTPUT_DIR": self.fabrication.outputdir,
                "JLCPCB_GERBER_DIR": self.fabrication.gerberdir,
                "JLCPCB_GENERATION_COUNT": str(generation_count),
                "JLCPCB_PLACEHOLDER_COUNT": str(placeholder_count),
                "JLCPCB_ARTIFACT_GERBER_ZIP": artifact_paths["gerber_zip"],
                "JLCPCB_ARTIFACT_BOM_CSV": artifact_paths["bom_csv"],
                "JLCPCB_ARTIFACT_CPL_CSV": artifact_paths["cpl_csv"],
            }
        )
        if controller := getattr(self, "_variant_controller", None):
            env["JLCPCB_VARIANT"] = controller.session.output_variant
            env["JLCPCB_VARIANT_LABEL"] = controller.output_name
        return env

    def run_generate_hook(self, stage, env, allow_continue):
        """Run one configured generation hook and handle UI prompts on failures."""
        hooks_settings = self.settings.get("hooks", {})
        result = run_configured_hook(
            stage=stage,
            hooks_settings=hooks_settings,
            env_updates=env,
            working_dir=self.project_path,
            logger=self.logger,
        )
        if not result.command:
            return True

        if result.succeeded:
            return True

        error_text = format_hook_error(result)
        if allow_continue:
            dialog = wx.MessageDialog(
                self,
                f"The {stage}-generate hook failed.\n\n{error_text}\n\nContinue generation anyway?",
                "Pre-generate hook failed",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING | wx.CENTER,
            )
            dialog.SetYesNoLabels("Continue", "Cancel")
            choice = dialog.ShowModal()
            dialog.Destroy()
            return choice == wx.ID_YES

        wx.MessageBox(
            f"The {stage}-generate hook failed after generation completed.\n\n{error_text}",
            "Post-generate hook failed",
            style=wx.ICON_WARNING,
        )
        return False

    def prepare_copper_zones(self) -> bool:
        """Prepare copper and locate empty pours before reviewing board images."""
        try:
            refill = self.settings.get("gerber", {}).get("fill_zones", True)
            board = self.pcbnew.GetBoard()
            empty_pours = self.run_generation_step(
                "Filling copper zones" if refill else "Checking copper zone fills",
                self.fabrication.fill_zone_regions,
                board,
            )
            if not empty_pours:
                return True
            operation = "review"
            listed = "\n".join(
                f"  {pour.diagnostic_label} (ID {pour.zone_id}): "
                f"{pour.location_text}; {pour.dimensions_text}; {pour.fill_status_text}"
                for pour in empty_pours
            )
            dialog = EmptyCopperZonesDialog(
                self,
                board,
                self.pcbnew,
                empty_pours,
                for_review=True,
            )
            try:
                result = dialog.ShowModal()
            finally:
                dialog.Destroy()
            self.logger.warning(
                "Copper zones with no filled copper, user chose to %s %s:\n%s",
                "continue" if result == wx.ID_YES else "stop",
                operation,
                listed,
            )
            if result != wx.ID_YES:
                self.report_generation_step(
                    f"{operation.title()} stopped by empty copper zones"
                )
                return False
            return True
        finally:
            # Configure opens outside Generate; Pulse() would otherwise keep bouncing.
            self.reset_gauge()

    def _impedance_plan_for_generation(
        self, impedance_controls: Any, layer_count: Optional[int]
    ) -> tuple[bool, Any]:
        """Check review after copper preparation; open Configure when approval is needed.

        Returns ``(True, plan)`` when generation may continue (``plan`` is ``None`` when
        controlled impedance is disabled). Returns ``(False, None)`` when the user
        cancelled or left review incomplete; that path must not log an ERROR traceback.
        """
        try:
            return _read_impedance_for_generation(
                impedance_controls,
                lambda: self.run_generation_step(
                    "Checking controlled-impedance configuration",
                    impedance_controls.preflight,
                    layer_count,
                ),
                self.logger,
            )
        except ImpedanceValidationError as error:
            self.logger.info(
                "Controlled-impedance review is required before generation: %s",
                error,
            )
            self.report_generation_step(
                "Controlled-impedance review required; opening configuration"
            )
            prepared_source = impedance_controls.prepared_source_revision(
                self.fabrication.board
            )
            with _interactive_cursor():
                configured = impedance_controls.on_configure(
                    None, prepared_source=prepared_source
                )
            if configured is False:
                self.logger.warning(
                    "Fabrication generation stopped: controlled-impedance "
                    "configuration was cancelled or could not finish. Generate again."
                )
                self.report_generation_step(
                    "Stopped: controlled-impedance configuration incomplete"
                )
                return False, None
            try:
                return _read_impedance_for_generation(
                    impedance_controls,
                    lambda: self.run_generation_step(
                        "Checking controlled-impedance configuration",
                        impedance_controls.preflight,
                        layer_count,
                    ),
                    self.logger,
                )
            except ImpedanceValidationError as still_incomplete:
                self.logger.warning(
                    "Fabrication generation stopped: controlled-impedance review "
                    "incomplete (%s)",
                    still_incomplete,
                )
                self.report_generation_step(
                    "Stopped: controlled-impedance review incomplete"
                )
                return False, None

    def generate_fabrication_data(self, *_: object) -> None:
        """Generate fabrication data."""
        if self._project_storage_unavailable:
            self.logger.warning(
                "Cannot generate fabrication files while part assignments are unavailable."
            )
            return
        self._generating = True
        self.generate_button.Enable(False)
        self.reset_gauge()
        wx.BeginBusyCursor()
        self._current_generation_step = "initialization"
        try:
            corrections = self.run_generation_step(
                "Validating corrections",
                self.read_valid_corrections_for_generation,
            )
            if controller := getattr(self, "_variant_controller", None):
                controller.begin_generation(corrections)
                placements = self.run_generation_step(
                    "Preparing placement data",
                    self.fabrication.prepare_cpl,
                    corrections,
                )
            else:
                self._legacy_board()
                self._ordinary_generating = True
                output = self.run_generation_step(
                    "Preparing placement data",
                    self.fabrication.begin_ordinary_generation,
                    corrections,
                )
                placements = output.cpl_rows
            layer_selection = self.layer_selection.GetSelection()
            number = re.search(r"\d+", self.layer_selection.GetString(layer_selection))
            layer_count = int(number.group(0)) if number else None
            impedance_controls = getattr(self, "_impedance", None)
            impedance_plan = None
            reports = None
            report_board = None

            def verify_impedance(enabled_step: str, disabled_step: str) -> bool:
                """Keep normal concurrency guards unless omission was explicitly chosen."""
                nonlocal impedance_plan
                if impedance_controls is None:
                    return True
                if impedance_plan is _OMIT_IMPEDANCE_REPORTS:
                    impedance_controls.verify_omission()
                    return True
                enabled = impedance_plan is not None
                ready, result = _read_impedance_for_generation(
                    impedance_controls,
                    lambda: self.run_generation_step(
                        enabled_step if enabled else disabled_step,
                        impedance_controls.verify_current
                        if enabled
                        else impedance_controls.verify_disabled,
                        *((impedance_plan, layer_count) if enabled else ()),
                    ),
                    self.logger,
                )
                if result is _OMIT_IMPEDANCE_REPORTS:
                    impedance_plan = result
                return ready

            # Collect every fabrication finding before the export review, so
            # one decision covers them all.
            findings = value_mismatch_findings(
                self.run_generation_step(
                    "Checking part consistency",
                    self.fabrication.get_part_consistency_warnings,
                )
            )
            snapshot = self.fabrication.output_snapshot
            if snapshot is not None:

                def lookup(code: str) -> Optional[dict[str, Any]]:
                    """Keep cached records usable while the catalog is updating."""
                    details = self._catalog_get_part_details(code, refresh_rows=False)
                    if not details and (
                        not self.is_catalog_available()
                        or self.library.is_download_running()
                    ):
                        return None
                    return details

                findings += self.run_generation_step(
                    "Checking passive part values",
                    passive_value_findings,
                    snapshot.bom_groups,
                    lookup,
                )
            order_number = self.settings.get("general", {}).get("order_number")
            if order_number:
                placeholder_count = self.run_generation_step(
                    "Checking order/serial placeholders",
                    self.count_order_number_placeholders,
                )
                findings += placeholder_findings(placeholder_count)
            refill = self.settings.get("gerber", {}).get("fill_zones", True)
            findings += empty_zone_findings(
                self.run_generation_step(
                    "Filling copper zones" if refill else "Checking copper zone fills",
                    self.fabrication.fill_zone_regions,
                )
            )
            # Match Configure: prepare copper before the review digest is checked.
            if impedance_controls is not None:
                ready, impedance_plan = self._impedance_plan_for_generation(
                    impedance_controls, layer_count
                )
                if not ready:
                    return

            findings += self.run_generation_step(
                "Running pre-export DRC check",
                self.drc_review_findings,
            )
            # Named without a progress line, so a pane that fails to open is
            # reported as the review rather than as the DRC step before it.
            self._current_generation_step = "Reviewing findings"
            if not self.review_generation_findings(findings):
                self.report_generation_step("Cancelled at review")
                return

            if not order_number:
                # Only the generation hooks need the count here, but a failure
                # must still be attributed to this step rather than the last one.
                placeholder_count = self.run_generation_step(
                    "Counting order/serial placeholders",
                    self.count_order_number_placeholders,
                )

            current_generation_count = self.store.get_generation_count()
            pre_hook_env = self.build_generate_hook_env(
                stage="pre",
                placeholder_count=placeholder_count,
                generation_count=current_generation_count,
            )
            if not self.run_generate_hook("pre", pre_hook_env, allow_continue=True):
                return

            self.fabrication.validate_generation()
            if not verify_impedance(
                "Validating controlled-impedance review after board preparation",
                "Checking controlled impedance remains disabled after board preparation",
            ):
                return

            self.run_generation_step(
                "Plotting Gerbers",
                self.fabrication.generate_geber,
                layer_count,
            )

            self.run_generation_step(
                "Generating Excellon drill/map files",
                self.fabrication.generate_excellon,
            )

            if (
                impedance_plan is not None
                and impedance_plan is not _OMIT_IMPEDANCE_REPORTS
            ):
                report_board = self.pcbnew.GetBoard()
                if getattr(self, "_variant_controller", None):
                    report_board = self.run_generation_step(
                        "Preparing controlled-impedance output board",
                        self.fabrication.get_report_board,
                    )
                    self.run_generation_step(
                        "Validating controlled-impedance output variant",
                        impedance_controls.verify_output_board,
                        impedance_plan,
                        report_board,
                        layer_count,
                    )
                with TemporaryDirectory(prefix="jlcpcb-impedance-export-") as scratch:
                    capture_options = getattr(
                        impedance_controls, "export_capture_options", None
                    )

                    def render_impedance_reports() -> Any:
                        """Pass reuse options inside the existing timed callable contract."""
                        return export_impedance_reports(
                            impedance_plan,
                            report_board,
                            self.pcbnew,
                            Path(scratch),
                            **(
                                capture_options(impedance_plan, report_board)
                                if callable(capture_options)
                                else {}
                            ),
                        )

                    reports = self.run_generation_step(
                        "Generating controlled-impedance workbook and HTML report",
                        render_impedance_reports,
                    )
                    if not verify_impedance(
                        "Validating controlled-impedance review after report rendering",
                        "Checking controlled impedance remains disabled after report rendering",
                    ):
                        return
                    if impedance_plan is not _OMIT_IMPEDANCE_REPORTS:
                        self.run_generation_step(
                            "Validating controlled-impedance captures before archive",
                            impedance_controls.verify_report_captures,
                            impedance_plan,
                            reports,
                            report_board,
                        )
                    entries = (
                        ()
                        if impedance_plan is _OMIT_IMPEDANCE_REPORTS
                        else (
                            ArchiveEntry(reports.workbook, reports.workbook.name),
                            ArchiveEntry(reports.html_report, reports.html_report.name),
                        )
                    )
                    self.run_generation_step(
                        "Creating Gerber archive (.zip)",
                        self.fabrication.zip_gerber_excellon,
                        entries,
                    )
            else:
                if not verify_impedance(
                    "Validating controlled-impedance review before Gerber archive",
                    "Checking controlled impedance remains disabled before Gerber archive",
                ):
                    return
                self.run_generation_step(
                    "Creating Gerber archive (.zip)",
                    self.fabrication.zip_gerber_excellon,
                )

            self.run_generation_step(
                "Generating placement file (CPL)",
                self.fabrication.write_cpl,
                placements,
            )

            self.run_generation_step(
                "Generating BOM",
                self.fabrication.generate_bom,
            )

            if getattr(self, "_variant_controller", None):
                if (
                    reports is not None
                    and impedance_plan is not _OMIT_IMPEDANCE_REPORTS
                ):
                    if not verify_impedance(
                        "Validating controlled-impedance review before publication",
                        "Checking controlled impedance remains disabled before publication",
                    ):
                        return
                    if impedance_plan is _OMIT_IMPEDANCE_REPORTS:
                        # The final choice must also change the already-staged ZIP.
                        self.run_generation_step(
                            "Rebuilding Gerber archive without impedance reports",
                            self.fabrication.zip_gerber_excellon,
                        )
                    else:
                        self.run_generation_step(
                            "Validating controlled-impedance captures before publication",
                            impedance_controls.verify_report_captures,
                            impedance_plan,
                            reports,
                            report_board,
                        )
                if impedance_plan is _OMIT_IMPEDANCE_REPORTS:
                    self.run_generation_step(
                        "Validating PCB identity after report omission",
                        impedance_controls.verify_omission,
                    )
                self._current_generation_step = "Publishing fabrication files"
                self.report_generation_step(self._current_generation_step)
                with (
                    self.store.generation_publication_lock(),
                    ExitStack() as publication,
                    self.store.generation_counter_transaction(
                        expected_count=current_generation_count
                    ) as generation_count,
                ):
                    publication.enter_context(self.fabrication.generation_publication())
            else:
                self.fabrication.validate_generation()
                generation_count = self.store.increment_generation_count()
            post_hook_env = self.build_generate_hook_env(
                stage="post",
                placeholder_count=placeholder_count,
                generation_count=generation_count,
            )
            self.run_generate_hook("post", post_hook_env, allow_continue=False)

            self.report_generation_step("Fabrication data generation complete")
            self.reset_gauge()
        except Exception as exc:
            self.logger.exception(
                "Fabrication data generation failed during %s",
                self._current_generation_step,
            )
            wx.MessageBox(
                f"Fabrication data generation failed during: {self._current_generation_step}\n\n{exc}",
                "Generate fabrication data",
                wx.OK | wx.ICON_ERROR | wx.CENTER,
            )
        finally:
            self._current_generation_step = "initialization"
            self._generating = False
            self.reset_gauge()
            if wx.IsBusy():
                wx.EndBusyCursor()
            if controller := getattr(self, "_variant_controller", None):
                controller.end_generation()
            else:
                self.fabrication.end_ordinary_generation()
                self._ordinary_generating = False
                self.generate_button.Enable(True)

    def review_generation_findings(self, findings: Sequence[Finding]) -> bool:
        """Ask once about the findings that need a decision; True means generate.

        Every finding is logged first, so the log keeps them even if the pane
        cannot be shown. Without an error or a warning nothing is shown.
        """
        log_findings(self.logger, findings)
        if not needs_review(findings):
            return True
        # The pane is interactive, so it gets the ordinary cursor.
        busy = wx.IsBusy()
        if busy:
            wx.EndBusyCursor()
        try:
            with GenerationReviewDialog(self, findings) as dialog:
                generate = dialog.ShowModal() == wx.ID_OK
        finally:
            if busy:
                wx.BeginBusyCursor()
        self.logger.warning(
            "Review before generating: user chose %s",
            "Generate anyway" if generate else "Cancel",
        )
        return generate

    def save_board_for_drc(self) -> None:
        """Save the current board so DRC checks operate on latest board state."""
        board = self._legacy_board()
        board_filename = board.GetFileName()
        if not board_filename:
            raise RuntimeError("Board must be saved before running DRC checks")

        if hasattr(board, "Save"):
            try:
                saved = board.Save(board_filename)
            except TypeError:
                saved = board.Save()
        elif hasattr(self.pcbnew, "SaveBoard"):
            saved = self.pcbnew.SaveBoard(board_filename, board)
        else:
            raise RuntimeError("Unable to save board using current KiCad API")

        # A save that returns nothing is taken as done; only False is a refusal.
        if saved is False:
            raise RuntimeError(f"KiCad did not save {board_filename}")

    def drc_review_findings(self) -> list[Finding]:
        """Run the forced DRC; return its errors, or why it couldn't run, as findings."""
        if not self.settings.get("gerber", {}).get("force_drc", False):
            return []

        board_filename = self._legacy_board().GetFileName()
        if not board_filename:
            return [drc_failed_finding("the board must be saved first")]

        try:
            self.save_board_for_drc()
        except Exception as exc:
            return [drc_failed_finding(f"saving the board failed: {exc}")]

        try:
            drc_counter = DRCViolationCounter(
                pcbnew_module=self.pcbnew,
                working_dir=self.project_path,
            )
            self.flush_generation_ui()
            count, messages = drc_counter.get_error_violations(board_filename)
        except Exception as exc:
            self.logger.exception("Unexpected error while running forced DRC")
            return [drc_failed_finding(str(exc))]
        return drc_findings(count, messages)

    def copy_part_lcsc(self, *_: object) -> None:
        """Copy the selected assignment value to the clipboard."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.dispatch_action(
                "copy_cell", controller.view.selected_target
            )
        for item in self.footprint_list.GetSelections():
            if lcsc := self.partlist_data_model.get_lcsc(item):
                if wx.TheClipboard.Open():
                    wx.TheClipboard.SetData(wx.TextDataObject(lcsc))
                    wx.TheClipboard.Close()

    def paste_part_lcsc(self, *_: object) -> None:
        """Paste a lcsc number from the clipboard to the current part."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.dispatch_action("paste", controller.view.selected_target)
        text_data = wx.TextDataObject()
        success = False
        if wx.TheClipboard.Open():
            success = wx.TheClipboard.GetData(text_data)
            wx.TheClipboard.Close()
        if success:
            if (lcsc := extract_lcsc(text_data.GetText())) != "":
                references = [
                    self.partlist_data_model.get_reference(item)
                    for item in self.footprint_list.GetSelections()
                ]
                if not references or not self._can_apply_user_assignments():
                    return
                self._apply_lcsc_assignments(
                    dict.fromkeys(references, lcsc), remember_part_preferences=True
                )

    def add_correction(self, e: wx.CommandEvent) -> None:
        """Add part correction for the current part."""
        without_lcsc = []
        for item in self.footprint_list.GetSelections():
            if e.GetId() == ID_CONTEXT_MENU_ADD_ROT_BY_REFERENCE:
                if reference := self.partlist_data_model.get_reference(item):
                    with CorrectionManagerDialog(
                        self, "^" + re.escape(reference) + "$"
                    ) as dialog:
                        dialog.ShowModal()
            elif e.GetId() == ID_CONTEXT_MENU_ADD_ROT_BY_PACKAGE:
                if footprint := self.partlist_data_model.get_footprint(item):
                    with CorrectionManagerDialog(
                        self, "^" + re.escape(footprint)
                    ) as dialog:
                        dialog.ShowModal()
            elif e.GetId() == ID_CONTEXT_MENU_ADD_ROT_BY_NAME:
                if value := self.partlist_data_model.get_value(item):
                    with CorrectionManagerDialog(self, re.escape(value)) as dialog:
                        dialog.ShowModal()
            elif e.GetId() == ID_CONTEXT_MENU_ADD_ROT_BY_LCSC:
                if lcsc := self.partlist_data_model.get_lcsc(item):
                    with CorrectionManagerDialog(self, "", lcsc_part=lcsc) as dialog:
                        dialog.ShowModal()
                else:
                    without_lcsc.append(self.partlist_data_model.get_reference(item))
        if without_lcsc:
            wx.MessageBox(
                "No LCSC number is assigned to " + ", ".join(without_lcsc) + ".",
                "No LCSC number",
                style=wx.ICON_WARNING,
            )
        self.populate_footprint_list()

    def _mark_legacy_migration_retired(
        self, generation_id: Optional[str] = None
    ) -> None:
        """Resolve notices after archival or a locked recheck of an inactive source."""
        check: Optional[Callable[[], bool]] = None
        if generation_id is None:
            # A table may have been recreated since the caller read its state.
            # Recheck under the report lock before resolving existing notices.
            def inactive_source() -> bool:
                return not plan_legacy_migration(
                    self.store.dbfile, (), lambda _component_id: None
                ).active_table

            check = inactive_source

        try:
            mark_legacy_migration_reports_retired(
                self.project_path,
                self.store.dbfile,
                generation_id=generation_id,
                source_check=check,
            )
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
            raise _LegacyMigrationNoticeError(
                f"Unable to update legacy migration notices: {error}"
            ) from error

    def _finalize_legacy_assignments(
        self, outcome: Optional[ExportOutcome], *, schematic_saved: bool
    ) -> list[str]:
        """Archive only recovery data proven durable in schematics or saved PCBs."""
        diagnostics = list(outcome.diagnostics) if outcome is not None else []
        eligible = not schematic_saved or (
            outcome is not None and outcome.retirement_eligible
        )
        if getattr(self, "_legacy_migration_failed", False):
            eligible = False
            diagnostics.append(
                "Legacy recovery remains incomplete; its recovery data was retained."
            )
        # Another window can archive the table while this window still holds its
        # first observation after an audit write failure. Retry that observation
        # before reading current coverage or returning for an inactive table.
        startup = getattr(self, "_legacy_audit_pending_plan", None)
        if startup is not None and not self._persist_legacy_migration_audit(
            startup, provenance_only=True
        ):
            raise _LegacyMigrationAuditError(
                f"Unable to save legacy migration audit: {self._legacy_audit_error}"
            )
        try:
            plan, state, _footprints = self._legacy_migration_state()
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as error:
            diagnostics.append(f"Unable to verify legacy recovery coverage: {error}")
            return diagnostics
        if not plan.active_table:
            self._mark_legacy_migration_retired()
            return diagnostics
        if not plan.retirement_eligible or plan.assignments:
            eligible = False
            for row in (
                *plan.unresolved,
                *(row for row in plan.rows if row.status == "planned"),
            ):
                diagnostics.append(
                    f"Legacy assignment retained for {row.reference} "
                    f"[{', '.join(row.component_ids)}]: {row.reason}"
                )
        board = self._legacy_board()
        # The schematic may have been replaced after the exporter returned. Only
        # still-present, unambiguous values can substitute for a saved PCB.
        saved_ids = frozenset(outcome.saved) if outcome is not None else frozenset()
        links = dict(state[2]) if len(state) > 2 else {}
        durable_schematic_ids = frozenset(
            part.component_id
            for part in state[0]
            if part.component_id in saved_ids
            and (value := safe_assignment_value(part.assignment, part.lcsc)) is not None
            and (link := links.get(part.component_id)) is not None
            and link.status == "linked"
            and link.members
            and all(
                safe_assignment_value(assignment, lcsc) == value
                for assignment, lcsc in link.members
            )
        )
        coverage = collect_saved_board_coverage(
            board.GetFileName(),
            state[0],
            plan.rows,
            load_board=read_saved_pcb_assignments,
            schematic_saved_ids=durable_schematic_ids,
        )
        disclosed = set(coverage.sibling_diagnostics)
        diagnostics.extend(
            message for message in coverage.diagnostics if message not in disclosed
        )
        for message in getattr(coverage, "advisories", ()):
            self.logger.info("%s", message)
        eligible = eligible and coverage.eligible
        if not self._persist_legacy_migration_audit(
            plan, retention_messages=coverage.sibling_notices
        ):
            raise _LegacyMigrationAuditError(
                f"Unable to save legacy migration audit: {self._legacy_audit_error}"
            )
        if eligible:

            def sources_unchanged() -> bool:
                self._legacy_board()
                current_plan, current_state, _current_footprints = (
                    self._legacy_migration_state()
                )
                return (
                    current_plan.active_digest == plan.active_digest
                    and current_state == state
                    and verify_saved_board_sources(coverage)
                )

            archive = retire_legacy_part_info(
                self.store.dbfile,
                expected_digest=plan.active_digest,
                source_check=sources_unchanged,
            )
            if archive is not None:
                # Do not clear notices from a merely eligible scan: the saved
                # sources may change before the SQLite source guard runs.
                self._mark_legacy_migration_retired(plan.active_generation)
            else:
                self._mark_legacy_migration_retired()
        return diagnostics

    def export_to_schematic(self, *, interactive: bool = True) -> Optional[bool]:
        """Finalize on close: True completed, False keep open, None close unsaved.

        Projects without a matching schematic need no write or file picker.
        Forced shutdown never opens a dialog or approves a schematic lock.
        """
        schematic_saved = False
        native_finalization = False
        outcome: Optional[ExportOutcome] = None
        try:

            def check_board() -> None:
                """Never save a stale window's assignments into another project."""
                identity = getattr(self, "_schematic_board_identity", None)
                if (
                    identity is not None
                    and board_identity(self.pcbnew.GetBoard()) != identity
                ):
                    raise BoardChanged(
                        "The PCB was closed, replaced, or saved under another name. "
                        "Reopen JLCPCB Tools before saving its schematic."
                    )

            project_name = authenticated_project_name(
                getattr(self, "pcbnew", None), self.project_path
            )
            discovery = discover_project_schematics(
                self.project_path,
                self.board_name,
                project_name,
            )
            if discovery.status == "unresolved":
                raise ValueError("; ".join(discovery.diagnostics))
            paths = list(discovery.paths)
            schema_context = {}
            if project_name:
                schema_context["shared_project"] = True
            if getattr(discovery, "root_uuids", ()):
                schema_context = {
                    "root_uuids": dict(discovery.root_uuids),
                    "shared_project": True,
                }
            native_finalization = not paths
            if not paths:
                self.logger.info(
                    "No project schematic found; finalizing native assignment recovery"
                )
            controller = getattr(self, "_variant_controller", None)

            def export(**approval: object) -> Optional[bool]:
                nonlocal outcome
                check_board()
                locks = approval.get("approved_locks", ())
                if not isinstance(locks, (list, tuple, set)):
                    locks = ()
                decision = self._backup_schematics_before_first_write(
                    interactive=interactive,
                    approved_locks=locks,
                )
                if decision is not True:
                    return decision
                if controller is not None:
                    outcome = controller.export_to_schematic(
                        paths, **approval, **schema_context
                    )
                else:
                    outcome = SchematicExport(self).load_schematic(
                        paths, **approval, **schema_context
                    )
                return True

            try:
                decision = export() if paths else True
            except SchematicLockedError as exc:
                if not interactive:
                    raise
                decision = self.confirm_locked_schematic_export(exc)
                if decision is not True:
                    return decision
                decision = export(approved_locks=[path for path, _info in exc.locks])
            if decision is not True:
                return decision
            schematic_saved = bool(paths)
            if paths:
                check_board()
            diagnostics = self._finalize_legacy_assignments(
                outcome, schematic_saved=schematic_saved
            )
            self._report_schematic_save(
                diagnostics,
                interactive=interactive,
                schematic_saved=schematic_saved,
                pos_advisories=getattr(outcome, "pos_advisories", ()),
            )
            self._show_pending_legacy_migration_audit(interactive=interactive)
            return True
        except Exception as exc:
            if isinstance(exc, _LegacyMigrationNoticeError):
                self.logger.exception("Legacy migration notices could not be updated")
                title = "Legacy migration report not updated"
                message = (
                    f"{exc}\n\nThe existing migration history was preserved. "
                    "Keep this window open to retry, or close and reopen JLCPCB "
                    "Tools to refresh the migration notices."
                )
                close_label = "Close"
            elif isinstance(exc, _LegacyMigrationAuditError):
                self.logger.exception("Legacy migration audit could not be saved")
                title = "Legacy migration audit not saved"
                message = (
                    (
                        "Safe schematic changes were saved.\n\n"
                        if schematic_saved
                        else ""
                    )
                    + f"{exc}\n\nKeep this window open to correct the problem and retry. "
                    "Closing now can lose migration history that has not reached disk."
                )
                close_label = "Close without audit"
            elif native_finalization:
                self.logger.exception("Legacy assignment recovery finalization failed")
                title = "Legacy assignment recovery incomplete"
                message = (
                    f"Could not finalize legacy assignment recovery:\n\n{exc}\n\n"
                    "Recovery data was retained. Save the PCB in KiCad to persist "
                    "native changes, then reopen JLCPCB Tools to retry."
                )
                close_label = "Close"
            elif schematic_saved:
                self.logger.exception(
                    "Legacy assignment cleanup failed after schematic save"
                )
                title = "Legacy assignment cleanup failed"
                message = (
                    "The schematics were saved, but the old part assignment table "
                    f"could not be archived:\n\n{exc}\n\n"
                    "Keep this window open to correct the problem and retry, or "
                    "close and retry cleanup after the next successful save."
                )
                close_label = "Close"
            else:
                self.logger.exception("Automatic schematic save failed")
                title = "Schematic save failed"
                message = (
                    f"Could not save the schematic:\n\n{exc}\n\n"
                    "Keep this window open to correct the problem and try again, "
                    "or close without saving the remaining changes."
                )
                close_label = "Close without saving"
            if not interactive:
                return False
            # Use wx's modal lifecycle so forced close can end the prompt on macOS.
            dialog = wx.GenericMessageDialog(
                self,
                message,
                title,
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_ERROR | wx.CENTER,
            )
            try:
                dialog.SetYesNoLabels(close_label, "Keep open")
                result = dialog.ShowModal()
            finally:
                dialog.Destroy()
            return None if result == wx.ID_YES else False

    def _report_schematic_save(
        self,
        diagnostics: Sequence[str],
        *,
        interactive: bool,
        schematic_saved: bool = True,
        pos_advisories: Sequence[str] = (),
    ) -> None:
        """Keep the complete preservation report available after this window closes."""
        path = Path(self.project_path) / "jlcpcb" / "schematic-save-report.txt"
        messages = tuple(dict.fromkeys((*diagnostics, *pos_advisories)))
        if not messages:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                self.logger.warning(
                    "Unable to remove the old schematic save report: %s", error
                )
            return
        for message in dict.fromkeys(diagnostics):
            self.logger.warning("%s", message)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            result_text = (
                "Safe schematic changes were saved."
                if schematic_saved
                else "Recovered native assignments remain in KiCad. Save the PCB to retain them."
            )
            path.write_text(
                "Assignment recovery and save report\n\n"
                + result_text
                + " The following settings or recovery data need review:\n\n"
                + "\n".join(messages)
                + "\n",
                encoding="utf-8",
            )
            notice = ""
            if diagnostics:
                notice = (
                    result_text
                    + " Some assignments or legacy recovery data need review.\n\n"
                )
            if pos_advisories:
                notice += pos_advisories[0] + "\n\n"
            notice += f"The complete report is saved in:\n{path}"
        except OSError as error:
            self.logger.warning(
                "Unable to save the schematic assignment report: %s", error
            )
            notice = (
                (
                    "Safe schematic changes were saved"
                    if schematic_saved
                    else "Native assignment recovery was checked"
                )
                + f", but the preservation report could not be saved: {error}\n\n"
                + "\n".join(messages)
            )
        if interactive:
            only_pos = not diagnostics and bool(pos_advisories)
            dialog = wx.GenericMessageDialog(
                self,
                notice,
                "Position file exclusions"
                if only_pos
                else "Schematic assignments preserved",
                wx.OK
                | (wx.ICON_INFORMATION if only_pos else wx.ICON_WARNING)
                | wx.CENTER,
            )
            try:
                dialog.ShowModal()
            finally:
                dialog.Destroy()

    def confirm_locked_schematic_export(
        self, error: SchematicLockedError
    ) -> Optional[bool]:
        """Choose save anyway, close unsaved, or cancel closing (the default).

        KiCad's lock file cannot show whether its session is still running,
        so this asks the way KiCad does when it finds one.
        """
        dialog = wx.GenericMessageDialog(
            self,
            f"{error}\n\nIf a Schematic Editor has a locked file open, save and "
            "close it first: its next save would overwrite this export. A lock "
            "file left over from a crash can be deleted.\n\n"
            "See KiCad issue #2077: https://gitlab.com/kicad/code/kicad/-/issues/2077",
            "Schematic Locked",
            wx.YES_NO | wx.CANCEL | wx.CANCEL_DEFAULT | wx.ICON_WARNING | wx.CENTER,
        )
        try:
            dialog.SetYesNoCancelLabels("Save Anyway", "Close without saving", "Cancel")
            result = dialog.ShowModal()
        finally:
            dialog.Destroy()
        self.logger.warning(
            "%s\nUser chose to %s the schematic export",
            error,
            "continue" if result == wx.ID_YES else "stop",
        )
        return True if result == wx.ID_YES else None if result == wx.ID_NO else False

    def save_selected_part_preferences(self, *_: object) -> None:
        """Remember the selected LCSC assignments as part preferences."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.save_preferences()
        if self.store is None:
            return
        preferences = []
        try:
            self._read_board()
            for item in self.footprint_list.GetSelections():
                reference = self.partlist_data_model.get_reference(item)
                if part := self.store.get_part(reference):
                    preferences.append((part["footprint"], part["value"], part["lcsc"]))
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        self._save_part_preferences(preferences)

    def apply_selected_part_preferences(self, *_: object) -> None:
        """Apply matching part preferences to the selected rows."""
        if not self._can_apply_user_assignments():
            return
        if controller := getattr(self, "_variant_controller", None):
            return controller.apply_preferences()
        assignments = {}
        try:
            self._read_board()
            for item in self.footprint_list.GetSelections():
                reference = self.partlist_data_model.get_reference(item)
                part = self.store.get_part(reference)
                if part is None:
                    continue
                footprint, value = part["footprint"], part["value"]
                if footprint and value:
                    if preference := self.library.get_part_preference(footprint, value):
                        assignments[reference] = preference
            updated_references = self._apply_lcsc_assignments(assignments)
        except BoardChanged as error:
            self._set_project_storage_error(error)
            return
        except sqlite3.Error as error:
            self.logger.warning("Unable to apply part preferences: %s", error)
            return
        if updated_references:
            self.logger.info(
                "Applied part preferences to %d assignment(s).", len(updated_references)
            )

    def enter_part_lcsc(self, *_: object) -> None:
        """Assign a typed LCSC number, including one the catalog does not list."""
        if controller := getattr(self, "_variant_controller", None):
            return controller.dispatch_action(
                "enter_lcsc", controller.view.selected_target
            )
        selections = self.footprint_list.GetSelections()
        references = [
            self.partlist_data_model.get_reference(item) for item in selections
        ]
        if not references or not self._can_apply_user_assignments(
            require_catalog=False
        ):
            return
        current = {self.partlist_data_model.get_lcsc(item) for item in selections}
        lcsc = self.prompt_manual_lcsc(
            references, current.pop() if len(current) == 1 else ""
        )
        if not lcsc or (details := self.manual_lcsc_details(lcsc)) is None:
            return
        self._apply_lcsc_assignments(
            dict.fromkeys(references, lcsc),
            details={lcsc: details},
            remember_part_preferences=True,
            require_catalog=False,
        )

    def prompt_manual_lcsc(self, references: Sequence[str], initial: str = "") -> str:
        """Ask for one LCSC number; return it canonicalized, or "" when cancelled."""
        with LcscEntryDialog(self, references, initial) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return ""
            return dialog.code

    def manual_lcsc_details(self, lcsc: str) -> Optional[dict[str, Any]]:
        """Return catalog details to assign a typed number with, or None to cancel.

        The catalog lists only JLC's assembly library, yet JLC also assembles
        LCSC-only parts it buys in through pre-order or global sourcing, and a
        catalog can be older than the part. A number it does not list is asked
        about once. With no catalog there is nothing to check, so no question;
        the same holds while Update library rewrites the catalog in place.
        """
        if not self.is_catalog_available() or self.library.is_download_running():
            return {}
        try:
            details = self._catalog_get_part_details(lcsc, strict=True)
        except (sqlite3.Error, OSError) as error:
            self.logger.warning(
                "Unable to look up %s in the parts catalog: %s", lcsc, error
            )
            return None
        if details:
            return details
        with wx.MessageDialog(
            self,
            f"{lcsc} isn't in the downloaded JLC parts library. JLC can still "
            "assemble parts it buys in through pre-order or global sourcing, and "
            "your library may be older than the part.\n\nAssign it anyway?",
            "Enter LCSC",
            wx.YES_NO | wx.ICON_QUESTION | wx.CENTER,
        ) as dialog:
            dialog.SetYesNoLabels("Assign", "Cancel")
            return {} if dialog.ShowModal() == wx.ID_YES else None

    def OnRightDown(self, *_: object) -> None:
        """Right click context menu for action on parts table."""
        right_click_menu = wx.Menu()

        copy_lcsc = wx.MenuItem(
            right_click_menu, ID_CONTEXT_MENU_COPY_LCSC, "Copy LCSC"
        )
        right_click_menu.Append(copy_lcsc)
        right_click_menu.Bind(wx.EVT_MENU, self.copy_part_lcsc, copy_lcsc)

        paste_lcsc = wx.MenuItem(
            right_click_menu, ID_CONTEXT_MENU_PASTE_LCSC, "Paste LCSC"
        )
        right_click_menu.Append(paste_lcsc)
        right_click_menu.Bind(wx.EVT_MENU, self.paste_part_lcsc, paste_lcsc)

        enter_lcsc = wx.MenuItem(
            right_click_menu, ID_CONTEXT_MENU_ENTER_LCSC, "Enter LCSC…"
        )
        right_click_menu.Append(enter_lcsc)
        right_click_menu.Bind(wx.EVT_MENU, self.enter_part_lcsc, enter_lcsc)

        correction_by_reference = wx.MenuItem(
            right_click_menu,
            ID_CONTEXT_MENU_ADD_ROT_BY_REFERENCE,
            "Add Correction by reference",
        )
        right_click_menu.Append(correction_by_reference)
        right_click_menu.Bind(wx.EVT_MENU, self.add_correction, correction_by_reference)

        correction_by_package = wx.MenuItem(
            right_click_menu,
            ID_CONTEXT_MENU_ADD_ROT_BY_PACKAGE,
            "Add Correction by package",
        )
        right_click_menu.Append(correction_by_package)
        right_click_menu.Bind(wx.EVT_MENU, self.add_correction, correction_by_package)

        correction_by_name = wx.MenuItem(
            right_click_menu, ID_CONTEXT_MENU_ADD_ROT_BY_NAME, "Add Correction by name"
        )
        right_click_menu.Append(correction_by_name)
        right_click_menu.Bind(wx.EVT_MENU, self.add_correction, correction_by_name)

        correction_by_lcsc = wx.MenuItem(
            right_click_menu, ID_CONTEXT_MENU_ADD_ROT_BY_LCSC, "Add Correction by LCSC"
        )
        right_click_menu.Append(correction_by_lcsc)
        right_click_menu.Bind(wx.EVT_MENU, self.add_correction, correction_by_lcsc)

        apply_part_preferences = wx.MenuItem(
            right_click_menu,
            ID_CONTEXT_MENU_APPLY_PART_PREFERENCES,
            "Apply part preferences",
        )
        right_click_menu.Append(apply_part_preferences)
        right_click_menu.Bind(
            wx.EVT_MENU, self.apply_selected_part_preferences, apply_part_preferences
        )

        save_part_preferences = wx.MenuItem(
            right_click_menu,
            ID_CONTEXT_MENU_SAVE_PART_PREFERENCES,
            "Save part preferences",
        )
        right_click_menu.Append(save_part_preferences)
        right_click_menu.Bind(
            wx.EVT_MENU, self.save_selected_part_preferences, save_part_preferences
        )

        self.footprint_list.PopupMenu(right_click_menu)
        right_click_menu.Destroy()  # destroy to avoid memory leak

    def init_logger(self):
        """Initialize logger to log into textbox."""
        root = logging.getLogger()
        # Clear any existing handlers that might be problematic
        root.handlers.clear()
        root.setLevel(logging.DEBUG)

        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(funcName)s -  %(message)s",
            datefmt="%Y.%m.%d %H:%M:%S",
        )
        # Only add stderr handler if stderr is available
        if sys.stderr is not None:
            self.logging_handler1 = logging.StreamHandler(sys.stderr)
            self.logging_handler1.setLevel(logging.DEBUG)
            self.logging_handler1.setFormatter(formatter)
            root.addHandler(self.logging_handler1)

        self.logging_handler2 = LogBoxHandler(self)
        self.logging_handler2.setLevel(logging.DEBUG)
        self.logging_handler2.setFormatter(formatter)
        root.addHandler(self.logging_handler2)

        self.logger = logging.getLogger(__name__)

    def __del__(self):
        """Cleanup."""
        pass


class LogBoxHandler(logging.StreamHandler):
    """Logging class for the logging textbox at the bottom of the mainwindow."""

    def __init__(self, event_destination):
        logging.StreamHandler.__init__(self)
        self.event_destination = event_destination

    def emit(self, record):
        """Marshal the event over to the main thread."""
        try:
            msg = self.format(record)
            wx.QueueEvent(self.event_destination, LogboxAppendEvent(msg=f"{msg}\n"))
        except Exception:
            self.handleError(record)
