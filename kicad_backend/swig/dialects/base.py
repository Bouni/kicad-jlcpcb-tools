"""What the KiCad majors with field objects share: KiCad 8 and later.

A major's module states its own facts and overrides only what its version
does differently. The operations take live SWIG objects, which stay inside
``kicad_backend.swig``.
"""

from contextlib import suppress
from typing import Any

from ... import EditRejected
from ...guards import Check, unguarded
from ...records import ComponentEdit, FieldRecord


class Dialect:
    """One KiCad major's facts, and the operations that differ between majors.

    The facts say what a footprint holds in this major:

    - ``major``: the KiCad major.
    - ``builtin_fields``: the fields every footprint has, in KiCad's order.
    - ``holds_dnp``: whether a footprint has a DNP flag.
    - ``dnp_bit``: the footprint attribute bit that holds it, 0 where there
      is none. KiCad moves it in SetDNP(); its value differs between majors.
    - ``keeps_repeated_fields``: whether a footprint keeps two fields with
      one name.
    - ``shows_fields``: whether a field other than Reference and Value can
      be shown; where one can, KiCad shows a field it adds.
    - ``sorts_fields``: whether a footprint holds the fields after its
      built-in ones sorted by name, rather than in the order they were added.
    - ``footprint_shape_class``: the class name (``GetClass``) a line, arc,
      circle, rectangle or polygon drawn in a footprint reports.
    - ``padstacks``: whether a pad can have a land of its own on each copper
      layer, so that its size and shape are read on a named layer.
    - ``holds_variants``: whether a board has design variants, each giving a
      footprint fields and assembly flags of its own.
    - ``layer_plots``: whether a copy of the board can be made to plot its
      layers. KiCad 7 to 9 have no ``BOARD.SetDesignSettings`` or
      ``FormatBoardToFormatter`` to copy its settings with, and they format
      each item's net as a number, which means nothing in the copy.
    """

    major: int
    builtin_fields: tuple[str, ...]
    holds_dnp: bool
    dnp_bit: int
    keeps_repeated_fields: bool
    shows_fields: bool
    sorts_fields: bool
    footprint_shape_class: str
    padstacks: bool
    holds_variants: bool
    layer_plots: bool

    def fields(self, footprint: Any) -> list[FieldRecord]:
        """Read every field of a footprint in KiCad's order, with its visibility.

        KiCad's footprint dialog accepts a second field with a name the
        footprint already has, and the footprint keeps both until the board
        is reopened; the state built from them resolves the name as
        reopening does.
        """
        return [
            FieldRecord(
                str(field.GetName()), str(field.GetText()), bool(field.IsVisible())
            )
            for field in footprint.GetFields()
        ]

    def is_dnp(self, footprint: Any) -> bool:
        """Read the footprint's DNP flag."""
        return bool(footprint.IsDNP())

    def group_board_item(
        self, pcbnew: Any, group: Any, check: Check = unguarded
    ) -> Any:
        """Return the group an item's GetParentGroup() gave as a BOARD_ITEM.

        KiCad 7 to 9 give a PCB_GROUP, which already is one.
        """
        return group

    def check_writable(self, edit: ComponentEdit) -> None:
        """Refuse what this KiCad cannot store, before anything is written."""
        if edit.variant and not self.holds_variants:
            raise EditRejected(f"KiCad {self.major} has no design variants to edit")
        if not self.holds_dnp and any(name == "dnp" for name, _value in edit.flags):
            raise EditRejected(f"KiCad {self.major} has no DNP flag")

    def write_fields(self, footprint: Any, edit: ComponentEdit) -> None:
        """Set the fields an edit names, and show or hide them.

        A name the footprint repeats is written into every field of that
        name, and none is removed.
        """
        for name, text in edit.set_fields:
            named = [
                field for field in footprint.GetFields() if field.GetName() == name
            ]
            if len(named) > 1:
                for field in named:
                    field.SetText(text)
            else:
                footprint.SetField(name, text)
        shown = dict(edit.field_visibility)
        for field in footprint.GetFields():
            if str(field.GetName()) in shown:
                field.SetVisible(shown[str(field.GetName())])

    def restore_fields(
        self, footprint: Any, held: dict[str, list[tuple[str, bool]]]
    ) -> None:
        """Put back every field as ``held`` lists it, (text, shown) by name in order.

        Each field is put back independently of failures in the others; the
        caller reads the footprint back to see whether restoring worked.
        """
        for name, occurrences in held.items():
            # A setter can change the board and then raise, so the read-back,
            # not the setter, decides whether restoring worked.
            if len(occurrences) == 1:
                with suppress(Exception):
                    footprint.SetField(name, occurrences[0][0])
        # Enumerate only once the text is back: a field the batch added goes.
        # Fields of a repeated name are put back one by one, in order, their
        # text and visibility each attempted whatever the other does.
        seen: dict[str, int] = {}
        for field in list(footprint.GetFields()):
            restore = None
            with suppress(Exception):
                name = str(field.GetName())
                index = seen[name] = seen.get(name, -1) + 1
                occurrences = held.get(name, [])
                if index >= len(occurrences):
                    footprint.Remove(field)
                else:
                    restore = (*occurrences[index], len(occurrences) > 1)
            if restore is None:
                continue
            text, visible, repeated = restore
            if repeated:
                with suppress(Exception):
                    field.SetText(text)
            with suppress(Exception):
                field.SetVisible(visible)
