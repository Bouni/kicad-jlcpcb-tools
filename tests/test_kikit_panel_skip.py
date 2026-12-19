"""The KiKit panel test is skipped only where KiKit misreads KiCad's layers (#963)."""

import sys
from types import SimpleNamespace
from typing import Optional, cast

import pytest

import conftest


class _Item:
    """Just enough of a pytest item for conftest's collection hook."""

    def __init__(self, marker: Optional[str]) -> None:
        self.stash = pytest.Stash()
        self.markers: list[pytest.MarkDecorator] = []
        self._marker = marker

    def get_closest_marker(self, name: str) -> Optional[str]:
        return name if name == self._marker else None

    def add_marker(self, marker: pytest.MarkDecorator) -> None:
        self.markers.append(marker)


def _collect(monkeypatch: pytest.MonkeyPatch, edge_cuts: int) -> tuple[_Item, _Item]:
    monkeypatch.setitem(sys.modules, "pcbnew", SimpleNamespace(Edge_Cuts=edge_cuts))
    panel, other = _Item("kikit_panel"), _Item(None)
    items = cast(list[pytest.Item], [panel, other])
    conftest._skip_kikit_panels_where_kikit_misreads_layers(items)
    return panel, other


def test_kicad_9_and_10_run_the_kikit_panel_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KiKit's layer numbers match KiCad 9's, so the panel test runs."""
    panel, _ = _collect(monkeypatch, 25)
    assert panel.markers == []
    assert not panel.stash.get(conftest._CAPABILITY_SKIP, False)


def test_kicad_7_and_8_skip_it_as_a_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KiCad 7 and 8 number Edge.Cuts 44, so only the panel test is skipped."""
    panel, other = _collect(monkeypatch, 44)
    assert [marker.name for marker in panel.markers] == ["skip"]
    assert panel.stash[conftest._CAPABILITY_SKIP]
    assert other.markers == []
