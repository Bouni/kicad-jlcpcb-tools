"""What every backend reports about the open board and its footprints."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from .support import Board, PadSpec, Part, RecordSpec, Variants

MakeBoard = Callable[..., Board]


def _fields(record: object) -> list[tuple[str, str, bool]]:
    """Return a record's Default fields as (name, text, visible), in order."""
    return [
        (field.name, field.text, field.visible)
        for field in record.default.fields.values()  # type: ignore[attr-defined]
    ]


def test_a_snapshot_names_its_board(board: MakeBoard) -> None:
    """The board's file, and a token that stays the same while it is open.

    ``info`` names the board as a snapshot does, without reading it.
    """
    backend = board([Part("R1")]).backend
    info = backend.snapshot().info

    assert info.file_name.endswith("board.kicad_pcb")
    assert info.board_token
    assert not info.has_variants
    assert backend.snapshot().info == info
    assert backend.info() == info


def test_a_snapshot_gives_the_drill_and_place_origin(board: MakeBoard) -> None:
    """Each read takes it from the board, where the user can move it."""
    made = board([Part("R1")])
    assert made.backend.snapshot().aux_origin_nm == (0, 0)
    made.set_aux_origin(12_345_678, -9_000_001)
    assert made.backend.snapshot().aux_origin_nm == (12_345_678, -9_000_001)


def test_a_turned_pads_box_is_upright_on_the_board(board: MakeBoard) -> None:
    """The box around a pad's copper, whose sides stay along the board's axes.

    A 1 x 0.5 mm pad turned 90 degrees stands in a 0.5 x 1 mm box; turned 30
    degrees, its corners reach (cos 30 + sin 30 / 2) / 2 mm to each side.
    KiCad works a turned box's corners out to within a few nanometres.
    """
    pads = (
        PadSpec("1", at=(1.0, 0.0), size=(1.0, 0.5)),
        PadSpec("2", "pth", at=(0.0, 0.5), size=(1.0, 0.5), angle=-60.0),
    )
    part = Part("J1", pads=pads, at=(10.0, 20.0), angle=90.0)
    (connector,) = board([part]).backend.snapshot().components
    quarter, turned = (pad.bbox_nm for pad in connector.pads)

    assert quarter == (9_750_000, 18_500_000, 10_250_000, 19_500_000)
    half_x = (0.8660254 + 0.25) / 2 * 1_000_000
    half_y = (0.5 + 0.4330127) / 2 * 1_000_000
    assert turned == pytest.approx(
        (
            10_500_000 - half_x,
            20_000_000 - half_y,
            10_500_000 + half_x,
            20_000_000 + half_y,
        ),
        abs=20,
    )


class _NoLongerMine(Exception):
    """What a caller's guard raises once it may not read the board any more."""


def test_a_guard_can_stop_info_at_every_read(board: MakeBoard) -> None:
    """It is asked before the first read and after the last, and nothing hides its no."""
    backend = board([Part("R1")]).backend
    asked = 0
    refuse_at = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked == refuse_at:
            raise _NoLongerMine

    assert backend.info(guard) == backend.info()
    times = asked
    assert times >= 2
    for refusal in range(1, times + 1):
        asked, refuse_at = 0, refusal
        with pytest.raises(_NoLongerMine):
            backend.info(guard)
        assert asked == refusal


def test_a_guard_refuses_info_before_a_missing_board_is_noticed(
    board: MakeBoard,
) -> None:
    """The caller hears its own reason, whichever backend it asks."""
    made = board([Part("R1")])
    made.close()

    def refuse() -> None:
        raise _NoLongerMine

    with pytest.raises(_NoLongerMine):
        made.backend.info(refuse)


def test_a_guards_no_to_info_wins_over_what_a_closed_board_answers(
    board: MakeBoard,
) -> None:
    """The board can close after the guard allowed the read."""
    made = board([Part("R1")])
    asked = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked > 1:
            raise _NoLongerMine
        made.close()

    with pytest.raises(_NoLongerMine):
        made.backend.info(guard)


def test_default_fields_and_flags_read_back(board: MakeBoard) -> None:
    """Fields keep KiCad's order and visibility; the three flags are independent.

    Each KiCad gives a footprint its own built-in fields. KiCad 7 shows no
    field but Reference and Value, and has no DNP flag, so a part marked DNP
    reads as fitted there.
    """
    parts = [
        Part("R1", fields=(("LCSC", "C25804"), ("MPN", "RC0603")), hidden=("LCSC",)),
        Part("R2", dnp=True),
        Part("R3", exclude_from_bom=True),
        Part("R4", exclude_from_pos=True),
    ]
    made = board(parts)
    snapshot = made.backend.snapshot()

    assert [variant.name for variant in snapshot.variants] == [""]
    first = snapshot.components[0]
    assert _fields(first) == [
        ("Reference", "R1", True),
        ("Value", "10k", True),
        *((name, "", False) for name in made.builtin_fields[2:]),
        ("LCSC", "C25804", False),
        ("MPN", "RC0603", made.shows_fields),
    ]
    assert [
        (
            record.default.dnp,
            record.default.exclude_from_bom,
            record.default.exclude_from_pos,
        )
        for record in snapshot.components
    ] == [
        (False, False, False),
        (made.holds_dnp, False, False),
        (False, True, False),
        (False, False, True),
    ]
    assert first.footprint_lib_id == "Lib:R_0603"
    assert first.schematic_path == ""


def test_side_and_pads_read_back(board: MakeBoard) -> None:
    """The side, and each pad's kind and whether it has a hole."""
    pads = (PadSpec("1", "smd"), PadSpec("2", "pth"), PadSpec("", "npth"))
    snapshot = board(
        [Part("J1", pads=pads), Part("U1", side="bottom")]
    ).backend.snapshot()
    connector, chip = snapshot.components

    assert (connector.side, chip.side) == ("top", "bottom")
    assert [(pad.kind, pad.has_hole) for pad in connector.pads] == [
        ("smd", False),
        ("pth", True),
        ("npth", True),
    ]
    assert chip.pads == ()


def test_placement_pads_and_courtyard_read_back_on_the_board(board: MakeBoard) -> None:
    """Where KiCad has a turned footprint, its pads and its courtyard on the board.

    J1's anchor is at (10, 20) mm and it is turned 90 degrees, which on KiCad's
    Y-down canvas takes the footprint's +X to the board's -Y: pad 1 at (1, 0)
    lands at (10, 19), pad 2 at (0, 0.5) at (10.5, 20).
    """
    pads = (
        PadSpec("1", "smd", at=(1.0, 0.0), size=(1.0, 0.5), pin_function="A"),
        PadSpec("2", "pth", at=(0.0, 0.5), size=(1.2, 1.2), angle=30.0),
    )
    part = Part(
        "J1", pads=pads, at=(10.0, 20.0), angle=90.0, courtyard=(-2.0, -1.0, 2.0, 1.0)
    )
    (connector,) = board([part]).backend.snapshot().components
    mm = 1_000_000

    assert connector.position_nm == (10 * mm, 20 * mm)
    assert connector.orientation_deg == 90.0
    assert [
        (
            pad.number,
            pad.position_nm,
            pad.size_nm,
            round(pad.orientation_deg, 9),
            pad.shape,
            pad.pin_function,
            pad.on_copper,
        )
        for pad in connector.pads
    ] == [
        ("1", (10 * mm, 19 * mm), (mm, mm // 2), 90.0, "rect", "A", True),
        ("2", (10_500_000, 20 * mm), (1_200_000, 1_200_000), 120.0, "rect", "", True),
    ]
    # The rectangle's 4 x 2 mm turns to 2 x 4 mm about (10, 20); the box
    # holds half the 0.05 mm stroke on every side.
    assert [(shape.bbox_nm, shape.stroke_nm) for shape in connector.courtyard] == [
        ((8_975_000, 17_975_000, 11_025_000, 22_025_000), 50_000)
    ]


def test_references_may_repeat(board: MakeBoard) -> None:
    """Footprints sharing a reference stay distinct, in board order, by UUID."""
    snapshot = board(
        [Part("R1", value="10k"), Part("R1", value="22k")]
    ).backend.snapshot()

    first, second = snapshot.by_reference("R1")
    assert (
        first.default.fields["Value"].text,
        second.default.fields["Value"].text,
    ) == ("10k", "22k")
    assert first.uuid != second.uuid
    assert snapshot.get(second.uuid) is second
    assert snapshot.components == (first, second)


def test_a_repeated_field_name_reads_as_kicad_reopens_the_board(
    board: MakeBoard,
) -> None:
    """The later field's text, in the first one's place; the earlier one is kept.

    KiCad's footprint dialog accepts a second field with a name the
    footprint already has, and keeps both until the board is reopened.
    KiCad 7 keeps fields in a property map, where the second text simply
    replaces the first.
    """
    made = board(
        [
            Part("R1", fields=(("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2"))),
            Part("R2", fields=(("LCSC", "C2"), ("MPN", "X"))),
        ]
    )
    snapshot = made.backend.snapshot()

    repeated, plain = snapshot.components
    kept, shown = made.keeps_repeated_fields, made.shows_fields
    assert _fields(repeated)[len(made.builtin_fields) :] == [
        ("LCSC", "C2", shown),
        ("MPN", "X", shown),
    ]
    assert _fields(repeated)[1:] == _fields(plain)[1:]
    assert [(field.name, field.text) for field in repeated.default.replaced_fields] == (
        [("LCSC", "C1")] if kept else []
    )
    assert repeated.default.duplicate_names == (("LCSC",) if kept else ())
    assert plain.default.duplicate_names == ()
    assert repeated.default.revision != plain.default.revision


def test_footprints_sharing_a_uuid_are_read_apart(board: MakeBoard) -> None:
    """Both keep the UUID they share; their keys tell them apart in board order.

    KiCad gives every footprint its own UUID, but a board file can hold two
    with one, and KiCad keeps both when it opens the file, in its own order.
    """
    snapshot = board(
        [Part("R1", value="10k"), Part("C1"), Part("R2", value="22k", uuid_of="R1")]
    ).backend.snapshot()

    first, second = (c for c in snapshot.components if c.reference in {"R1", "R2"})
    assert first.uuid == second.uuid
    assert (first.key, second.key) == (first.uuid, f"{first.uuid}#2")
    assert snapshot.get(first.key) is first
    assert snapshot.get(second.key) is second
    assert {
        record.reference: record.default.fields["Value"].text
        for record in (first, second)
    } == {"R1": "10k", "R2": "22k"}


def test_revisions_follow_the_state(board: MakeBoard) -> None:
    """Equal Default states share a revision; another text or visibility changes it."""
    made = board(
        [
            Part("R1", fields=(("LCSC", "C1"),)),
            Part("R1", fields=(("LCSC", "C1"),)),
            Part("R1", fields=(("LCSC", "C2"),)),
            Part("R1", fields=(("LCSC", "C1"),), hidden=("LCSC",)),
        ]
    )
    snapshot = made.backend.snapshot()

    first, same, other, hidden = (
        record.default.revision for record in snapshot.components
    )
    assert first == same
    assert other not in {first, hidden}
    # A KiCad that never shows a field cannot hide one either.
    assert (hidden != first) is made.shows_fields


def test_a_closed_board_raises_board_changed(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Once the editor has no board, neither read returns one."""
    made = board([Part("R1")])
    made.close()

    with pytest.raises(backend_modules.api.BoardChanged):
        made.backend.info()
    with pytest.raises(backend_modules.api.BoardChanged):
        made.backend.snapshot()


def test_the_kicad_answers_without_an_open_board(board: MakeBoard) -> None:
    """What the KiCad can do, and its settings folder, don't depend on a board.

    The folder is KiCad's own, or "" when it gives none. Only the project goes
    with the board.
    """
    made = board([Part("R1")])
    capabilities, folder = made.backend.capabilities, made.backend.settings_dir()

    assert capabilities.kicad_version.split(".")[0].isdigit()
    assert made.backend.build_version().startswith(capabilities.kicad_version)
    assert capabilities.layer_plots == made.layer_plots
    assert folder == "" or Path(folder).is_absolute()

    made.close()
    assert made.backend.project_name() is None
    assert made.backend.capabilities == capabilities
    assert made.backend.settings_dir() == folder


def _held(state: object) -> list[tuple[str, str, bool]]:
    """Return a state's fields as (name, text, visible), in order."""
    return [
        (field.name, field.text, field.visible)
        for field in state.fields.values()  # type: ignore[attr-defined]
    ]


def test_design_variants_read_back(board: MakeBoard) -> None:
    """Each footprint reads in every variant: its record's, or else its own.

    A variant's record overrides fields in their own places, keeping their
    visibility; a field only the variant holds follows the footprint's own,
    hidden. Once a footprint has a record for a variant, the record's flags
    are the variant's; without one, the variant shows the footprint's own
    fields and flags. Default comes first, under the backend's label for
    it. A KiCad without design variants reads Default alone.
    """
    variants = Variants((("A", "Production A"), ("B", "")), current="B")
    parts = [
        Part(
            "R1",
            fields=(("LCSC", "C25804"),),
            hidden=("LCSC",),
            exclude_from_bom=True,
            records=(
                RecordSpec(
                    "A",
                    fields=(("LCSC", "C25805"), ("Value", "22k"), ("MPN", "RC0603")),
                    dnp=True,
                ),
            ),
        ),
        Part("R2", exclude_from_pos=True),
    ]
    made = board(parts, variants)
    snapshot = made.backend.snapshot()
    first, second = snapshot.components

    if not made.holds_variants:
        assert [variant.name for variant in snapshot.variants] == [""]
        assert not snapshot.info.has_variants and not made.backend.info().has_variants
        assert snapshot.current_variant == ""
        assert set(first.states) == {""}
        return
    assert snapshot.info.has_variants and made.backend.info().has_variants
    assert snapshot.variants[0].name == "" and snapshot.variants[0].label
    assert [(v.name, v.label, v.description) for v in snapshot.variants[1:]] == [
        ("A", "A", "Production A"),
        ("B", "B", ""),
    ]
    assert snapshot.current_variant == "B"
    assert set(first.states) == set(second.states) == {"", "A", "B"}

    named = first.states["A"]
    default = _held(first.default)
    assert _held(named) == [
        *(
            (name, {"Value": "22k", "LCSC": "C25805"}.get(name, text), visible)
            for name, text, visible in default
        ),
        ("MPN", "RC0603", False),
    ]
    assert named.overridden == {"LCSC", "Value", "MPN"}
    assert (named.dnp, named.exclude_from_bom, named.exclude_from_pos) == (
        True,
        False,
        False,
    )
    assert first.states["B"] == first.default
    assert first.default.overridden == frozenset()
    assert second.states["A"] == second.states["B"] == second.default
    assert first.variant_revision("A") != first.variant_revision("B")
    assert first.variant_revision("") == first.revision
    assert named.own_record
    assert not first.states["B"].own_record and not first.default.own_record


def test_a_record_giving_the_footprints_own_flags_is_still_the_variants(
    board: MakeBoard,
) -> None:
    """A record that overrides nothing, with the footprint's flags, is read as held.

    Its flags no longer follow the footprint's, so the variant's revision is
    not the one it had without the record.
    """
    variants = Variants((("A", ""), ("B", "")))
    part = Part(
        "R1",
        exclude_from_bom=True,
        records=(RecordSpec("A", exclude_from_bom=True),),
    )
    made = board([part], variants)
    (component,) = made.backend.snapshot().components
    if not made.holds_variants:
        assert set(component.states) == {""}
        return

    held, following = component.states["A"], component.states["B"]
    assert held.own_record and not following.own_record
    assert held.fields == following.fields == component.default.fields
    assert (held.dnp, held.exclude_from_bom, held.exclude_from_pos) == (
        False,
        True,
        False,
    )
    assert held.overridden == frozenset()
    assert component.variant_revision("A") != component.variant_revision("B")
