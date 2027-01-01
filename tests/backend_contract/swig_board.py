"""Build a described board in real KiCad and read it through the SWIG backend."""

from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ..native_kicad_support import Editor, add_native_field, set_native_field
from .support import (
    ZONE_MIN_WIDTH,
    Board,
    Part,
    TrackSpec,
    Variants,
    ViaSpec,
    ZoneSpec,
    point_nm,
    uuid_owner,
)

_PAD_LAYOUTS = {
    "smd": ("PAD_ATTRIB_SMD", "SMDMask", False),
    "pth": ("PAD_ATTRIB_PTH", "PTHMask", True),
    "npth": ("PAD_ATTRIB_NPTH", "UnplatedHoleMask", True),
    "conn": ("PAD_ATTRIB_CONN", "ConnSMDMask", False),
}


class _FailingFootprint:
    """A real footprint whose field and variant writes change it and then fail.

    The first write fails after changing the footprint, as a KiCad setter
    can. Later writes and removals, which put the footprint back, work unless
    ``restore`` is false; then they fail without changing anything. KiCad 7
    writes its property map whole, KiCad 8 and later one field at a time.
    """

    def __init__(self, footprint: Any, restore: bool) -> None:
        self._footprint = footprint
        self._restore = restore
        self._failed = False

    def __getattr__(self, name: str) -> Any:
        """Reach every other footprint method."""
        return getattr(self._footprint, name)

    def _write(self, write: Callable[[], None]) -> None:
        """Write, then fail the first time; fail later writes unless restoring."""
        if self._failed and not self._restore:
            raise RuntimeError("KiCad refused to put the footprint back")
        write()
        if not self._failed:
            self._failed = True
            raise RuntimeError("KiCad refused the write")

    def SetField(self, name: str, text: str) -> None:
        """Write the field, then fail the first time."""
        self._write(lambda: self._footprint.SetField(name, text))

    def SetProperties(self, properties: dict[str, str]) -> None:
        """Write KiCad 7's property map, then fail the first time."""
        self._write(lambda: self._footprint.SetProperties(properties))

    def Remove(self, item: Any) -> None:
        """Remove a field, unless putting the footprint back is to fail."""
        if self._failed and not self._restore:
            raise RuntimeError("KiCad refused to put the footprint back")
        self._footprint.Remove(item)

    def SetVariant(self, variant: Any) -> None:
        """Write a design variant's record, then fail the first time."""
        self._write(lambda: self._footprint.SetVariant(variant))

    def DeleteVariant(self, name: str) -> None:
        """Remove a variant's record, unless putting the footprint back is to fail."""
        if self._failed and not self._restore:
            raise RuntimeError("KiCad refused to put the footprint back")
        self._footprint.DeleteVariant(name)


class _Board:
    """The real board, with some footprints, by place, standing in for themselves."""

    def __init__(self, board: Any, footprints: dict[int, Any]) -> None:
        self._board = board
        self.footprints = footprints

    def __getattr__(self, name: str) -> Any:
        """Reach every other board method."""
        return getattr(self._board, name)

    def GetFootprints(self) -> list[Any]:
        """Return the board's footprints, in its order, with the stand-ins."""
        return [
            self.footprints.get(place, footprint)
            for place, footprint in enumerate(self._board.GetFootprints())
        ]


class _Editor(Editor):
    """The pcbnew module, with this board open in its editor.

    ``running`` stands for KiCad's action wrapper being open. Setting
    ``board`` to None closes the board.
    """

    def __init__(self, pcbnew: Any, board: Any) -> None:
        super().__init__(pcbnew, board)
        self.running = False

    def IsActionRunning(self) -> bool:
        """Report whether KiCad's action wrapper is open."""
        return self.running


def _footprint(pcbnew: Any, dialect: Any, board: Any, part: Part) -> Any:
    """Create one footprint the way the PCB editor stores it.

    A repeated name is added after the others, as KiCad's footprint dialog
    adds it, where this KiCad keeps two fields with one name; elsewhere the
    later text replaces the earlier one.
    """
    mm = pcbnew.FromMM
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference(part.reference)
    footprint.SetValue(part.value)
    library, name = part.footprint.split(":", 1)
    footprint.SetFPID(pcbnew.LIB_ID(library, name))
    named = set()
    for name, text in part.fields:
        if name in named and dialect.keeps_repeated_fields:
            add_native_field(pcbnew, footprint, name, text)
        else:
            named.add(name)
            set_native_field(footprint, name, text)
    # Where a KiCad can show no field but Reference and Value, the others
    # are hidden already.
    if dialect.shows_fields:
        for field in footprint.GetFields():
            if field.GetName() in part.hidden:
                field.SetVisible(False)
    if part.side == "bottom":
        footprint.SetLayerAndFlip(pcbnew.B_Cu)
    kinds = {pad.kind for pad in part.pads}
    footprint.SetAttributes(
        (0x01 if "pth" in kinds else 0)
        | (0x02 if "smd" in kinds else 0)
        | (0x04 if part.exclude_from_pos else 0)
        | (0x08 if part.exclude_from_bom else 0)
    )
    if dialect.holds_dnp:
        footprint.SetDNP(part.dnp)
    # A KiCad without design variants builds the footprint's Default alone.
    if dialect.holds_variants:
        for spec in part.records:
            record = footprint.AddVariant(spec.variant)
            for name, text in spec.fields:
                record.SetFieldValue(name, text)
            record.SetDNP(spec.dnp)
            record.SetExcludedFromBOM(spec.exclude_from_bom)
            record.SetExcludedFromPosFiles(spec.exclude_from_pos)
    # FOOTPRINT.Add puts each pad first, so add them last to first.
    for spec in reversed(part.pads):
        attribute, mask, drilled = _PAD_LAYOUTS[spec.kind]
        pad = pcbnew.PAD(footprint)
        pad.SetNumber(spec.number)
        pad.SetAttribute(getattr(pcbnew, attribute))
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        size = pcbnew.VECTOR2I(mm(spec.size[0]), mm(spec.size[1]))
        pad.SetSize(size)
        if drilled:
            pad.SetDrillSize(
                size if spec.kind == "npth" else pcbnew.VECTOR2I(mm(0.8), mm(0.8))
            )
        pad.SetLayerSet(getattr(pcbnew.PAD, mask)())
        # The footprint is still at the origin and unturned, so the board
        # position is the footprint-frame one.
        pad.SetPosition(pcbnew.VECTOR2I(mm(spec.at[0]), mm(spec.at[1])))
        pad.SetOrientation(pcbnew.EDA_ANGLE(spec.angle, pcbnew.DEGREES_T))
        pad.SetPinFunction(spec.pin_function)
        _keep_local(pad)
        footprint.Add(pad)
    if part.courtyard:
        _add_courtyard(pcbnew, footprint, part)
    # Placing the footprint moves and turns what it holds, as the editor does.
    footprint.SetOrientation(pcbnew.EDA_ANGLE(part.angle, pcbnew.DEGREES_T))
    footprint.SetPosition(pcbnew.VECTOR2I(mm(part.at[0]), mm(part.at[1])))
    board.Add(footprint)
    return footprint


def _add_courtyard(pcbnew: Any, footprint: Any, part: Part) -> None:
    """Draw the part's courtyard rectangle on F.CrtYd, in the footprint frame."""
    mm = pcbnew.FromMM
    # KiCad 7 draws a footprint's graphics as FP_SHAPE.
    shape = getattr(pcbnew, "FP_SHAPE", pcbnew.PCB_SHAPE)(footprint)
    shape.SetShape(pcbnew.SHAPE_T_RECT)
    x0, y0, x1, y1 = part.courtyard
    shape.SetStart(pcbnew.VECTOR2I(mm(x0), mm(y0)))
    shape.SetEnd(pcbnew.VECTOR2I(mm(x1), mm(y1)))
    shape.SetLayer(pcbnew.F_CrtYd)
    shape.SetWidth(mm(part.courtyard_stroke))
    _keep_local(shape)
    footprint.Add(shape)
    # A text on the courtyard layer, which bounds no courtyard. KiCad 7 draws a
    # footprint's texts as FP_TEXT.
    text = getattr(pcbnew, "FP_TEXT", pcbnew.PCB_TEXT)(footprint)
    text.SetText("note")
    text.SetLayer(pcbnew.F_CrtYd)
    _keep_local(text)
    footprint.Add(text)


def _keep_local(item: Any) -> None:
    """Record an item's place in its footprint where KiCad keeps it apart.

    KiCad 7 keeps each pad's and shape's footprint-frame position beside its
    board one and redraws from it when the footprint moves; later KiCads work
    the footprint frame out from the board position.
    """
    keep = getattr(item, "SetLocalCoord", None)
    if callable(keep):
        keep()


def kicad_editor(
    modules: SimpleNamespace,
    parts: Sequence[Part],
    request: pytest.FixtureRequest,
    variants: Variants = Variants(),
) -> Any:
    """Create a saved KiCad board holding the parts, open in a stand-in editor.

    It decides how to build the board from the facts of the dialect the
    backend speaks; a KiCad without design variants builds Default alone.
    """
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    dialect = modules.dialects.select(pcbnew)
    filename = str(request.getfixturevalue("tmp_path") / "board.kicad_pcb")
    board = pcbnew.NewBoard(filename)
    board.SetFileName(filename)
    if dialect.holds_variants:
        for name, description in variants.defined:
            board.AddVariant(name)
            board.SetVariantDescription(name, description)
    # BOARD.Add puts each footprint first, so add them last to first.
    built = [_footprint(pcbnew, dialect, board, part) for part in reversed(parts)]
    footprints = built[::-1]
    if dialect.holds_variants:
        board.SetCurrentVariant(variants.current)
    uuids = [str(footprint.m_Uuid.AsString()) for footprint in footprints]
    shared = {
        uuids[index]: uuids[uuid_owner(parts, index)]
        for index in range(len(parts))
        if uuid_owner(parts, index) != index
    }
    if shared:
        # KiCad never gives two footprints one UUID, but a board file can
        # hold them, and opening the file keeps both.
        pcbnew.SaveBoard(filename, board)
        path = Path(filename)
        text = path.read_text(encoding="utf-8")
        for uuid, owner in shared.items():
            text = text.replace(uuid, owner)
        path.write_text(text, encoding="utf-8")
        board = pcbnew.LoadBoard(filename)
    return _Editor(pcbnew, _Board(board, {}))


def _edits_reference(modules: SimpleNamespace, dialect: Any) -> bool:
    """Return whether the dialect lets an edit set Reference; KiCad 7's refuses."""
    try:
        dialect.check_writable(
            modules.api.ComponentEdit("", "", set_fields=(("Reference", "R"),))
        )
    except modules.api.EditRejected:
        return False
    return True


def swig_board(
    modules: SimpleNamespace,
    parts: Sequence[Part],
    request: pytest.FixtureRequest,
    variants: Variants = Variants(),
) -> Board:
    """Read the parts' board in real KiCad through the SWIG backend.

    What this KiCad holds is taken from the backend's dialect.
    """
    editor = kicad_editor(modules, parts, request, variants)
    dialect = modules.dialects.select(editor)
    board = editor.board

    def close() -> None:
        editor.board = None

    def fail_writes(reference: str, restore: bool = True) -> None:
        ((place, footprint),) = (
            (place, fp)
            for place, fp in enumerate(board.GetFootprints())
            if fp.GetReference() == reference
        )
        board.footprints[place] = _FailingFootprint(footprint, restore)

    def footprint(key: str) -> Any:
        footprints = list(board.GetFootprints())
        uuids = (str(fp.m_Uuid.AsString()) for fp in footprints)
        return footprints[modules.api.footprint_keys(uuids).index(key)]

    def delete(key: str) -> None:
        board.Remove(footprint(key))

    def move_first(key: str) -> None:
        moved = footprint(key)
        board.Remove(moved)
        board.Add(moved)

    def set_aux_origin(x: int, y: int) -> None:
        board.GetDesignSettings().SetAuxOrigin(editor.VECTOR2I(x, y))

    def number(layer: str) -> int:
        return next(
            number
            for number in range(editor.PCB_LAYER_ID_COUNT)
            if board.GetStandardLayerName(number) == layer
        )

    def set_layers(copper_count: int, names: dict[str, str]) -> None:
        board.SetCopperLayerCount(copper_count)
        for layer, name in names.items():
            assert board.SetLayerName(number(layer), name)

    def add_zone(spec: ZoneSpec) -> None:
        zone = editor.ZONE(board._board)
        layers = editor.LSET()
        for layer in spec.layers:
            layers.AddLayer(number(layer))
        zone.SetLayerSet(layers)
        zone.SetZoneName(spec.name)
        zone.SetMinThickness(editor.FromMM(ZONE_MIN_WIDTH))
        outline = zone.Outline()
        outline.NewOutline()
        for x, y in spec.outline:
            outline.Append(x, y)
        board.Add(zone)

    def mark_zones() -> None:
        for zone in board.Zones():
            zone.SetNeedRefill(True)

    def add_copper(item: Any, net_name: str, width: float) -> None:
        net = board.FindNet(net_name)
        if net is None:
            net = editor.NETINFO_ITEM(board._board, net_name)
            board.Add(net)
        item.SetNet(net)
        item.SetWidth(editor.FromMM(width))
        board.Add(item)

    def add_track(spec: TrackSpec) -> None:
        kind = editor.PCB_ARC if spec.middle else editor.PCB_TRACK
        track = kind(board._board)
        track.SetLayer(number(spec.layer))
        track.SetStart(editor.VECTOR2I(*point_nm(spec.start)))
        track.SetEnd(editor.VECTOR2I(*point_nm(spec.end)))
        if spec.middle:
            track.SetMid(editor.VECTOR2I(*point_nm(spec.middle)))
        add_copper(track, spec.net, spec.width)

    def add_via(spec: ViaSpec) -> None:
        via = editor.PCB_VIA(board._board)
        via.SetPosition(editor.VECTOR2I(*point_nm(spec.at)))
        add_copper(via, spec.net, spec.size)

    def add_text(content: str, layer: str) -> None:
        text = editor.PCB_TEXT(board._board)
        text.SetText(content)
        text.SetLayer(number(layer))
        board.Add(text)

    def add_net_class(name: str) -> None:
        settings = board.GetDesignSettings().m_NetSettings
        settings.SetNetclass(name, editor.NETCLASS(name))

    def selected() -> list[str]:
        footprints = list(board.GetFootprints())
        uuids = (str(fp.m_Uuid.AsString()) for fp in footprints)
        keys = modules.api.footprint_keys(uuids)
        return [key for key, fp in zip(keys, footprints) if fp.IsSelected()]

    return Board(
        modules.swig.SwigBackend(editor),
        close,
        fail_writes,
        delete,
        move_first,
        set_aux_origin,
        set_layers,
        add_zone,
        mark_zones,
        add_track,
        add_via,
        add_text,
        add_net_class,
        selected,
        holds_variants=dialect.holds_variants,
        builtin_fields=dialect.builtin_fields,
        holds_dnp=dialect.holds_dnp,
        keeps_repeated_fields=dialect.keeps_repeated_fields,
        shows_fields=dialect.shows_fields,
        sorts_fields=dialect.sorts_fields,
        edits_reference=_edits_reference(modules, dialect),
        layer_plots=dialect.layer_plots,
        padstacks=dialect.padstacks,
    )
