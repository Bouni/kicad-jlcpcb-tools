"""Stubs for standalone usage of the plugin."""

from typing import Optional


class Text_Stub:
    """Implementation of the text form of pcbnew.KIID and KIID_PATH."""

    def __init__(self, text: str) -> None:
        self.text = text

    def AsString(self) -> str:
        """Return the text."""
        return self.text


class Vector_Stub:
    """Implementation of pcbnew.VECTOR2I."""

    def __init__(self, x: int, y: int) -> None:
        self.x, self.y = x, y


class Angle_Stub:
    """Implementation of pcbnew.EDA_ANGLE."""

    def __init__(self, degrees: float) -> None:
        self.degrees = degrees

    def AsDegrees(self) -> float:
        """Return the angle in degrees."""
        return self.degrees


class LIB_ID_Stub:
    """Implementation of pcbnew.LIB_ID."""

    def __init__(self, item_name):
        self.item_name = item_name

    def GetLibItemName(self) -> str:
        """Item name."""
        return self.item_name


class Field_Stub:
    """Implementation of pcbnew.Field."""

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self.text = text
        self.visible = True

    def GetName(self) -> str:
        """Field name."""
        return self.name

    def GetText(self) -> str:
        """Field text."""
        return self.text

    def SetVisible(self, visible: bool) -> None:
        """Set the field visibility."""
        self.visible = visible

    def IsVisible(self) -> bool:
        """Return the current field visibility."""
        return self.visible


class Footprint_Stub:
    """Implementation of pcbnew.Footprint."""

    def __init__(self, reference: str, value: str, fpid: LIB_ID_Stub) -> None:
        self.mandatory = {
            "Reference": Field_Stub("Reference", reference),
            "Value": Field_Stub("Value", value),
        }
        self.fpid = fpid
        self.fields: dict[str, Field_Stub] = {}
        self.attributes = 0
        self.modified = False
        self.m_Uuid = Text_Stub(f"standalone-{reference}")

    def GetReference(self) -> str:
        """Retrieve the reference designator string."""
        return self.mandatory["Reference"].text

    def GetValue(self) -> str:
        """Value string."""
        return self.mandatory["Value"].text

    def GetFPID(self) -> LIB_ID_Stub:
        """Footprint LIB_ID."""
        return self.fpid

    def GetProperties(self) -> dict[str, str]:
        """Properties."""
        return {name: field.GetText() for name, field in self.fields.items()}

    def GetFPIDAsString(self) -> str:
        """Footprint LIB_ID as text; the stub library has no nickname."""
        return self.fpid.GetLibItemName()

    def GetPath(self) -> Text_Stub:
        """Return the linked symbol's path; the demo part has none."""
        return Text_Stub("")

    def IsFlipped(self) -> bool:
        """Whether the footprint is on the bottom side."""
        return False

    def Pads(self) -> list[object]:
        """Return the pads; the demo part has none."""
        return []

    def GraphicalItems(self) -> list[object]:
        """Return the drawn shapes; the demo part has none."""
        return []

    def GetPosition(self) -> Vector_Stub:
        """Return the anchor on the board; the demo part sits at the origin."""
        return Vector_Stub(0, 0)

    def GetOrientation(self) -> Angle_Stub:
        """Return the angle on the board; the demo part is not turned."""
        return Angle_Stub(0.0)

    def GetAttributes(self) -> int:
        """Attributes."""
        return self.attributes

    def IsDNP(self) -> bool:
        """Whether the footprint is marked do not place; the demo part is fitted."""
        return False

    def SetAttributes(self, attributes: int) -> None:
        """Set the footprint flags."""
        self.attributes = attributes

    def GetFields(self) -> list[Field_Stub]:
        """Fields: Reference and Value, then the footprint's own."""
        return [*self.mandatory.values(), *self.fields.values()]

    def SetField(self, name: str, text: str) -> None:
        """Set text while preserving an existing field's identity and visibility."""
        if name in self.mandatory:
            self.mandatory[name].text = text
        elif name in self.fields:
            self.fields[name].text = text
        else:
            self.fields[name] = Field_Stub(name, text)

    def GetFieldByName(self, name: str) -> Optional[Field_Stub]:
        """Get a field by name."""
        return self.fields.get(name)

    def Remove(self, field: Field_Stub) -> None:
        """Remove an owned field, including metadata introduced by a failed edit."""
        if self.fields.get(field.GetName()) is field:
            del self.fields[field.GetName()]

    def SetModified(self) -> None:
        """Record that the footprint has been edited."""
        self.modified = True

    def GetLayer(self) -> int:
        """Layer number."""
        # TODO: maybe this is defined in a python module we can import and reuse here?
        return 3  # F_Cu, see https://docs.kicad.org/doxygen/layer__ids_8h.html#ae0ad6e574332a997f501d1b091c3f53f

    def SetSelected(self):
        """Select this item."""


class DesignSettings_Stub:
    """Implementation of pcbnew.BOARD_DESIGN_SETTINGS."""

    def GetAuxOrigin(self) -> Vector_Stub:
        """Return the drill and place file origin."""
        return Vector_Stub(0, 0)


class BoardStub:
    """Implementation of pcbnew.Board."""

    def __init__(self) -> None:
        self.footprints = []
        self.footprints.append(Footprint_Stub("R1", "100", LIB_ID_Stub("resistors")))
        self.filename = "fake_test_board.kicad_pcb"
        self.m_Uuid = Text_Stub("standalone-board")

    def GetFileName(self) -> str:
        """Board filename."""
        return self.filename

    def SetFileName(self, filename: str) -> None:
        """Set the board filename used to locate project storage."""
        self.filename = filename

    def GetDesignSettings(self) -> "DesignSettings_Stub":
        """Return the board's settings."""
        return DesignSettings_Stub()

    def GetFootprints(self) -> list[Footprint_Stub]:
        """Footprint list."""
        return self.footprints

    def FindFootprintByReference(self, reference: str) -> Optional[Footprint_Stub]:
        """Return the existing footprint matching a reference, if present."""
        return next(
            (fp for fp in self.footprints if fp.GetReference() == reference), None
        )

    def Drawings(self):
        """Return board drawings.

        Standalone mode has no real drawing geometry, so expose an empty list.
        """
        return []

    def GetLayerName(self, _layer_id):
        """Return a layer name for a layer id.

        Included for compatibility with code paths that inspect board layer
        names in standalone mode.
        """
        return "Dwgs.User"


class PcbnewStub:
    """Stub implementation of pcbnew."""

    def __init__(self):
        self.board = BoardStub()

    def GetBoard(self):
        """Get the board."""
        return self.board

    def GetBuildVersion(self):
        """Get the kicad build version."""
        return "8.0.1"

    def GetMajorMinorVersion(self):
        """Get the kicad major and minor version."""
        return "8.0"

    def GetCurrentSelection(self):
        """Get the currently selected board items."""
        return []

    def Refresh(self):
        """Redraw the screen."""


class KicadStub:
    """Stub implementation of Kicad."""

    def __init__(self):
        self.pcbnew = PcbnewStub()

    def get_pcbnew(self):
        """Get the pcbnew stub."""
        return self.pcbnew
