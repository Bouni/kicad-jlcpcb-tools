"""The SWIG backend's reads, over SWIG-shaped stand-ins for KiCad's objects."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from .swig_doubles import (
    Board,
    Drawings,
    Field,
    Footprint,
    Pad,
    Shape,
    Text,
    Variant,
    editor,
)
from .wx_harness import load_siblings


@pytest.fixture
def swig() -> Iterator[SimpleNamespace]:
    """Load the SWIG backend under a scoped name; no pcbnew import is needed."""
    with load_siblings(
        "_swig_backend_tests",
        (
            "kicad_backend",
            "kicad_backend.records",
            "kicad_backend.swig",
            "kicad_backend.swig.read",
        ),
        {},
    ) as modules:
        yield SimpleNamespace(
            api=modules["kicad_backend"],
            backend=modules["kicad_backend.swig"].SwigBackend,
            read=modules["kicad_backend.swig.read"],
            records=modules["kicad_backend.records"],
        )


def test_snapshot_reads_each_footprint_in_board_order(swig: SimpleNamespace) -> None:
    """Fields and their visibility, the exclusion bits, DNP, the side and the pads."""
    pads = [Pad("1", "smd"), Pad("2", "pth"), Pad("", "npth"), Pad("3", "conn")]
    connector = Footprint(
        "J1",
        value="Header",
        footprint="Connector:Header_1x02",
        fields={"LCSC": "C1"},
        attributes=0x01 | 0x02 | 0x04,
        pads=pads,
        path="/root/symbol",
    )
    connector.fields["LCSC"].visible = False
    chip = Footprint("U1", attributes=0x08 | 0x10, dnp=True, flipped=True)
    board = Board([connector, chip])

    snapshot = swig.backend(editor(board)).snapshot()

    first, second = snapshot.components
    assert (first.uuid, first.reference, first.footprint_lib_id) == (
        connector.uuid,
        "J1",
        "Connector:Header_1x02",
    )
    assert [(f.name, f.text, f.visible) for f in first.default.fields.values()] == [
        ("Reference", "J1", True),
        ("Value", "Header", True),
        ("Datasheet", "", False),
        ("Description", "", False),
        ("LCSC", "C1", False),
    ]
    assert (first.schematic_path, first.side) == ("/root/symbol", "top")
    assert (first.default.exclude_from_bom, first.default.exclude_from_pos) == (
        False,
        True,
    )
    assert [(p.kind, p.has_hole) for p in first.pads] == [
        ("smd", False),
        ("pth", True),
        ("npth", True),
        ("conn", False),
    ]
    assert second.side == "bottom"
    assert (
        second.default.dnp,
        second.default.exclude_from_bom,
        second.default.exclude_from_pos,
    ) == (True, True, False)
    assert [variant.name for variant in snapshot.variants] == [""]


@pytest.mark.parametrize(
    "version, label", [("9.0.9", "Default"), ("10.0.4", "< Default >")]
)
def test_default_label_follows_kicads_variant_api(
    swig: SimpleNamespace, version: str, label: str
) -> None:
    """KiCad 10 names Default in its own list; KiCad 9 has no design variants."""
    board = Board([Footprint()], variants=["< Default >", "A"])
    backend = swig.backend(editor(board, version))

    assert backend.snapshot().variants[0].label == label


def test_kicad_10_reads_each_footprint_in_every_variant(swig: SimpleNamespace) -> None:
    """A record's overrides and flags are the variant's; without one, the footprint's own.

    A field only the variant holds follows the footprint's own, hidden.
    """
    held = Footprint(
        "R1",
        fields={"LCSC": "C1"},
        attributes=0x08,
        variants={"A": Variant({"LCSC": "C2", "MPN": "X"}, dnp=True)},
    )
    board = Board(
        [held, Footprint("R2")],
        variants=["< Default >", "A", "B"],
        descriptions={"A": "Production"},
        current_variant="A",
    )
    backend = swig.backend(editor(board))

    snapshot = backend.snapshot()

    assert backend.info().has_variants and snapshot.info.has_variants
    assert [(v.name, v.label, v.description) for v in snapshot.variants] == [
        ("", "< Default >", ""),
        ("A", "A", "Production"),
        ("B", "B", ""),
    ]
    assert snapshot.current_variant == "A"
    first, second = snapshot.components
    state = first.states["A"]
    assert [(f.name, f.text, f.visible) for f in state.fields.values()][-2:] == [
        ("LCSC", "C2", True),
        ("MPN", "X", False),
    ]
    assert state.overridden == {"LCSC", "MPN"}
    assert (state.dnp, state.exclude_from_bom, state.exclude_from_pos) == (
        True,
        False,
        False,
    )
    assert first.states["B"] == first.default
    assert first.default.exclude_from_bom
    assert second.states["A"] == second.states["B"] == second.default


def test_kicad_9_reads_default_alone(swig: SimpleNamespace) -> None:
    """A KiCad without design variants is never asked for them."""
    footprint = Footprint("R1", variants={"A": Variant({"LCSC": "C2"})})
    board = Board([footprint], variants=["Default", "A"], current_variant="A")
    backend = swig.backend(editor(board, "9.0.9"))

    snapshot = backend.snapshot()

    assert not backend.info().has_variants and not snapshot.info.has_variants
    assert [v.name for v in snapshot.variants] == [""]
    assert snapshot.current_variant == ""
    assert set(snapshot.components[0].states) == {""}


@pytest.mark.parametrize(
    "names, message",
    [
        ([], "no Default variant entry"),
        (["A", "A"], "could not be identified"),
        (["< Default >", "A", "a"], "Invalid or duplicate variant definition: a"),
        (["< Default >", ""], "Invalid or duplicate variant definition: $"),
    ],
)
def test_kicad_10_refuses_a_variant_list_it_cannot_read(
    swig: SimpleNamespace, names: list[str], message: str
) -> None:
    """Default must come first and be no variant; each variant is named once, ignoring case."""
    backend = swig.backend(editor(Board([Footprint()], variants=names)))

    with pytest.raises(swig.api.BackendError, match=message):
        backend.snapshot()


def test_kicad_10_names_differing_by_more_than_case_are_separate_variants(
    swig: SimpleNamespace,
) -> None:
    """KiCad lowers each character alone, so these four names are four variants."""
    names = ["Straße", "STRASSE", "ΟΔΟΣ", "οδος"]
    backend = swig.backend(
        editor(Board([Footprint()], variants=["< Default >", *names]))
    )

    assert [v.name for v in backend.snapshot().variants] == ["", *names]


def test_kicad_10_lists_a_variants_own_fields_in_name_order(
    swig: SimpleNamespace,
) -> None:
    """KiCad keeps a variant's fields by name; fields only it holds follow in that order."""
    record = Variant({"Zeta": "z", "Alpha": "a"})
    footprint = Footprint(variants={"A": record})
    backend = swig.backend(editor(Board([footprint], variants=["< Default >", "A"])))

    state = backend.snapshot().components[0].states["A"]

    assert list(state.fields)[-2:] == ["Alpha", "Zeta"]


@pytest.mark.parametrize("field", ["LCSC", "Value"])
def test_kicad_10_checks_each_variant_field_against_its_own_lookup(
    swig: SimpleNamespace, field: str
) -> None:
    """KiCad's lookup must agree with the record, for overridden and inherited fields."""
    footprint = Footprint(
        "R1", fields={"LCSC": "C1"}, variants={"A": Variant({"LCSC": "C2"})}
    )
    lookup = footprint.GetFieldValueForVariant
    footprint.GetFieldValueForVariant = lambda name, key: (
        "stale" if key == field else lookup(name, key)
    )
    backend = swig.backend(editor(Board([footprint], variants=["< Default >", "A"])))

    with pytest.raises(
        swig.api.BackendError,
        match=f"two texts for R1's {field} field in design variant",
    ):
        backend.snapshot()


@pytest.mark.parametrize("override", [None, "C5"])
def test_kicad_10_checks_a_repeated_field_only_where_a_variant_overrides_it(
    swig: SimpleNamespace,
    override: Optional[str],  # noqa: UP045
) -> None:
    """KiCad's lookup finds a field held twice by its first copy; the state reads the last."""
    footprint = Footprint(
        "R1",
        fields={"LCSC": "C1"},
        variants={"A": Variant({} if override is None else {"LCSC": override})},
    )
    fields = footprint.GetFields()
    footprint.GetFields = lambda: [*fields, Field("LCSC", "C9")]
    backend = swig.backend(editor(Board([footprint], variants=["< Default >", "A"])))

    (read,) = backend.snapshot().components

    assert read.default.fields["LCSC"].text == "C9"
    assert read.states["A"].fields["LCSC"].text == (override or "C9")


def test_a_snapshot_names_its_board_and_file(swig: SimpleNamespace) -> None:
    """The token is the board's identity; saving under another name changes it.

    ``info`` names the board as a snapshot does, without reading a footprint.
    """
    board = Board([Footprint("R1")])
    info = swig.backend(editor(board)).snapshot().info

    board.footprints = []
    assert swig.backend(editor(board)).info() == info
    assert info.file_name == "/project/board.kicad_pcb"
    assert info.board_token == swig.read.board_identity(board)
    board.filename = "/project/saved-as.kicad_pcb"
    assert swig.backend(editor(board)).snapshot().info.board_token != info.board_token


class _Released(Exception):
    """What a caller's guard raises once the board it reads is gone."""


class _CountedBoard:
    """A board that lists what KiCad is asked while it is opened and identified."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    def _answer(self, name: str, value: Any) -> Any:
        self.reads.append(name)
        return value

    @property
    def this(self) -> int:
        return self._answer("this", 100)

    @property
    def m_Uuid(self) -> SimpleNamespace:
        text = SimpleNamespace(AsString=lambda: self._answer("AsString", "uuid"))
        return self._answer("m_Uuid", text)

    def GetFileName(self) -> str:
        return self._answer("GetFileName", "/project/board.kicad_pcb")

    def GetVariantNamesForUI(self) -> list[str]:
        return self._answer("GetVariantNamesForUI", ["< Default >"])

    def editor(self) -> SimpleNamespace:
        """Return a pcbnew module whose editor has this board open."""
        pcbnew = editor(self)
        pcbnew.GetBoard = lambda: self._answer("GetBoard", self)
        return pcbnew


def test_info_reads_no_more_of_a_board_that_one_of_its_reads_released(
    swig: SimpleNamespace,
) -> None:
    """KiCad may run code that closes the board inside any getter."""
    board = _CountedBoard()
    swig.backend(board.editor()).info()
    reads = list(board.reads)
    assert set(reads) == {
        "GetBoard",
        "this",
        "m_Uuid",
        "AsString",
        "GetFileName",
        "GetVariantNamesForUI",
    }

    # After no read at all, the caller was refused before it asked.
    for released_by in range(len(reads) + 1):
        board = _CountedBoard()

        def guard(board: Any = board, released_by: int = released_by) -> None:
            if len(board.reads) >= released_by:
                raise _Released

        with pytest.raises(_Released):
            swig.backend(board.editor()).info(guard)
        assert board.reads == reads[:released_by]


def test_two_fields_with_one_name_read_as_kicad_reopens_the_board(
    swig: SimpleNamespace,
) -> None:
    """Every field is read; the state keeps the later one and records the other."""
    footprint = Footprint("R2", fields={"LCSC": "C1"})
    footprint.fields["Second LCSC"] = Field("LCSC", "C2", visible=False)

    snapshot = swig.backend(editor(Board([Footprint("R1"), footprint]))).snapshot()

    state = snapshot.components[1].default
    assert state.fields["LCSC"] == swig.records.FieldRecord("LCSC", "C2", False)
    assert state.replaced_fields == (swig.records.FieldRecord("LCSC", "C1", True),)
    assert state.duplicate_names == ("LCSC",)


def test_footprints_sharing_a_uuid_are_read_apart(swig: SimpleNamespace) -> None:
    """Both keep the UUID; the later one in board order is keyed "#2"."""
    board = Board([Footprint("R1", uuid="shared"), Footprint("R7", uuid="shared")])

    snapshot = swig.backend(editor(board)).snapshot()

    assert [(c.reference, c.uuid, c.key) for c in snapshot.components] == [
        ("R1", "shared", "shared"),
        ("R7", "shared", "shared#2"),
    ]


def test_a_closed_editor_raises_board_changed(swig: SimpleNamespace) -> None:
    """With no board open neither read returns one."""
    backend = swig.backend(editor(None))

    with pytest.raises(swig.api.BoardChanged, match="no longer has an open board"):
        backend.info()
    with pytest.raises(swig.api.BoardChanged, match="no longer has an open board"):
        backend.snapshot()


class _KiCad7Footprint(Footprint):
    """A KiCad 7 footprint: a property map instead of fields, and no DNP flag.

    Reference and Value are text items of their own, shown unless hidden.
    """

    def __init__(
        self, properties: dict[str, str], hidden: tuple[str, ...] = ()
    ) -> None:
        super().__init__("R7", value="4k7")
        self.properties = properties
        self.hidden = hidden

    def Reference(self) -> SimpleNamespace:
        """Return the reference's text item."""
        return SimpleNamespace(IsVisible=lambda: "Reference" not in self.hidden)

    def Value(self) -> SimpleNamespace:
        """Return the value's text item."""
        return SimpleNamespace(IsVisible=lambda: "Value" not in self.hidden)

    def GetFields(self) -> list:
        """Fail as KiCad 7's footprints do."""
        raise AttributeError("GetFields")

    def GetProperties(self) -> dict[str, str]:
        """Return the property map."""
        return dict(self.properties)

    def __getattribute__(self, name: str) -> object:
        """Hide IsDNP, which KiCad 7 lacks."""
        if name == "IsDNP":
            raise AttributeError(name)
        return super().__getattribute__(name)


def test_kicad7_footprints_read_their_property_maps(swig: SimpleNamespace) -> None:
    """Reference and Value stand first, shown or not; properties are hidden; no DNP."""
    footprint = _KiCad7Footprint(
        {"LCSC": " c25804 ", "MPN": "RC0603"}, hidden=("Reference",)
    )

    (record,) = swig.backend(editor(Board([footprint]), "7.0.11")).snapshot().components

    assert [(f.name, f.text, f.visible) for f in record.default.fields.values()] == [
        ("Reference", "R7", False),
        ("Value", "4k7", True),
        ("LCSC", " c25804 ", False),
        ("MPN", "RC0603", False),
    ]
    assert record.default.dnp is False


def test_a_courtyard_holds_only_the_drawn_shapes(swig: SimpleNamespace) -> None:
    """A text on a courtyard layer is skipped, and a shape off it is not read."""
    footprint = Footprint(
        "U1",
        shapes=[
            Shape((0, 0, 2_000_000, 1_000_000)),
            Text(),
            Shape((0, 0, 9_000_000, 9_000_000), layer=0),
        ],
    )
    (component,) = swig.backend(editor(Board([footprint]))).snapshot().components
    assert [(shape.bbox_nm, shape.stroke_nm) for shape in component.courtyard] == [
        ((0, 0, 2_000_000, 1_000_000), 50_000)
    ]


def test_kicad7_reads_its_courtyard_shapes_by_their_own_class(
    swig: SimpleNamespace,
) -> None:
    """KiCad 7's footprint shapes report MGRAPHIC; a PCB_SHAPE name would skip them all."""
    footprint = _KiCad7Footprint({})
    footprint.shapes = [Shape((0, 0, 2_000_000, 1_000_000), kicad_class="MGRAPHIC")]
    (component,) = (
        swig.backend(editor(Board([footprint]), "7.0.11")).snapshot().components
    )
    assert [shape.bbox_nm for shape in component.courtyard] == [
        (0, 0, 2_000_000, 1_000_000)
    ]


def test_a_pad_shape_kicad_adds_later_reads_as_unnamed(swig: SimpleNamespace) -> None:
    """A PAD_SHAPE value past the known ones reads as "" rather than failing the snapshot."""
    pad = Pad("1")
    pad.GetShape = lambda *layer: 42
    (component,) = (
        swig.backend(editor(Board([Footprint("R1", pads=[pad])]))).snapshot().components
    )
    assert component.pads[0].shape == ""


# A through-hole pad's lands as a padstack holds them by layer: 1 mm square on
# F.Cu (layer 0) and a 2 mm circle on B.Cu (layer 2). A read with no layer gives
# the pad's own 3 mm oval, which is neither, so each case shows which read was made.
_LANDS = {0: ((1_000_000, 1_000_000), "rect"), 2: ((2_000_000, 2_000_000), "circle")}


@pytest.mark.parametrize(
    ("version", "flipped", "land"),
    [
        ("10.0.8", False, ((1_000_000, 1_000_000), "rect")),
        ("10.0.8", True, ((2_000_000, 2_000_000), "circle")),
        ("9.0.7", True, ((2_000_000, 2_000_000), "circle")),
        # KiCad 7 and 8 have no padstacks: a pad has one land, read with no layer.
        ("8.0.9", True, ((3_000_000, 3_000_000), "oval")),
    ],
    ids=["10-top", "10-bottom", "9-bottom", "8-bottom"],
)
def test_a_pad_reads_the_land_on_its_footprints_own_side(
    swig: SimpleNamespace, version: str, flipped: bool, land: tuple
) -> None:
    """Where pads have padstacks, a pad's size and shape are read on its footprint's side's copper.

    Flipping a footprint swaps its pads' front and back lands, so reading front
    copper would read a bottom footprint's pads by their far side.
    """
    pad = Pad("1", "pth", size=(3_000_000, 3_000_000), shape="oval", lands=_LANDS)
    footprint = Footprint("J1", pads=[pad], flipped=flipped)

    (component,) = (
        swig.backend(editor(Board([footprint]), version)).snapshot().components
    )

    (read,) = component.pads
    assert (read.size_nm, read.shape) == land


class _Swig45Drawings(Drawings):
    """A DRAWINGS container under SWIG 4.5, whose ``__iter__`` calls the removed ``next()``."""

    def __iter__(self) -> object:
        raise AttributeError("'SwigPyIterator' object has no attribute 'next'")


def test_courtyards_read_where_swig_drawings_cannot_be_iterated(
    swig: SimpleNamespace,
) -> None:
    """A KiCad older than 10.0.7 built with SWIG 4.5 has its footprint graphics read by index."""
    footprint = Footprint("U1", shapes=[Text(), Shape((0, 0, 2_000_000, 1_000_000))])
    footprint.GraphicalItems = lambda: _Swig45Drawings(footprint.shapes)
    (component,) = swig.backend(editor(Board([footprint]))).snapshot().components
    assert [shape.bbox_nm for shape in component.courtyard] == [
        (0, 0, 2_000_000, 1_000_000)
    ]


def test_only_graphics_on_a_courtyard_layer_are_cast(swig: SimpleNamespace) -> None:
    """Silkscreen and fabrication drawing are skipped by layer, before they are cast."""
    courtyard_text = Text()
    courtyard_shape = Shape((0, 0, 2_000_000, 1_000_000))
    footprint = Footprint(
        "U1",
        shapes=[
            Shape((0, 0, 9_000_000, 9_000_000), layer=0),
            courtyard_text,
            Text(layer=0),
            courtyard_shape,
        ],
    )
    drawings = Drawings(footprint.shapes)
    footprint.GraphicalItems = lambda: drawings
    swig.backend(editor(Board([footprint]))).snapshot()
    assert drawings.casts == [courtyard_text, courtyard_shape]
