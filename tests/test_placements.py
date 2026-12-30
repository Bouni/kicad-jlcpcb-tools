"""The placement file's lines, worked out from board records alone."""

from collections.abc import Iterator
import logging
import math
from types import SimpleNamespace
from typing import Any

import pytest

from .wx_harness import load_siblings

MM = 1_000_000
IDENTITY = ("U1", "Device", "SOT-23")


@pytest.fixture(scope="module")
def api() -> Iterator[SimpleNamespace]:
    """Load the placement arithmetic with no wx and no KiCad to import."""
    with load_siblings(
        "_placement_tests",
        (
            "placements",
            "correction_data",
            "jlcfootprint.kicad_adapter",
            "kicad_backend.fake",
        ),
        {},
    ) as loaded:
        yield SimpleNamespace(
            placements=loaded["placements"],
            adapter=loaded["jlcfootprint.kicad_adapter"],
            data=loaded["correction_data"],
            fake=loaded["kicad_backend.fake"],
        )


def _match(api: SimpleNamespace, rotation: int, offset: tuple[float, float]) -> Any:
    """Return a rule already chosen for the footprint."""
    return api.data.CorrectionMatch(
        api.data.Correction("U1", rotation, offset), source="ref"
    )


def _row(
    api: SimpleNamespace, component: Any, match: Any = None, origin: Any = (0, 0)
) -> tuple[Any, ...]:
    """Return a footprint's X, Y, angle and side."""
    return api.placements.cpl_row(component, origin, match, IDENTITY)[3:]


def test_the_centre_is_that_of_the_soldered_pads_alone(api: SimpleNamespace) -> None:
    """A mounting hole or a paste aperture beyond the copper must not move the part."""
    soldered = [
        api.fake.pad("pth", position_nm=(2 * MM, 4 * MM)),
        api.fake.pad("smd", position_nm=(6 * MM, 4 * MM)),
    ]
    hole = api.fake.pad("npth", position_nm=(4 * MM, -20 * MM))
    paste = api.fake.pad("smd", position_nm=(30 * MM, 4 * MM), on_copper=False)
    centre = api.placements.placement_centre

    placed = api.fake.component(
        "J1", position_nm=(100, 100), pads=[hole, *soldered, paste]
    )
    assert centre(placed) == (4 * MM, 4 * MM)

    bare = api.fake.component("H1", position_nm=(100, 100), pads=[hole, paste])
    assert centre(bare) == (100, 100)


@pytest.mark.parametrize(
    ("box", "centre"),
    [
        ((0, 0, 3, 5), (1, 2)),
        ((-3, -5, 0, 0), (-2, -3)),
        ((-(2**31), -(2**31), 2**31 - 1, 2**31 - 1), (-1, -1)),
    ],
)
def test_an_odd_box_rounds_its_centre_as_kicad_does(
    api: SimpleNamespace, box: tuple[int, int, int, int], centre: tuple[int, int]
) -> None:
    """Half the size, rounded down, is added to the left and top edges."""
    component = api.fake.component("U1", pads=[api.fake.pad(bbox_nm=box)])
    assert api.placements.placement_centre(component) == centre


@pytest.mark.parametrize("side", ["top", "bottom"])
@pytest.mark.parametrize("placed", [0.0, 37.5, 90.0, 270.0])
@pytest.mark.parametrize("correction", [0, 90, -90, 450])
def test_a_correction_turns_the_angle_after_a_bottom_part_is_mirrored(
    api: SimpleNamespace, side: str, placed: float, correction: int
) -> None:
    """A bottom part's angle is 180 minus its own, and the rule adds to either."""
    component = api.fake.component("U1", side=side, orientation_deg=placed)
    seen = placed if side == "top" else (180 - placed) % 360

    assert _row(api, component)[2:] == (seen, side)
    assert _row(api, component, _match(api, correction, (0, 0)))[2:] == (
        (seen + correction) % 360,
        side,
    )


@pytest.mark.parametrize(
    ("side", "angle", "moved"),
    [
        ("top", 0, (1, 2)),
        ("top", 90, (2, -1)),
        ("top", 30, (math.cos(math.pi / 6) + 1, 2 * math.cos(math.pi / 6) - 0.5)),
        ("bottom", 0, (1, -2)),
        ("bottom", 90, (-2, -1)),
    ],
)
def test_an_offset_turns_with_the_part_and_is_mirrored_on_the_bottom(
    api: SimpleNamespace, side: str, angle: float, moved: tuple[float, float]
) -> None:
    """A rule's offset is for the unturned part; the file's Y points up."""
    component = api.fake.component(
        "U1", side=side, orientation_deg=angle, position_nm=(10 * MM, 20 * MM)
    )
    x, y, _angle, _side = _row(
        api, component, _match(api, 0, (1, 2)), origin=(3 * MM, 4 * MM)
    )
    assert float(x) == pytest.approx(7 + moved[0], abs=2e-6)
    assert float(y) == pytest.approx(-(16 + moved[1]), abs=2e-6)


@pytest.mark.parametrize(
    ("position", "offset", "source"),
    [
        ((2**31, 0), None, "no correction"),
        ((0, -(2**31) - 1), None, "no correction"),
        ((2**31 - 1, 0), (1e-6, 0), "correction 'U1'"),
        ((0, 0), (1.7e308, 0), "correction 'U1'"),
    ],
)
def test_a_placement_kicad_could_not_hold_names_its_part_and_rule(
    api: SimpleNamespace, position: tuple[int, int], offset: Any, source: str
) -> None:
    """The message leads to the footprint or the rule to repair."""
    component = api.fake.component("U1", position_nm=position)
    match = None if offset is None else _match(api, 0, offset)
    with pytest.raises(ValueError, match=rf"Cannot generate CPL for U1 \({source}\)"):
        _row(api, component, match)


@pytest.mark.parametrize("side", ["top", "bottom"])
@pytest.mark.parametrize("angle", [0.0, 37.5, 90.0, 270.0])
def test_a_point_of_the_unturned_footprint_is_found_on_the_board(
    api: SimpleNamespace, side: str, angle: float
) -> None:
    """The check reads a pad into the footprint's frame; placing the part there finds the pad again."""
    pads = [
        api.fake.pad(number="1", position_nm=(12_345_678, 21_000_001)),
        api.fake.pad(number="2", position_nm=(8_000_000, 19_500_000)),
    ]
    component = api.fake.component(
        "U1",
        side=side,
        orientation_deg=angle,
        position_nm=(10 * MM, 20 * MM),
        pads=pads,
    )
    for pad, local in zip(pads, api.adapter.footprint_pads(component)):
        x, y = api.placements.jlc_cpl_row(
            component, (3 * MM, 4 * MM), None, (local.x, local.y), IDENTITY
        )[3:5]
        assert float(x) == pytest.approx(pad.position_nm[0] / MM - 3, abs=3e-6)
        assert float(y) == pytest.approx(-(pad.position_nm[1] / MM - 4), abs=3e-6)


def test_a_part_without_a_package_origin_is_placed_by_its_pads(
    api: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The position and a missing turn are those of an uncorrected line; a turn is added as a rule's is."""
    component = api.fake.component(
        "U1",
        side="bottom",
        orientation_deg=30.0,
        pads=[api.fake.pad(position_nm=(2 * MM, 4 * MM))],
    )
    row = api.placements.jlc_cpl_row
    with caplog.at_level(logging.INFO):
        assert row(component, (5, 7), None, None, IDENTITY)[3:] == _row(
            api, component, origin=(5, 7)
        )
        turned = row(component, (5, 7), 270, None, IDENTITY)[3:]
        assert not caplog.records
    assert turned == _row(api, component, _match(api, 270, (0, 0)), origin=(5, 7))


def test_a_jlc_placement_kicad_could_not_hold_names_its_part(
    api: SimpleNamespace,
) -> None:
    """The message leads to the footprint and says the rules had no part in it."""
    component = api.fake.component("U1", position_nm=(2**31, 0))
    with pytest.raises(ValueError, match=r"CPL for U1 \(JLC footprint check\)"):
        api.placements.jlc_cpl_row(component, (0, 0), 0, (0.0, 0.0), IDENTITY)


def test_applied_corrections_are_logged(
    api: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The log says which part a rule turned and moved, and by how much."""
    component = api.fake.component(
        "U1", value="Device", footprint="Package:SOT-23", side="bottom"
    )
    with caplog.at_level(logging.INFO):
        _row(api, component)
        assert not caplog.records
        _row(api, component, _match(api, 90, (0, 0)))
        _row(api, component, _match(api, 0, (1, -0.5)))

    part = "U1 (Device / SOT-23) on Bottom Layer by"
    assert caplog.messages == [
        f"Fixed rotation of {part} 90 degrees",
        f"Fixed position of {part} 1.000000/-0.500000",
        f"Fixed rotation of {part} 0 degrees",
    ]


@pytest.mark.parametrize(
    ("changes", "origin", "same"),
    [
        ({}, (1, 2), True),
        ({"value": "Other", "fields": {"LCSC": "C1"}, "dnp": True}, (1, 2), True),
        ({"footprint": "Other:SOT-23"}, (1, 2), True),
        ({"uuid": "another"}, (1, 2), False),
        ({}, (1, 3), False),
        ({"reference": "U2"}, (1, 2), False),
        ({"footprint": "Lib:SOT-23-5"}, (1, 2), False),
        ({"side": "bottom"}, (1, 2), False),
        ({"orientation_deg": 90.5}, (1, 2), False),
        ({"position_nm": (5, 7)}, (1, 2), False),
    ],
)
def test_placement_facts_change_with_what_places_a_part(
    api: SimpleNamespace, changes: dict[str, Any], origin: tuple[int, int], same: bool
) -> None:
    """They name the origin and each part, not what the assembly check compares."""

    def facts(origin_nm: tuple[int, int], **given: Any) -> tuple[Any, ...]:
        described = {
            "reference": "U1",
            "footprint": "Lib:SOT-23",
            "orientation_deg": 90.0,
            "position_nm": (5, 6),
            **given,
        }
        backend = api.fake.FakeBackend(
            [
                api.fake.component(described.pop("reference"), **described),
                api.fake.component("A1"),
            ]
        )
        backend.aux_origin_nm = origin_nm
        return api.placements.placement_facts(backend.snapshot())

    assert (facts(origin, **changes) == facts((1, 2))) is same


def test_placement_facts_ignore_the_boards_order_and_see_a_moved_pad(
    api: SimpleNamespace,
) -> None:
    """KiCad can list the same footprints in another order between two reads."""

    def facts(*components: Any) -> tuple[Any, ...]:
        return api.placements.placement_facts(
            api.fake.FakeBackend(components).snapshot()
        )

    first = api.fake.component("U1", uuid="a", pads=[api.fake.pad()])
    copy = api.fake.component("U1", uuid="b", position_nm=(MM, 0))
    assert facts(first, copy) == facts(copy, first)
    moved = api.fake.component("U1", uuid="a", pads=[api.fake.pad(position_nm=(9, 0))])
    assert facts(first, copy) != facts(moved, copy)


@pytest.mark.parametrize(
    ("changes", "same"),
    [
        ({}, True),
        ({"uuid": "another"}, False),
        ({"pads": {"pin_function": "K"}}, False),
        ({"pads": {"size_nm": (2 * MM, MM)}}, False),
        ({"pads": {"number": "2"}}, False),
        ({"courtyard": (((0, 0), (MM, 0), (MM, MM)),)}, False),
        ({"side": "bottom"}, False),
    ],
)
def test_footprint_facts_change_with_what_the_check_compares(
    api: SimpleNamespace, changes: dict[str, Any], same: bool
) -> None:
    """They hold each footprint's placement, pads and courtyard, in any order of the parts."""

    def facts(**given: Any) -> Any:
        pad = api.fake.pad(**given.pop("pads", {}))
        parts = [
            api.fake.component("U1", pads=[pad], **given),
            api.fake.component("A1"),
        ]
        if given:
            parts.reverse()
        return api.placements.footprint_facts(api.fake.FakeBackend(parts).snapshot())

    assert (facts(**changes) == facts()) is same


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"pads": {"pin_function": "K"}}, {"pads": {"pin_function": "A"}}),
        ({"side": "top"}, {"side": "bottom"}),
        ({"orientation_deg": 0.0}, {"orientation_deg": 180.0}),
        ({"position_nm": (0, 0)}, {"position_nm": (MM, 0)}),
    ],
    ids=["functions", "sides", "angles", "anchors"],
)
def test_footprint_facts_tell_copies_that_traded_what_turns_them(
    api: SimpleNamespace, one: dict[str, Any], other: dict[str, Any]
) -> None:
    """Each copy has a turn of its own, from its placement and its pads taken together."""

    def facts(*held: dict[str, Any]) -> Any:
        copies = [
            api.fake.component(
                "D1",
                uuid=uuid,
                **{**has, "pads": [api.fake.pad(**has.get("pads", {}))]},
            )
            for uuid, has in zip("ab", held)
        ]
        return api.placements.footprint_facts(api.fake.FakeBackend(copies).snapshot())

    assert facts(one, other) == facts(one, other)
    assert facts(one, other) != facts(other, one)


def test_placement_facts_hold_the_anchor_too(api: SimpleNamespace) -> None:
    """A package origin is measured from the anchor, which can move under pads that stay."""
    pads = [api.fake.pad(position_nm=(2 * MM, 4 * MM))]
    one, other = (
        api.placements.placement_facts(
            api.fake.FakeBackend(
                [api.fake.component("U1", position_nm=anchor, pads=pads)]
            ).snapshot()
        )
        for anchor in ((0, 0), (MM, 0))
    )
    assert one != other


def test_placement_facts_tell_copies_that_traded_places(api: SimpleNamespace) -> None:
    """Each copy can have a correction of its own, which must not end up on the other."""

    def facts(*places: int) -> tuple[Any, ...]:
        copies = [
            api.fake.component(
                "U1", uuid=uuid, pads=[api.fake.pad(position_nm=(place, 0))]
            )
            for uuid, place in zip("ab", places)
        ]
        return api.placements.placement_facts(api.fake.FakeBackend(copies).snapshot())

    assert facts(2 * MM, 4 * MM) == facts(2 * MM, 4 * MM)
    assert facts(2 * MM, 4 * MM) != facts(4 * MM, 2 * MM)
