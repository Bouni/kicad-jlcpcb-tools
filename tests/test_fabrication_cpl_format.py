"""Keep CPL coordinates in decimal millimetres."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fabrication_test_support import (
    make_exporter,
    make_footprint,
    modules as fabrication_modules,
    read_cpl,
)

modules = fabrication_modules


@pytest.fixture
def generate_cpl(
    modules: SimpleNamespace, tmp_path: Path
) -> Callable[..., list[dict[str, str]]]:
    """Run the real exporter over one footprint on a board held in memory."""

    def generate(
        position: tuple[int, int],
        *,
        side: str = "top",
        origin: tuple[int, int] = (0, 0),
        offset: tuple[float, float] = (0, 0),
    ) -> list[dict[str, str]]:
        """Return the CSV rows after actual origin and correction calculations."""
        exporter = make_exporter(
            modules, tmp_path, make_footprint("R1", side, 0, position)
        )
        exporter.parent.board.aux_origin_nm = origin
        exporter.generate_cpl((modules.data.Correction("R1", 0, offset),))
        return read_cpl(exporter)

    return generate


@pytest.mark.parametrize(
    "coordinate,expected_x,expected_y,side",
    [
        (0, "0.000000", "-0.000000", "top"),
        (1, "0.000001", "0.000001", "top"),
        (-1, "-0.000001", "-0.000001", "bottom"),
        (5, "0.000005", "0.000005", "top"),
        (-5, "-0.000005", "-0.000005", "bottom"),
        (50, "0.000050", "0.000050", "top"),
        (-50, "-0.000050", "-0.000050", "bottom"),
        (99, "0.000099", "0.000099", "top"),
        (-99, "-0.000099", "-0.000099", "bottom"),
        (100, "0.000100", "0.000100", "top"),
        (-100, "-0.000100", "-0.000100", "bottom"),
        (101, "0.000101", "0.000101", "top"),
        (-101, "-0.000101", "-0.000101", "bottom"),
        (12_345_678, "12.345678", "12.345678", "top"),
        (-12_345_678, "-12.345678", "-12.345678", "bottom"),
    ],
)
def test_cpl_coordinates_use_decimal_millimetres(
    generate_cpl, coordinate, expected_x, expected_y, side
):
    """Preserve nanometre precision and Y inversion without exponent notation."""
    rows = generate_cpl((coordinate, -coordinate), side=side)

    assert rows == [
        {
            "Designator": "R1",
            "Val": "Device",
            "Package": "Device",
            "Mid X": expected_x,
            "Mid Y": expected_y,
            "Rotation": "0.0" if side == "top" else "180.0",
            "Layer": side,
        }
    ]


@pytest.mark.parametrize(
    "position,origin,offset",
    [
        pytest.param(
            (10_000_005, 19_999_995),
            (10_000_000, 20_000_000),
            (0, 0),
            id="auxiliary-origin",
        ),
        pytest.param(
            (1_000_005, -2_000_005),
            (0, 0),
            (-1, 2),
            id="position-correction",
        ),
    ],
)
def test_cpl_formats_coordinates_after_transforms(
    generate_cpl, position, origin, offset
):
    """Origin subtraction and position correction can leave tiny residuals."""
    rows = generate_cpl(position, origin=origin, offset=offset)

    assert rows[0]["Mid X"] == "0.000005"
    assert rows[0]["Mid Y"] == "0.000005"
