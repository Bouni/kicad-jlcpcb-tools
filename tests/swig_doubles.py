"""Stateful stand-ins for the KiCad SWIG objects the board backend reads.

They answer every call ``kicad_backend.swig`` makes, so tests that still
edit footprints through SWIG-shaped objects can read them through the real
SWIG backend.
"""

from collections.abc import Iterable, Mapping
from types import SimpleNamespace
from typing import Any, Optional
from uuid import NAMESPACE_URL, uuid5

# PAD_ATTRIB values: PTH=0, SMD=1, CONN=2, NPTH=3.
PAD_ATTRIBUTES = {"pth": 0, "smd": 1, "conn": 2, "npth": 3}
# PAD_SHAPE values.
PAD_SHAPES = {
    "circle": 0,
    "rect": 1,
    "oval": 2,
    "trapezoid": 3,
    "roundrect": 4,
    "chamfered_rect": 5,
    "custom": 6,
}
# Two layer IDs standing for the courtyards, with KiCad's own names for them.
LAYER_NAMES = {29: "B.Courtyard", 31: "F.Courtyard", 0: "F.Cu", 2: "B.Cu"}
F_COURTYARD = 31


def point(x: int, y: int) -> SimpleNamespace:
    """Return a VECTOR2I."""
    return SimpleNamespace(x=x, y=y)


def box(left: int, top: int, right: int, bottom: int) -> SimpleNamespace:
    """Return a BOX2I."""
    return SimpleNamespace(
        GetLeft=lambda: left,
        GetTop=lambda: top,
        GetRight=lambda: right,
        GetBottom=lambda: bottom,
    )


class Field:
    """A footprint field with text and visibility."""

    def __init__(self, name: str, text: str, visible: bool = True) -> None:
        self.name, self.text, self.visible = name, text, visible

    def GetName(self) -> str:
        """Return the field name."""
        return self.name

    def GetText(self) -> str:
        """Return the field text."""
        return self.text

    def SetText(self, text: str) -> None:
        """Change the field text."""
        self.text = text

    def IsVisible(self) -> bool:
        """Return whether the field is shown."""
        return self.visible

    def SetVisible(self, visible: bool) -> None:
        """Show or hide the field."""
        self.visible = visible


class Pad:
    """A pad by number and kind, where it is on the board, its size, shape and pin.

    ``lands`` gives a padstack's size and shape by copper layer ID. A read with
    no layer, or on a layer ``lands`` does not hold, gives the pad's own
    ``size`` and ``shape``.
    """

    def __init__(
        self,
        number: str = "1",
        kind: str = "smd",
        *,
        position: tuple[int, int] = (0, 0),
        size: tuple[int, int] = (1_000_000, 1_000_000),
        orientation: float = 0.0,
        shape: str = "rect",
        pin_function: str = "",
        on_copper: bool = True,
        lands: Optional[Mapping[int, tuple[tuple[int, int], str]]] = None,  # noqa: UP045
    ) -> None:
        self.number, self.kind = number, kind
        self.position, self.size, self.orientation = position, size, orientation
        self.shape, self.pin_function, self.on_copper = shape, pin_function, on_copper
        self.lands = dict(lands or {})

    def GetAttribute(self) -> int:
        """Return KiCad's PAD_ATTRIB value."""
        return PAD_ATTRIBUTES[self.kind]

    def HasHole(self) -> bool:
        """Return whether the pad is drilled."""
        return self.kind in {"pth", "npth"}

    def GetNumber(self) -> str:
        """Return the pad number."""
        return self.number

    def GetPosition(self) -> SimpleNamespace:
        """Return the pad's centre on the board."""
        return point(*self.position)

    def _land(self, layer: int = -1) -> tuple[tuple[int, int], str]:
        """Return the size and shape on a copper layer."""
        return self.lands.get(layer, (self.size, self.shape))

    def GetSize(self, *layer: int) -> SimpleNamespace:
        """Return the pad's width and height, on the copper layer given."""
        return point(*self._land(*layer)[0])

    def GetOrientation(self) -> SimpleNamespace:
        """Return the pad's angle on the board."""
        return SimpleNamespace(AsDegrees=lambda: self.orientation)

    def GetShape(self, *layer: int) -> int:
        """Return KiCad's PAD_SHAPE value, on the copper layer given."""
        return PAD_SHAPES[self._land(*layer)[1]]

    def GetBoundingBox(self) -> SimpleNamespace:
        """Return the box around the pad, taken as unturned."""
        (x, y), (width, height) = self.position, self.size
        left, top = x - width // 2, y - height // 2
        return box(left, top, left + width, top + height)

    def GetPinFunction(self) -> str:
        """Return the schematic pin's name."""
        return self.pin_function

    def IsOnCopperLayer(self) -> bool:
        """Return whether the pad has copper."""
        return self.on_copper


class Text:
    """A text on a layer: a graphic item with no stroke width."""

    def __init__(self, layer: int = F_COURTYARD) -> None:
        self.layer = layer

    def GetLayer(self) -> int:
        """Return the layer ID."""
        return self.layer

    def GetClass(self) -> str:
        """Return KiCad's class name for a footprint text."""
        return "PCB_TEXT"


class Shape:
    """A drawn shape on a layer: its box on the board, stroke included, and stroke width."""

    def __init__(
        self,
        box: tuple[int, int, int, int],
        *,
        width: int = 50_000,
        layer: int = F_COURTYARD,
        kicad_class: str = "PCB_SHAPE",
    ) -> None:
        self.box, self.width, self.layer = box, width, layer
        self.kicad_class = kicad_class

    def GetLayer(self) -> int:
        """Return the layer ID."""
        return self.layer

    def GetClass(self) -> str:
        """Return KiCad's class name for a drawn shape (KiCad 7's is MGRAPHIC)."""
        return self.kicad_class

    def GetWidth(self) -> int:
        """Return the stroke width."""
        return self.width

    def GetBoundingBox(self) -> SimpleNamespace:
        """Return the box, stroke included."""
        return box(*self.box)


class BoardItem:
    """A graphic as a drawings container gives it by index: the base item, until cast."""

    def __init__(self, item: Any, casts: list[Any]) -> None:
        self._item, self._casts = item, casts

    def GetLayer(self) -> int:
        """Return the layer ID, which the base item answers."""
        return self._item.GetLayer()

    def Cast(self) -> Any:
        """Return the item as its own class, recording the cast."""
        self._casts.append(self._item)
        return self._item


class Drawings:
    """A footprint's drawings container, read by index; ``casts`` records each item cast."""

    def __init__(self, items: Iterable[Any]) -> None:
        self._items = list(items)
        self.casts: list[Any] = []

    def __len__(self) -> int:
        """Return how many items it holds."""
        return len(self._items)

    def __getitem__(self, index: int) -> BoardItem:
        """Return one item, as its base item."""
        return BoardItem(self._items[index], self.casts)


def _kicad_case(name: str) -> str:
    """Fold a variant name as KiCad compares two: each character lowered alone."""
    return "".join(character.lower() for character in name)


class Variant:
    """A footprint's record for one design variant, as KiCad 10 keeps it."""

    def __init__(
        self,
        fields: Optional[Mapping[str, str]] = None,  # noqa: UP045
        *,
        name: str = "",
        dnp: bool = False,
        exclude_from_bom: bool = False,
        exclude_from_pos: bool = False,
    ) -> None:
        self.name = name
        self.fields = dict(fields or {})
        self.dnp, self.exclude_from_bom = dnp, exclude_from_bom
        self.exclude_from_pos = exclude_from_pos

    def GetName(self) -> str:
        """Return the variant's name."""
        return self.name

    def GetFields(self) -> dict[str, str]:
        """Return the overridden fields' texts by name, in name order as KiCad keeps them."""
        return dict(sorted(self.fields.items()))

    def SetFieldValue(self, name: str, text: str) -> None:
        """Give a field the variant's own text."""
        self.fields[name] = text

    def GetDNP(self) -> bool:
        """Return the variant's own DNP flag."""
        return self.dnp

    def SetDNP(self, value: bool) -> None:
        """Set the variant's own DNP flag."""
        self.dnp = bool(value)

    def GetExcludedFromBOM(self) -> bool:
        """Return the variant's own BOM exclusion."""
        return self.exclude_from_bom

    def SetExcludedFromBOM(self, value: bool) -> None:
        """Set the variant's own BOM exclusion."""
        self.exclude_from_bom = bool(value)

    def GetExcludedFromPosFiles(self) -> bool:
        """Return the variant's own position-file exclusion."""
        return self.exclude_from_pos

    def SetExcludedFromPosFiles(self, value: bool) -> None:
        """Set the variant's own position-file exclusion."""
        self.exclude_from_pos = bool(value)

    def copy(self) -> "Variant":
        """Return a copy, as KiCad copies a record into a footprint."""
        return Variant(
            self.fields,
            name=self.name,
            dnp=self.dnp,
            exclude_from_bom=self.exclude_from_bom,
            exclude_from_pos=self.exclude_from_pos,
        )


class Footprint:
    """A footprint with live fields, attribute bits, placement, pads and variants.

    ``variants`` holds its record for each design variant that changes it.
    DNP is the attribute bit ``dnp_bit``, KiCad 10's unless given.
    """

    def __init__(
        self,
        reference: str = "R1",
        *,
        value: str = "10k",
        footprint: str = "Lib:R_0603",
        fields: Optional[Mapping[str, str]] = None,  # noqa: UP045
        attributes: int = 0,
        dnp: bool = False,
        flipped: bool = False,
        position: tuple[int, int] = (0, 0),
        orientation: float = 0.0,
        pads: Iterable[Pad] = (),
        shapes: Iterable[Shape] = (),
        uuid: Optional[str] = None,  # noqa: UP045
        path: str = "",
        variants: Optional[Mapping[str, Variant]] = None,  # noqa: UP045
        dnp_bit: int = 0x40,
    ) -> None:
        self.reference, self.value, self.footprint = reference, value, footprint
        self.variants = dict(variants or {})
        self.fields = {name: Field(name, text) for name, text in (fields or {}).items()}
        self.dnp_bit = dnp_bit
        self.attributes = attributes | (dnp_bit if dnp else 0)
        self.flipped = flipped
        self.position, self.orientation = position, orientation
        self.pads = list(pads)
        self.shapes = list(shapes)
        self.uuid = uuid or str(uuid5(NAMESPACE_URL, f"swig-double:{reference}"))
        self.path = path
        self.modified = False
        self.selected = False
        self.descriptions = {"Datasheet": "", "Description": ""}
        self.m_Uuid = SimpleNamespace(AsString=lambda: self.uuid)

    def GetReference(self) -> str:
        """Return the reference."""
        return self.reference

    def GetValue(self) -> str:
        """Return the Value field's text."""
        return self.value

    def GetFPID(self) -> SimpleNamespace:
        """Return the library identifier."""
        return SimpleNamespace(GetLibItemName=lambda: self.footprint.split(":", 1)[-1])

    def GetFPIDAsString(self) -> str:
        """Return the library identifier as "Lib:Name"."""
        return self.footprint

    def GetFields(self) -> list[Field]:
        """Return Reference, Value, Datasheet, Description, then the user fields."""
        return [
            Field("Reference", self.reference),
            Field("Value", self.value),
            *(Field(name, text, False) for name, text in self.descriptions.items()),
            *self.fields.values(),
        ]

    def SetField(self, name: str, text: str) -> None:
        """Change a field, adding a user field when the name is new."""
        if name == "Reference":
            self.reference = text
        elif name == "Value":
            self.value = text
        elif name in self.descriptions:
            self.descriptions[name] = text
        else:
            self.fields.setdefault(name, Field(name, "")).text = text

    def RemoveField(self, name: str) -> None:
        """Remove a user field."""
        self.fields.pop(name, None)

    def Remove(self, field: Field) -> None:
        """Remove a user field object, as KiCad 8 and later do."""
        if self.fields.get(field.name) is field:
            del self.fields[field.name]

    def GetAttributes(self) -> int:
        """Return the attribute bits."""
        return self.attributes

    def SetAttributes(self, attributes: int) -> None:
        """Replace the attribute bits."""
        self.attributes = attributes

    def IsDNP(self) -> bool:
        """Return the DNP flag, which is an attribute bit."""
        return bool(self.attributes & self.dnp_bit)

    def SetDNP(self, value: bool) -> None:
        """Set or clear the DNP attribute bit."""
        if value:
            self.attributes |= self.dnp_bit
        else:
            self.attributes &= ~self.dnp_bit

    def IsFlipped(self) -> bool:
        """Return whether the footprint is on the bottom."""
        return self.flipped

    def GetLayer(self) -> int:
        """Return F.Cu or B.Cu."""
        return 2 if self.flipped else 0

    def GetPosition(self) -> SimpleNamespace:
        """Return the anchor position."""
        return point(*self.position)

    def GetOrientation(self) -> SimpleNamespace:
        """Return the rotation."""
        return SimpleNamespace(AsDegrees=lambda: self.orientation)

    def GetPath(self) -> SimpleNamespace:
        """Return the symbol path."""
        return SimpleNamespace(AsString=lambda: self.path)

    def Pads(self) -> list[Pad]:
        """Return the pads."""
        return list(self.pads)

    def GraphicalItems(self) -> Drawings:
        """Return the drawn shapes in a drawings container."""
        return Drawings(self.shapes)

    def IsSelected(self) -> bool:
        """Return whether the footprint is selected."""
        return self.selected

    def SetSelected(self) -> None:
        """Select the footprint."""
        self.selected = True

    def ClearSelected(self) -> None:
        """Deselect the footprint."""
        self.selected = False

    def SetModified(self) -> None:
        """Record an edit."""
        self.modified = True

    def GetVariant(self, name: str) -> Optional[Variant]:  # noqa: UP045
        """Return the footprint's record for a design variant, None without one.

        KiCad finds a record whatever the case of the name.
        """
        return self.variants.get(self._held_name(name))

    def _held_name(self, name: str) -> str:
        """Return the name the record for ``name`` is kept under, ignoring case."""
        wanted = _kicad_case(name)
        return next(
            (held for held in self.variants if _kicad_case(held) == wanted), name
        )

    def SetVariant(self, variant: Variant) -> None:
        """Replace the footprint's record for the variant with a copy of ``variant``.

        A record the footprint holds under another case of the name keeps
        that name, as in KiCad.
        """
        self.variants[self._held_name(variant.GetName())] = variant.copy()

    def DeleteVariant(self, name: str) -> None:
        """Remove the footprint's record for a design variant; one it lacks is no error."""
        self.variants.pop(self._held_name(name), None)

    def GetFieldValueForVariant(self, name: str, field: str) -> str:
        """Return a field's text in a variant: the variant's own, else the footprint's."""
        record = self.GetVariant(name)
        if record is not None and field in record.fields:
            return record.fields[field]
        held = [f for f in self.GetFields() if f.GetName() == field]
        return held[0].GetText() if held else ""

    def GetDNPForVariant(self, name: str) -> bool:
        """Return DNP in a variant: its record's, else the footprint's."""
        record = self.GetVariant(name)
        return record.dnp if record is not None else self.IsDNP()

    def GetExcludedFromBOMForVariant(self, name: str) -> bool:
        """Return the BOM exclusion in a variant: its record's, else the footprint's."""
        record = self.GetVariant(name)
        return (
            record.exclude_from_bom if record is not None else bool(self.attributes & 8)
        )

    def GetExcludedFromPosFilesForVariant(self, name: str) -> bool:
        """Return the position-file exclusion in a variant, as for the BOM."""
        record = self.GetVariant(name)
        return (
            record.exclude_from_pos if record is not None else bool(self.attributes & 4)
        )


class Board:
    """A saved board holding footprints in order.

    ``variants`` lists KiCad 10's names for its variants: its label for
    Default first, then each design variant. ``descriptions`` holds the
    variants' descriptions by name, and ``current_variant`` the editor's
    current one.
    """

    def __init__(
        self,
        footprints: Iterable[Footprint] = (),
        *,
        filename: str = "/project/board.kicad_pcb",
        variants: Iterable[str] = ("Default",),
        descriptions: Optional[Mapping[str, str]] = None,  # noqa: UP045
        current_variant: str = "",
    ) -> None:
        self.footprints = list(footprints)
        self.filename = filename
        self.uuid = "board-uuid"
        self.m_Uuid = SimpleNamespace(AsString=lambda: self.uuid)
        self.variants = list(variants)
        self.descriptions = dict(descriptions or {})
        self.current_variant = current_variant
        self.aux_origin = (0, 0)

    def GetProject(self) -> Any:
        """Return no project, as for a board opened without one."""
        return None

    def GetDesignSettings(self) -> SimpleNamespace:
        """Return the board's settings, which hold its drill and place file origin."""
        return SimpleNamespace(GetAuxOrigin=lambda: point(*self.aux_origin))

    def GetFileName(self) -> str:
        """Return the board file."""
        return self.filename

    def GetVariantNamesForUI(self) -> list[str]:
        """Return Default's label, then each design variant's name."""
        return list(self.variants)

    def HasVariant(self, name: str) -> bool:
        """Return whether the board has this design variant, whatever its case.

        Default is none.
        """
        return _kicad_case(name) in {_kicad_case(held) for held in self.variants[1:]}

    def GetVariantDescription(self, name: str) -> str:
        """Return a variant's description."""
        return self.descriptions.get(name, "")

    def GetCurrentVariant(self) -> str:
        """Return the editor's current variant, "" for Default."""
        return self.current_variant

    @staticmethod
    def GetStandardLayerName(layer: int) -> str:
        """Return KiCad's own name for a layer."""
        return LAYER_NAMES.get(layer, f"User.{layer}")

    def GetFootprints(self) -> list[Footprint]:
        """Return the footprints in board order."""
        return list(self.footprints)

    def FindFootprintByReference(self, reference: str) -> Optional[Footprint]:  # noqa: UP045
        """Return the first footprint with this reference."""
        return next((fp for fp in self.footprints if fp.reference == reference), None)


def editor(board: Any, version: str = "10.0.4") -> SimpleNamespace:
    """Return a pcbnew module of this KiCad version whose editor has ``board`` open."""
    return SimpleNamespace(
        GetBoard=lambda: board,
        GetBuildVersion=lambda: version,
        GetMajorMinorVersion=lambda: ".".join(version.split(".")[:2]),
        GetCurrentSelection=list,
        Refresh=lambda: None,
        FOOTPRINT_VARIANT=lambda name: Variant(name=name),
    )
