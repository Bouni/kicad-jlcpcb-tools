"""Implementation of the Datamodel for the parts list with natural sort."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
import logging
from typing import Any, Optional

import wx.dataview as dv

from .bom_estimation.assembly_mode import (
    ComponentProductType,
    classify_component_product_type,
)
from .bom_estimation.pricing import price_sort_key
from .dataview_highlight import (
    decode_highlighted_value,
    encode_highlighted_value,
    expand_footprint,
    expand_value,
)
from .helpers import (
    apply_side_cell_style,
    apply_sign_style,
    loadIconScaled,
    warning_colour,
)
from .jlcfootprint.presentation import BLANK, Sign
from .lcsc import normalize_lcsc
from .natural_sort import natural_sort_key
from .partselector_columns import COLUMN_INDEX, MODEL_COLUMN_TYPES
from .stock_display import format_stock, stock_sort_key

STANDARD_ONLY_TOOLTIP = (
    "Part cannot be assembled in economy mode, standard must be used"
)


@dataclass(frozen=True)
class _AssemblyMetadata:
    """Keep row classification separate from its supplemental lookup state."""

    lcsc: str = ""
    classification: Optional[ComponentProductType] = None  # noqa: UP045
    process: str = ""
    pending: bool = False


class _StockDataModel(dv.PyDataViewModel):
    """Share stock presentation and exact sorting between both native views."""

    def __init__(
        self,
        stock_column: int,
        simplify_stock: bool = True,
        price_column: Optional[int] = None,
    ) -> None:
        super().__init__()
        self.data: list[list[Any]] = []
        self.stock_column = stock_column
        self.price_column = price_column
        self.simplify_stock = bool(simplify_stock)

    def set_simplify_stock(self, enabled: bool) -> None:
        """Repaint stock cells when presentation changes, retaining raw values."""
        if self.simplify_stock == bool(enabled):
            return
        self.simplify_stock = bool(enabled)
        for row in self.data:
            self.ValueChanged(self.ObjectToItem(row), self.stock_column)

    def _stock_value(self, row: list[Any]) -> str:
        """Format raw supply only for display."""
        return format_stock(row[self.stock_column], self.simplify_stock)

    def _nonstock_value(self, item: Any, col: int) -> Any:
        """Return the ordinary value unless a model supplies computed cells."""
        return self.ItemToObject(item)[col]

    def GetValue(self, item: Any, col: int) -> Any:
        """Render stock consistently while allowing model-specific other cells."""
        if col == self.stock_column:
            return self._stock_value(self.ItemToObject(item))
        return self._nonstock_value(item, col)

    natural_sort_key = staticmethod(natural_sort_key)

    def _comparison_value(self, item: Any, column: int) -> Any:
        """Return visible text for ordinary-column sorting."""
        return self.GetValue(item, column)

    def Compare(self, item1: Any, item2: Any, column: int, ascending: bool) -> int:
        """Sort exact stock and price independently of labels, and other text naturally."""
        if column == self.stock_column:
            key1 = stock_sort_key(self.ItemToObject(item1)[column])
            key2 = stock_sort_key(self.ItemToObject(item2)[column])
            order = (key1 > key2) - (key1 < key2)
            return order if ascending else -order
        if self.price_column is not None and column == self.price_column:
            key1 = price_sort_key(self.ItemToObject(item1)[column], ascending)
            key2 = price_sort_key(self.ItemToObject(item2)[column], ascending)
            return (key1 > key2) - (key1 < key2)
        key1 = self.natural_sort_key(self._comparison_value(item1, column))
        key2 = self.natural_sort_key(self._comparison_value(item2, column))
        order = (key1 > key2) - (key1 < key2)
        return order if ascending else -order


class PartListDataModel(_StockDataModel):
    """Datamodel for use with the DataViewCtrl of the mainwindow."""

    # The TRAILING_SPACER_COL is used to ensure that the last visible column
    # (PRICE_COL) doesn't stretch when the control is wider than the total
    # column width. It contains an empty string and is hidden from view, but
    # it allows the PRICE_COL to maintain a consistent width.
    columns = {
        "REF_COL": 0,
        "VALUE_COL": 1,
        "FP_COL": 2,
        "LCSC_COL": 3,
        "TYPE_COL": 4,
        "STOCK_COL": 5,
        "BOM_COL": 6,
        "POS_COL": 7,
        "DNP_COL": 8,
        "ROT_COL": 9,
        "SIDE_COL": 10,
        "PARAMS_COL": 11,
        "ENRICH_COL": 12,
        "PRICE_COL": 13,
        "TRAILING_SPACER_COL": 14,
        "STANDARD_ONLY_COL": 15,
        "JLC_COL": 16,
    }

    def __init__(self, scale_factor: float, simplify_stock: bool = True) -> None:
        super().__init__(
            self.columns["STOCK_COL"],
            simplify_stock,
            price_column=self.columns["PRICE_COL"],
        )
        self.standard_only_refs: set[str] = set()
        self._assembly_metadata: dict[str, _AssemblyMetadata] = {}
        self._order_notes: dict[str, tuple[str, str]] = {}
        self.stock_concern_refs: set[str] = set()
        self._rows_by_key: dict[object, list[Any]] = {}
        # The key of each row's footprint, by the row's identity, as a list has no hash.
        self._keys: dict[int, object] = {}
        self._signs: dict[object, Sign] = {}

        self.populate_icons = [
            loadIconScaled(
                "mdi-check-color.png",
                scale_factor,
            ),
            loadIconScaled(
                "mdi-close-color.png",
                scale_factor,
            ),
        ]
        # Called with the row, its column and the clicked state when the user
        # clicks a BOM or POS checkbox. The cell changes once the board has.
        self.on_inclusion_click: Optional[Callable[[list[Any], int, bool], None]] = None
        self.logger = logging.getLogger(__name__)

    def set_standard_only_refs(self, refs: Iterable[str]) -> None:
        """Retain the estimator's Standard-only references independently of rows."""
        updated_refs = set(refs or ())
        changed_refs = self.standard_only_refs.symmetric_difference(updated_refs)
        self.standard_only_refs = updated_refs
        for row in self.data:
            if str(row[self.columns["REF_COL"]] or "") in changed_refs:
                self.ItemChanged(self.ObjectToItem(row))

    def is_standard_only(self, item: Any) -> bool:
        """Return whether an item's reference belongs to the estimator's set."""
        row = self.ItemToObject(item)
        return bool(
            row and str(row[self.columns["REF_COL"]] or "") in self.standard_only_refs
        )

    def _assembly_metadata_for_row(self, row: list[Any]) -> _AssemblyMetadata:
        """Return metadata only while its LCSC still matches the row assignment."""
        if not row:
            return _AssemblyMetadata()
        lcsc = normalize_lcsc(row[self.columns["LCSC_COL"]])
        reference = str(row[self.columns["REF_COL"]] or "")
        metadata = self._assembly_metadata.get(reference)
        if metadata is not None and metadata.lcsc == lcsc:
            return metadata
        return _AssemblyMetadata(lcsc=lcsc)

    def set_assembly_metadata(
        self, reference: str, part: Mapping[str, object], *, pending: bool = False
    ) -> None:
        """Project merged cached metadata into the row without estimator filtering."""
        if (index := self.find_index(reference)) is None:
            return
        row = self.data[index]
        if self._store_assembly_metadata(row, part, pending=pending):
            # Cocoa interprets ValueChanged's index as a displayed column. Std's
            # retained model index exceeds the displayed count without Enrichment.
            self.ItemChanged(self.ObjectToItem(row))

    def _store_assembly_metadata(
        self, row: list[Any], part: Mapping[str, object], *, pending: bool
    ) -> bool:
        """Record metadata and status for a row, returning whether either changed."""
        reference = row[self.columns["REF_COL"]]
        lcsc = normalize_lcsc(row[self.columns["LCSC_COL"]])
        if "lcsc" in part and normalize_lcsc(part["lcsc"]) != lcsc:
            return False
        metadata = (
            _AssemblyMetadata(
                lcsc=lcsc,
                classification=classify_component_product_type(
                    part.get("component_product_type")
                ),
                process=str(part.get("assembly_process") or "").strip(),
                pending=bool(pending),
            )
            if lcsc
            else _AssemblyMetadata()
        )
        previous = self._assembly_metadata_for_row(row)
        self._assembly_metadata[reference] = metadata
        if not metadata.lcsc:
            status = ""
        elif metadata.pending:
            status = "Pending"
        else:
            status = "Done" if metadata.classification is not None else "Class missing"
        old_status = row[self.columns["ENRICH_COL"]]
        row[self.columns["ENRICH_COL"]] = status
        return metadata != previous or old_status != status

    def get_assembly_tooltip(self, item: Any) -> str:
        """Explain precise classification, assembly process, and lookup status."""
        metadata = self._assembly_metadata_for_row(self.ItemToObject(item))
        if not metadata.lcsc:
            return "No assigned LCSC part."
        classification = {
            ComponentProductType.STANDARD_ONLY: "Standard Only",
            ComponentProductType.ECONOMIC_ONLY: "Economic Only",
            ComponentProductType.ECONOMIC_AND_STANDARD: "Economic and Standard",
        }.get(metadata.classification, "unavailable")
        lines = [f"Assembly classification: {classification}"]
        if metadata.classification == ComponentProductType.STANDARD_ONLY:
            lines.append(STANDARD_ONLY_TOOLTIP)
        lines.append(f"Assembly process: {metadata.process or 'unavailable'}")
        if metadata.pending:
            lines.append("Retrieving assembly information.")
        elif metadata.classification is None or not metadata.process:
            lines.append("Some assembly information is unavailable.")
        note = self._order_notes.get(
            str(self.ItemToObject(item)[self.columns["REF_COL"]] or "")
        )
        if note is not None and note[0] == metadata.lcsc:
            lines.append(note[1])
        return "\n".join(lines)

    def _assembly_indicator(self, row: list[Any]) -> str:
        """Keep known classification visible during supplemental process lookups."""
        metadata = self._assembly_metadata_for_row(row)
        if not metadata.lcsc:
            return ""
        if metadata.classification == ComponentProductType.STANDARD_ONLY:
            return "✓"
        if metadata.classification is not None:
            return "—"
        return "◷" if metadata.pending else "?"

    def _sign(self, row: list[Any]) -> Sign:
        """Return what the footprint check says of a row's part."""
        return self._signs.get(self._keys.get(id(row)), BLANK)

    def get_sign_help(self, item: Any) -> str:
        """Explain a row's JLC sign, "" for a row without one."""
        return self._sign(self.ItemToObject(item)).help

    def set_stock_concern_refs(self, refs: Iterable[str]) -> None:
        """Notify Stock cells whose concern state changed, including cleared marks."""
        updated_refs = set(refs)
        changed_refs = self.stock_concern_refs.symmetric_difference(updated_refs)
        self.stock_concern_refs = updated_refs
        for row in self.data:
            if str(row[self.columns["REF_COL"]] or "") in changed_refs:
                self.ValueChanged(self.ObjectToItem(row), self.columns["STOCK_COL"])

    def GetAttr(self, item: Any, col: int, attr: Any) -> bool:
        """Style concerned Stock cells and the existing TOP/BOT Side labels."""
        if col == self.columns["STOCK_COL"]:
            row = self.ItemToObject(item)
            if (
                row
                and str(row[self.columns["REF_COL"]] or "") in self.stock_concern_refs
            ):
                # Cocoa retains custom cell backgrounds after their attributes
                # clear. Foreground-only concern preserves native row striping.
                attr.SetColour(warning_colour())
                attr.SetBold(True)
                return True
            return False
        if col == self.columns["SIDE_COL"]:
            row = self.ItemToObject(item)
            if not row:
                return False
            return apply_side_cell_style(row[col], attr)
        if col == self.columns["JLC_COL"]:
            return apply_sign_style(self._sign(self.ItemToObject(item)).tone, attr)
        return False

    def GetColumnCount(self):
        """Get number of columns."""
        return len(self.columns)

    def GetColumnType(self, col: int) -> str:
        """Get type of each column."""
        columntypes = (
            "string",
            "string",
            "string",
            "string",
            "string",
            "string",
            "bool",
            "bool",
            "wxDataViewIconText",
            "string",
            "string",
            "string",
            "string",
            "string",
            "string",
            "string",
            "string",
        )
        return columntypes[col]

    def HasValue(self, item: Any, col: int) -> bool:
        """Show assembly state for assigned rows while unassigned cells stay blank."""
        if col == self.columns["STANDARD_ONLY_COL"]:
            return bool(self._assembly_indicator(self.ItemToObject(item)))
        if col == self.columns["JLC_COL"]:
            return bool(self._sign(self.ItemToObject(item)).glyph)
        return super().HasValue(item, col)

    def GetChildren(self, parent, children):
        """Get child items of a parent."""
        if not parent:
            for row in self.data:
                children.append(self.ObjectToItem(row))
            return len(self.data)
        return 0

    def IsContainer(self, item):
        """Check if tem is a container."""
        return not item

    def GetParent(self, item):
        """Get parent item."""
        return dv.NullDataViewItem

    def _stock_value(self, row: list[Any]) -> str:
        """Give assigned unknown availability a visible concern target."""
        value = super()._stock_value(row)
        if not value.strip():
            return "?" if str(row[self.columns["LCSC_COL"]] or "").strip() else ""
        return value

    def _nonstock_value(self, item: Any, col: int) -> Any:
        """Keep main-table computed indicators and native icon values."""
        row = self.ItemToObject(item)
        if col == self.columns["STANDARD_ONLY_COL"]:
            return self._assembly_indicator(row)
        if col == self.columns["DNP_COL"]:
            return dv.DataViewIconText("", row[col])
        if col == self.columns["JLC_COL"]:
            return self._sign(row).glyph
        return row[col]

    def _encode_params_value(
        self,
        reference: str,
        value: str,
        footprint: str,
        params: str,
    ) -> str:
        """Store params display text together with row-specific highlight terms."""
        value_terms = expand_value(reference, value)
        footprint_terms = expand_footprint(reference, footprint)
        return encode_highlighted_value(
            params,
            [*value_terms, *footprint_terms],
        )

    @staticmethod
    def _decode_params_value(value: str) -> str:
        """Return only the visible params text from an encoded params cell value."""
        return decode_highlighted_value(value)[0]

    def SetValue(self, value, item, col):
        """Set value of an item."""
        row = self.ItemToObject(item)
        if col in (self.columns["BOM_COL"], self.columns["POS_COL"]):
            if self.on_inclusion_click is not None:
                self.on_inclusion_click(row, col, bool(value))
            return False
        if col in [
            self.columns["DNP_COL"],
            self.columns["SIDE_COL"],
            self.columns["STANDARD_ONLY_COL"],
            self.columns["JLC_COL"],
        ]:
            return False
        row[col] = value
        return True

    def _comparison_value(self, item: Any, column: int) -> Any:
        """Ignore hidden Params highlight metadata when comparing visible text."""
        value = super()._comparison_value(item, column)
        if column == self.columns["PARAMS_COL"]:
            return self._decode_params_value(value)
        if column in (self.columns["BOM_COL"], self.columns["POS_COL"]):
            return str(int(value))
        if column == self.columns["DNP_COL"]:
            populated, _not_populated = self.populate_icons
            return str(int(self.ItemToObject(item)[column] is populated))
        if column == self.columns["JLC_COL"]:
            return str(self._sign(self.ItemToObject(item)).rank)
        return value

    def find_index(self, ref):
        """Get the index of a part within the data list by its reference."""
        try:
            return self.data.index([x for x in self.data if x[0] == ref].pop())
        except (ValueError, IndexError):
            return None

    def get_populate_icon(self, is_dnp: int) -> Any:
        """Get the icon showing whether a part is populated."""
        return self.populate_icons[int(is_dnp)]

    @staticmethod
    def get_side_label(side: str) -> str:
        """Get the display label for a layer number."""
        return "TOP" if side == "0" else "BOT"

    def _prepare_entry(self, data: list) -> list:
        """Fill the display columns of a raw board row in place."""
        if len(data) <= self.columns["PRICE_COL"]:
            data.append("")
        if len(data) <= self.columns["TRAILING_SPACER_COL"]:
            data.append("")
        else:
            data[self.columns["TRAILING_SPACER_COL"]] = ""

        for column in (self.columns["BOM_COL"], self.columns["POS_COL"]):
            data[column] = not int(data[column])
        data[self.columns["DNP_COL"]] = self.get_populate_icon(
            data[self.columns["DNP_COL"]]
        )
        data[self.columns["SIDE_COL"]] = self.get_side_label(
            data[self.columns["SIDE_COL"]]
        )
        data[self.columns["PARAMS_COL"]] = self._encode_params_value(
            reference=str(data[self.columns["REF_COL"]] or ""),
            value=str(data[self.columns["VALUE_COL"]] or ""),
            footprint=str(data[self.columns["FP_COL"]] or ""),
            params=str(data[self.columns["PARAMS_COL"]] or ""),
        )
        return data

    def AddEntry(self, data: list):
        """Add a new entry to the data model."""
        self.data.append(self._prepare_entry(data))
        self.ItemAdded(dv.NullDataViewItem, self.ObjectToItem(data))

    def ReplaceAll(
        self,
        entries: Iterable[tuple[list, Mapping[str, object], bool]],
        signs: Optional[Mapping[str, Sign]] = None,  # noqa: UP045
    ) -> None:
        """Replace every row, with its store part and pending flag, in one reset.

        ``signs`` holds the footprint check's signs by the footprints' keys, for
        the rows that have one.

        wxOSX reloads and re-sorts the whole list on every ItemAdded, which
        makes a row-by-row fill quadratic; one Cleared() reloads it once.

        Cleared() also scrolls a wxOSX list back to its first row. So when the
        new rows have the same references in the same order as the rows shown,
        which is what refreshing an unchanged board gives, each row is
        rewritten in place instead. Only the rows whose cells or styling
        changed are repainted, and the list stays where the user left it.
        """
        entries = list(entries)
        signs = signs or {}
        reference = self.columns["REF_COL"]
        if self.data and [data[reference] for data, _, _ in entries] == [
            row[reference] for row in self.data
        ]:
            self._rewrite_rows(entries, signs)
            return
        self.data.clear()
        self._reset_row_state()
        self._signs = dict(signs)
        for data, part, pending in entries:
            row = self._prepare_entry(data)
            self.data.append(row)
            self._store_part(row, part, pending=pending)
        self.Cleared()

    def _rewrite_rows(
        self,
        entries: list[tuple[list, Mapping[str, object], bool]],
        signs: Mapping[str, Sign],
    ) -> None:
        """Leave the model as a reset would, reusing each row and its item.

        A row is repainted when one of its cells, its JLC sign or its assembly
        metadata changed, or the reset drops a Standard-only or stock-concern
        mark it had. The estimator and stock check set those marks again
        afterwards, and repaint the rows they mark.
        """
        before = [
            (list(row), self._assembly_metadata_for_row(row), self._sign(row))
            for row in self.data
        ]
        marked = self._reset_row_state()
        self._signs = dict(signs)
        changed = []
        for row, (data, part, pending), (cells, metadata, sign) in zip(
            self.data, entries, before
        ):
            row[:] = self._prepare_entry(data)
            self._store_part(row, part, pending=pending)
            if (
                row != cells
                or self._assembly_metadata_for_row(row) != metadata
                or self._sign(row) != sign
                or str(row[self.columns["REF_COL"]] or "") in marked
            ):
                changed.append(row)
        for row in changed:
            self.ItemChanged(self.ObjectToItem(row))

    def _store_part(
        self, row: list[Any], part: Mapping[str, object], *, pending: bool
    ) -> None:
        """Remember which footprint a row shows, and the metadata of its part."""
        self._rows_by_key[part["key"]] = row
        self._keys[id(row)] = part["key"]
        self._store_assembly_metadata(row, part, pending=pending)

    def _reset_row_state(self) -> set[str]:
        """Forget every row's key, metadata and marks, returning the marked references."""
        marked = self.standard_only_refs | self.stock_concern_refs
        self._rows_by_key.clear()
        self._keys.clear()
        self.standard_only_refs.clear()
        self._assembly_metadata.clear()
        self._order_notes.clear()
        self.stock_concern_refs.clear()
        return marked

    def RemoveAll(self) -> None:
        """Remove all entries from the data model."""
        self.ReplaceAll(())

    def get_all(self):
        """Get tall items."""
        return self.data

    def get_key(self, item: Any) -> str:
        """Return the key of an item's footprint, which no other row has."""
        return str(self._keys.get(id(self.ItemToObject(item)), ""))

    def get_reference(self, item):
        """Get the reference of an item."""
        return self.ItemToObject(item)[self.columns["REF_COL"]]

    def get_value(self, item):
        """Get the value of an item."""
        return self.ItemToObject(item)[self.columns["VALUE_COL"]]

    def get_lcsc(self, item):
        """Get the lcsc of an item."""
        return self.ItemToObject(item)[self.columns["LCSC_COL"]]

    def get_footprint(self, item):
        """Get the footprint of an item."""
        return self.ItemToObject(item)[self.columns["FP_COL"]]

    def select_alike(self, item):
        """Select all items that have the same value and footprint."""
        obj = self.ItemToObject(item)
        alike = []
        for data in self.data:
            if data[1:3] == obj[1:3]:
                alike.append(self.ObjectToItem(data))
        return alike

    def set_lcsc(
        self, key: str, lcsc: str, type: str, stock: object, params: str
    ) -> None:
        """Set the LCSC number, type and stock in the row of the footprint with this key."""
        if (item := self._rows_by_key.get(key)) is None:
            return
        ref = str(item[self.columns["REF_COL"]] or "")
        item[self.columns["LCSC_COL"]] = lcsc
        item[self.columns["TYPE_COL"]] = type
        item[self.columns["STOCK_COL"]] = stock
        item[self.columns["PARAMS_COL"]] = self._encode_params_value(
            reference=str(item[self.columns["REF_COL"]] or ""),
            value=str(item[self.columns["VALUE_COL"]] or ""),
            footprint=str(item[self.columns["FP_COL"]] or ""),
            params=str(params or ""),
        )
        item[self.columns["ENRICH_COL"]] = ""
        item[self.columns["PRICE_COL"]] = ""
        self.standard_only_refs.discard(ref)
        self._assembly_metadata.pop(ref, None)
        self._order_notes.pop(ref, None)
        self.ItemChanged(self.ObjectToItem(item))

    def set_catalog_details(
        self, lcsc: str, part_type: str, stock: object, params: str
    ) -> None:
        """Refresh catalog-owned fields without resetting board or estimator state."""
        target = normalize_lcsc(lcsc)
        if not target:
            return
        for row in self.data:
            if normalize_lcsc(row[self.columns["LCSC_COL"]]) != target:
                continue
            row[self.columns["TYPE_COL"]] = part_type
            row[self.columns["STOCK_COL"]] = stock
            row[self.columns["PARAMS_COL"]] = self._encode_params_value(
                reference=str(row[self.columns["REF_COL"]] or ""),
                value=str(row[self.columns["VALUE_COL"]] or ""),
                footprint=str(row[self.columns["FP_COL"]] or ""),
                params=params,
            )
            self.ItemChanged(self.ObjectToItem(row))

    def set_correction(self, key: str, correction: str, sign: Sign = BLANK) -> None:
        """Show what now turns the footprint with this key, and its sign, in its own row only.

        Footprints that share a reference each have a row, and JLC's data can
        turn them differently.
        """
        if (row := self._rows_by_key.get(key)) is None:
            return
        row[self.columns["ROT_COL"]] = correction
        self._signs[key] = sign
        # As for Std, Cocoa could take the JLC column's index for a displayed one.
        self.ItemChanged(self.ObjectToItem(row))

    def set_bom_price(self, ref, price_label):
        """Set BOM price text for a given part reference."""
        if (index := self.find_index(ref)) is None:
            return
        item = self.data[index]
        item[self.columns["PRICE_COL"]] = price_label
        self.ItemChanged(self.ObjectToItem(item))

    def set_order_note(self, reference: str, lcsc: str, note: str) -> None:
        """Keep the JLC order line for a row; an empty note clears it."""
        if note:
            self._order_notes[reference] = (normalize_lcsc(lcsc), note)
        else:
            self._order_notes.pop(reference, None)

    def set_enrichment_status(self, ref: str, status: str) -> None:
        """Retain hidden status text and update loading without erasing metadata."""
        if (index := self.find_index(ref)) is None:
            return
        item = self.data[index]
        item[self.columns["ENRICH_COL"]] = status
        metadata = self._assembly_metadata_for_row(item)
        self._assembly_metadata[ref] = replace(
            metadata, pending=bool(metadata.lcsc) and status == "Pending"
        )
        self.ItemChanged(self.ObjectToItem(item))

    def remove_lcsc_number(self, item: Any) -> None:
        """Remove the LCSC number of an item."""
        obj = self.ItemToObject(item)
        self.standard_only_refs.discard(str(obj[self.columns["REF_COL"]] or ""))
        self._assembly_metadata.pop(str(obj[self.columns["REF_COL"]] or ""), None)
        self._order_notes.pop(str(obj[self.columns["REF_COL"]] or ""), None)
        obj[self.columns["LCSC_COL"]] = ""
        obj[self.columns["TYPE_COL"]] = ""
        obj[self.columns["STOCK_COL"]] = ""
        obj[self.columns["PARAMS_COL"]] = ""
        obj[self.columns["ENRICH_COL"]] = ""
        obj[self.columns["PRICE_COL"]] = ""
        self.ItemChanged(self.ObjectToItem(obj))

    def set_bom_pos(
        self, item: Any, *, exclude_from_bom: bool, exclude_from_pos: bool
    ) -> None:
        """Show an item's BOM and position exclusions as the board holds them."""
        obj = self.ItemToObject(item)
        obj[self.columns["BOM_COL"]] = not exclude_from_bom
        obj[self.columns["POS_COL"]] = not exclude_from_pos
        self.ItemChanged(self.ObjectToItem(obj))


class PartSelectorDataModel(_StockDataModel):
    """Datamodel for use with the DataViewCtrl of the partselector modal window."""

    def __init__(self, simplify_stock: bool = True) -> None:
        self.columns = dict(COLUMN_INDEX)
        super().__init__(
            self.columns["stock"],
            simplify_stock,
            price_column=self.columns["price"],
        )

        self.logger = logging.getLogger(__name__)

    def GetColumnCount(self):
        """Get number of columns."""
        return len(self.columns)

    def GetColumnType(self, col):
        """Get type of each column."""
        return MODEL_COLUMN_TYPES[col]

    def GetChildren(self, parent, children):
        """Get child items of a parent."""
        if not parent:
            for row in self.data:
                children.append(self.ObjectToItem(row))
            return len(self.data)
        return 0

    def IsContainer(self, item):
        """Check if tem is a container."""
        return not item

    def GetParent(self, item):
        """Get parent item."""
        return dv.NullDataViewItem

    def SetValue(self, value, item, col):
        """Set value of an item."""
        row = self.ItemToObject(item)
        row[col] = value
        return True

    def find_index(self, ref):
        """Get the index of a part within the data list by its reference."""
        try:
            return self.data.index([x for x in self.data if x[0] == ref].pop())
        except (ValueError, IndexError):
            return None

    def AddEntry(self, data: list):
        """Add a new entry to the data model."""
        self.data.append(data)
        self.ItemAdded(dv.NullDataViewItem, self.ObjectToItem(data))

    def ReplaceAll(self, rows: Iterable[list]) -> None:
        """Replace every row in one reset rather than an ItemAdded per row."""
        self.data[:] = rows
        self.Cleared()

    def RemoveAll(self):
        """Remove all entries from the data model."""
        self.ReplaceAll(())

    def get_all(self):
        """Get tall items."""
        return self.data

    def get_lcsc(self, item):
        """Get the reference of an item."""
        return self.ItemToObject(item)[self.columns["lcsc"]]

    def get_type(self, item):
        """Get the reference of an item."""
        return self.ItemToObject(item)[self.columns["type"]]

    def get_stock(self, item):
        """Get the reference of an item."""
        return self.ItemToObject(item)[self.columns["stock"]]
