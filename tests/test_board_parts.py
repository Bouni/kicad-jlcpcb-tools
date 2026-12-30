"""Parts-list facts read from board records, without wx or KiCad."""

from collections.abc import Iterator
import json
from types import SimpleNamespace

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def parts() -> Iterator[SimpleNamespace]:
    """Load the pure module and the fake backend under a scoped name."""
    with load_siblings(
        "_board_parts_tests", ("board_parts", "kicad_backend.fake"), {}
    ) as modules:
        yield SimpleNamespace(
            board_parts=modules["board_parts"], fake=modules["kicad_backend.fake"]
        )


def test_part_facts_read_the_default_state(parts: SimpleNamespace) -> None:
    """Value, footprint name, assignment and flags come from the records."""
    fake = parts.fake
    record = fake.component(
        "U1",
        value="LM358",
        footprint="Package_SO:SOIC-8",
        fields={"LCSC": " c7950 ", "JLCPCB Part #": "C7950"},
        exclude_from_pos=True,
        dnp=True,
        side="bottom",
        position_nm=(1_000_000, -2_000_000),
        pads=[
            fake.pad("pth"),
            fake.pad("smd"),
            fake.pad("npth"),
        ],
    )

    facts = parts.board_parts.part_facts(record)

    assert facts == {
        "key": record.key,
        "reference": "U1",
        "value": "LM358",
        "footprint": "SOIC-8",
        "footprint_lib_id": "Package_SO:SOIC-8",
        "lcsc": "C7950",
        "assignment_status": "valid",
        "exclude_from_bom": False,
        "exclude_from_pos": True,
        "is_dnp": True,
        "pad_count": 2,
        "has_tht": True,
        "is_artwork": False,
        "unread_number": "",
        "mpn": "",
        "side": "bottom",
        "position_nm": (1_000_000, -2_000_000),
        "assembly_flags": json.dumps(
            {"exclude_from_bom": False, "exclude_from_pos": True, "is_dnp": True},
            sort_keys=True,
        ),
    }


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ((), (0, False)),
        (("npth", "npth"), (0, False)),
        (("smd", "smd", "npth"), (2, False)),
        (("pth", "pth"), (2, True)),
        (("pth", "smd", "conn", "npth"), (3, True)),
    ],
    ids=["no pads", "bare holes", "smd with a mounting hole", "pth", "mixed"],
)
def test_bare_holes_are_neither_joints_nor_through_hole(
    parts: SimpleNamespace, kinds: tuple[str, ...], expected: tuple[int, bool]
) -> None:
    """A mounting hole adds no solder joint and does not make a part through-hole."""
    fake = parts.fake
    record = fake.component("H1", pads=[fake.pad(kind) for kind in kinds])

    assert parts.board_parts.joint_facts(record) == expected


def test_two_fields_of_one_name_list_their_assignment_and_kicads_value(
    parts: SimpleNamespace,
) -> None:
    """The assignment reads the later LCSC field; the value is KiCad's own field.

    KiCad's footprint dialog accepts a second field with a name the
    footprint already has. KiCad keeps the later one when the board is
    reopened; its own Value field, which it shows, comes first.
    """
    fake, board_parts = parts.fake, parts.board_parts
    record = fake.component(
        "R1",
        value="10k",
        fields=(("LCSC", "C1"), ("LCSC", "C2"), ("Value", "22k")),
    )
    snapshot = fake.FakeBackend([fake.component("C1"), record]).snapshot()

    facts = board_parts.part_facts(record)
    assert (facts["lcsc"], facts["value"]) == ("C2", "10k")
    assert board_parts.repeated_field_names(snapshot) == [
        ("R1", "LCSC"),
        ("R1", "Value"),
    ]


@pytest.mark.parametrize(
    "fields, status",
    [
        ({}, "missing"),
        ({"LCSC": ""}, "empty"),
        ({"LCSC": "C1", "JLC": "C2"}, "conflict"),
    ],
)
def test_unresolved_assignments_keep_their_status(
    parts: SimpleNamespace, fields: dict[str, str], status: str
) -> None:
    """A part without a usable number reports why, with an empty LCSC."""
    facts = parts.board_parts.part_facts(parts.fake.component("R1", fields=fields))
    assert (facts["lcsc"], facts["assignment_status"]) == ("", status)


@pytest.mark.parametrize(
    "lib_id, name",
    [("Lib:R_0603", "R_0603"), ("R_0603", "R_0603"), ("A:B:C", "B:C"), ("", "")],
)
def test_library_item_name_is_what_follows_the_first_colon(
    parts: SimpleNamespace, lib_id: str, name: str
) -> None:
    """KiCad's LIB_ID splits its nickname at the first colon."""
    assert parts.board_parts.library_item_name(lib_id) == name


@pytest.mark.parametrize(
    "reference, listed",
    [("R1", True), ("REF**", True), ("_1", True), ("?", False), ("", False)],
)
def test_listed_references_start_with_a_word_character_or_hyphen(
    parts: SimpleNamespace, reference: str, listed: bool
) -> None:
    """The parts list keeps the reference rule it has always used."""
    assert parts.board_parts.is_listed(reference) is listed


@pytest.mark.parametrize(
    "reference, flags, placed",
    [
        ("R1", {}, True),
        ("R1", {"exclude_from_bom": True}, True),
        ("R1", {"exclude_from_pos": True}, False),
        ("R1", {"dnp": True}, False),
        ("?", {}, False),
    ],
)
def test_a_listed_part_is_placed_unless_its_flags_say_otherwise(
    parts: SimpleNamespace, reference: str, flags: dict[str, bool], placed: bool
) -> None:
    """The BOM flag has no say in the CPL."""
    component = parts.fake.component(reference, **flags)
    assert parts.board_parts.is_placed(component) is placed


def test_lookups_find_the_first_footprint_in_board_order(
    parts: SimpleNamespace,
) -> None:
    """A repeated reference resolves as KiCad's own lookup does.

    Its sides are those of every copy, since a panel can place copies of one
    reference on both sides.
    """
    fake = parts.fake
    snapshot = fake.FakeBackend(
        [
            fake.component("R1", uuid="b", side="bottom", pads=[fake.pad()]),
            fake.component("R1", uuid="a", pads=[fake.pad()]),
            fake.component("C1", uuid="c", pads=[fake.pad()]),
        ]
    ).snapshot()

    assert parts.board_parts.find_component(snapshot, "R1").uuid == "b"
    assert parts.board_parts.find_component(snapshot, "R9") is None
    assert parts.board_parts.placement_sides(snapshot, ["R1", "C1", "R9"]) == {
        "R1": {"bottom", "top"},
        "C1": {"top"},
    }


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, True),
        ({"LCSC": ""}, True),
        ({"LCSC": "C5"}, False),
        ({"LCSC": "C5", "JLC": "C6"}, False),
        ({"LCSC": "TBD"}, True),
        ({"LCSC": " "}, True),
        ({"MPN": "HS-S01"}, False),
        ({"LCSC": "", "Manufacturer Part Number": "HS-S01"}, False),
        ({"MPN": " "}, True),
        ({"Manufacturer": "Stonecold", "PART NUMBER": "0042"}, True),
    ],
)
def test_a_footprint_without_pads_is_a_part_once_it_has_a_part_number(
    parts: SimpleNamespace, fields: dict[str, str], expected: bool
) -> None:
    """A heatsink has no pads either, so an LCSC number or an MPN tells it from a logo."""
    record = parts.fake.component("HS1", value="HS-S01", fields=fields)
    assert parts.board_parts.part_facts(record)["is_artwork"] is expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, ""),
        ({"LCSC": " ", "Manufacturer": "Acme", "PART NUMBER": ""}, ""),
        ({"LCSC": "C123, C456"}, "C123, C456"),
        ({"PART NUMBER": " BAT-1 "}, "BAT-1"),
        ({"LCSC": "TBD", "P/N": "BAT-1"}, "TBD, BAT-1"),
        ({"JLC Part No": "TBD", "Mouser Part Number": "534-1"}, "TBD, 534-1"),
    ],
)
def test_part_number_text_that_names_no_part_is_kept_for_the_log(
    parts: SimpleNamespace, fields: dict[str, str], expected: str
) -> None:
    """Somebody typed it for a part, so leaving the footprint out needs a warning."""
    record = parts.fake.component("BT1", value="Battery", fields=fields)
    assert parts.board_parts.part_facts(record)["unread_number"] == expected


def test_a_logo_puts_no_part_on_its_side(parts: SimpleNamespace) -> None:
    """A bottom logo sharing a top jack's reference must not price a second side."""
    fake = parts.fake
    logo = {"fields": {}, "pads": (), "side": "bottom"}
    snapshot = fake.FakeBackend(
        [
            fake.component("REF**", uuid="a", **logo),
            fake.component("REF**", uuid="b", pads=[fake.pad()]),
            fake.component("QR*****", uuid="c", **logo),
        ]
    ).snapshot()

    assert parts.board_parts.placement_sides(snapshot, ["REF**", "QR*****"]) == {
        "REF**": {"top"}
    }


@pytest.mark.parametrize(
    "text",
    ["C12345", "C12345 ", " C12345", "  C12345  ", "C12345\n", "\tC12345", "c12345"],
)
def test_a_part_number_is_found_whatever_its_spacing_or_case(
    parts: SimpleNamespace, text: str
) -> None:
    r"""Stray whitespace or lower case does not hide the part.

    Reported as issue #773: a schematic field of "C12345 " left the part
    blank in the parts list, because the value went straight into
    re.match(r"^C\d+$", ...) which a trailing space fails. Lower case
    failed the same test, and a trailing newline passed it, since $ also
    matches before a final newline.
    """
    record = parts.fake.component("R1", fields={"LCSC Part #": text})
    assert parts.board_parts.part_facts(record)["lcsc"] == "C12345"


@pytest.mark.parametrize(
    "text", ["", "  ", "not a part", "C", "12345", "CC12345", "C１２３"]
)
def test_a_non_part_number_is_still_rejected(parts: SimpleNamespace, text: str) -> None:
    """Values that do not name a part are ignored."""
    record = parts.fake.component("R1", fields={"LCSC Part #": text})
    assert parts.board_parts.part_facts(record)["lcsc"] == ""


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"LCSC Part #": "C12345 ", "LCSC": "C99999"}, ""),
        ({"LCSC": "", "JLCPCB": "C100"}, ""),
        ({"LCSC": "  ", "JLCPCB": "C100"}, ""),
        ({"LCSC": "C100", "JLCPCB": "C200"}, ""),
        ({"LCSC": "C100", "JLCPCB": "invalid"}, ""),
        ({"JLCPCB Customer ID": "C100"}, ""),
        ({"JLCPCB Rotation": "C100"}, ""),
        ({"LCSC": " c100 ", "JLCPCB Part #": "C100"}, "C100"),
        ({"LCSC": "C100", "JLCPCB": ""}, "C100"),
    ],
)
def test_default_assignment_semantics(
    parts: SimpleNamespace, fields: dict[str, str], expected: str
) -> None:
    """Disagreeing aliases, blanks and unrelated metadata keep Default's meaning."""
    record = parts.fake.component("R1", fields=fields)
    assert parts.board_parts.part_facts(record)["lcsc"] == expected


def test_only_recognised_assignment_text_occupies_a_part(
    parts: SimpleNamespace,
) -> None:
    """Unrelated C-shaped metadata does not block filling an empty assignment."""
    fake, board_parts = parts.fake, parts.board_parts
    unrelated = {"JLCPCB Customer ID": "C100"}
    assert (
        board_parts.occupied_assignment(fake.component("R1", fields=unrelated)) is None
    )
    record = fake.component(
        "R1", fields={**unrelated, "LCSC Part Number": "invalid", "LCSC": "C1"}
    )
    assert board_parts.occupied_assignment(record) == ("LCSC Part Number", "invalid")


def test_any_field_of_a_repeated_name_occupies_a_part(parts: SimpleNamespace) -> None:
    """A preference never fills a part while either LCSC field holds text.

    The earlier field is reported first, in KiCad's order of the fields.
    """
    fake, board_parts = parts.fake, parts.board_parts

    def occupied(*texts: str) -> object:
        record = fake.component("R1", fields=[("LCSC", text) for text in texts])
        return board_parts.occupied_assignment(record)

    assert occupied("C1", "") == ("LCSC", "C1")
    assert occupied("", "C2") == ("LCSC", "C2")
    assert occupied("C1", "C2") == ("LCSC", "C1")
    assert occupied("", "") is None


def test_window_lookups_keep_kicads_first_match(parts: SimpleNamespace) -> None:
    """Each reference finds its first footprint; rows take that footprint's flags."""
    fake, board_parts = parts.fake, parts.board_parts
    snapshot = fake.FakeBackend(
        [
            fake.component("R1", uuid="first", value="10k", exclude_from_bom=True),
            fake.component("R1", uuid="second", value="22k", dnp=True),
            fake.component("C1", uuid="c1", dnp=True),
        ]
    ).snapshot()

    found = board_parts.find_components(snapshot, ["R1", "C1", "R9", "R1"])
    assert {ref: record.uuid for ref, record in found.items()} == {
        "R1": "first",
        "C1": "c1",
    }
    assert [board_parts.value_text(record) for record in snapshot.components] == [
        "10k",
        "22k",
        "",
    ]
    # KiCad's own Value field comes before one a user adds with its name.
    repeated = fake.component("R2", value="10k", fields={"Value": "22k"})
    assert board_parts.value_text(repeated) == "10k"
