"""What an approval holds for, read through the real controls from a backend."""

from collections.abc import Callable
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from kicad_backend.records import CopperFacts, EmptyZone, VariantDefinition

from .impedance_backend_support import open_controls
from .test_impedance_controls import harness

__all__ = ["harness"]


@pytest.fixture
def controls(harness: SimpleNamespace) -> Any:
    """Return the window's controls over a board with a variant besides Default."""
    harness.backend.variants = (VariantDefinition("Lite", "Lite"),)
    return open_controls(
        harness.integration, harness.parent, harness.toolbar, harness.backend
    )


def _read(controls: Any, variant: Optional[str]) -> Any:
    """Read the open board, or the output of the variant selected for the files."""
    if variant is None:
        return controls.snapshot_output(None)
    controls.parent._variant_controller = SimpleNamespace(
        session=SimpleNamespace(output_variant=variant)
    )
    return controls.snapshot_output(controls.backend.board_view(variant))


@pytest.mark.parametrize("variant", ["", "Lite"])
def test_an_approval_is_for_one_output(controls: Any, variant: str) -> None:
    """Saved approvals hold this digest, so its form cannot change."""
    board = _read(controls, None).context_digest

    output = _read(controls, variant).context_digest

    bound = json.dumps([board, variant]).encode("ascii")
    assert output == hashlib.sha256(bound).hexdigest()


@pytest.mark.parametrize("variant", [None, "", "Lite"])
def test_an_approval_is_for_the_projects_rules(
    harness: SimpleNamespace, controls: Any, variant: Optional[str]
) -> None:
    """The rules are in files beside the board, which the backend does not read."""
    before = _read(controls, variant)
    assert _read(controls, variant) == before

    rules = Path(harness.board_path).with_suffix(".kicad_dru")
    rules.write_text("(version 1)", encoding="utf-8")

    assert _read(controls, variant).context_digest != before.context_digest


@pytest.mark.parametrize("variant", [None, "Lite"])
@pytest.mark.parametrize(
    ("layer", "shows"),
    [("F.Cu", True), ("B.Cu", True), ("F.SilkS", True), ("F.Fab", False)],
)
def test_an_approval_is_for_what_the_captures_show(
    harness: SimpleNamespace,
    controls: Any,
    variant: Optional[str],
    layer: str,
    shows: bool,
) -> None:
    """A note counts on any copper layer and the silkscreen, but not on F.Fab."""
    backend = harness.backend
    backend.context_layers["note"] = frozenset({layer})
    before = _read(controls, variant).context_digest

    records = (*backend.copper.context_records, "note")
    backend.copper = replace(backend.copper, context_records=records)

    assert (_read(controls, variant).context_digest != before) is shows


@pytest.mark.parametrize("variant", [None, "", "Lite"])
def test_an_approval_is_for_copper_that_is_up_to_date(
    harness: SimpleNamespace, controls: Any, variant: Optional[str]
) -> None:
    """Else Generate would use its images again, though KiCad wants the zone filled."""
    zone = EmptyZone("pour", "", "GND", (), (), is_filled=True, needs_refill=False)
    harness.backend.zones = (zone,)
    approved = _read(controls, variant)

    harness.backend.zones = (replace(zone, needs_refill=True),)
    assert _read(controls, variant) != approved

    harness.backend.zones = (zone,)
    assert _read(controls, variant) == approved


@pytest.mark.parametrize("variant", [None, "Lite"])
def test_the_backend_can_ask_whether_the_window_still_wants_the_read(
    harness: SimpleNamespace,
    controls: Any,
    monkeypatch: pytest.MonkeyPatch,
    variant: Optional[str],
) -> None:
    """KiCad can close the window while it answers."""
    given: list[Callable[[], None]] = []
    output = harness.backend if variant is None else harness.backend.board_view(variant)
    read = type(output).copper_facts

    def copper_facts(self: Any, *asked: Any) -> CopperFacts:
        given.append(asked[2])
        return read(self, *asked)

    monkeypatch.setattr(type(output), "copper_facts", copper_facts)
    _read(controls, variant)
    (guard,) = given
    guard()
    controls.close()
    with pytest.raises(harness.integration.SourceSnapshotChanged):
        guard()
