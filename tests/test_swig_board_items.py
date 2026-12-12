"""Code that still works on live SWIG items reads the board's collections here."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def items() -> Iterator[Any]:
    """Load the collection readers under a scoped name; no pcbnew import is needed."""
    with load_siblings(
        "_swig_board_items_tests", ("kicad_backend.swig.board_items",), {}
    ) as modules:
        yield modules["kicad_backend.swig.board_items"]


class _Swig45Container:
    """A container whose iterator calls the it.next() SWIG 4.5 removed."""

    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)

    def __iter__(self) -> Any:
        raise AttributeError("'SwigPyIterator' object has no attribute 'next'")

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, index: int) -> Any:
        return self._items[index]


class _Uncast:
    """What indexing a container returns: a BOARD_ITEM that still needs Cast()."""

    def __init__(self, concrete: Any) -> None:
        self._concrete = concrete

    def Cast(self) -> Any:
        """Return the concrete item, as KiCad's own iterator would."""
        return self._concrete


def test_an_iterable_container_is_read_as_it_iterates(items: Any) -> None:
    """KiCad's iterator already casts, so its items are kept as they come."""
    track, via = SimpleNamespace(kind="track"), SimpleNamespace(kind="via")
    assert items.container_items([track, via]) == (track, via)


def test_a_container_without_next_is_read_by_index_and_cast(items: Any) -> None:
    """SWIG 4.5's iterator fails, so each indexed item is cast as KiCad would."""
    track, plain = SimpleNamespace(kind="track"), SimpleNamespace(kind="plain")
    container = _Swig45Container([_Uncast(track), plain])
    assert items.container_items(container) == (track, plain)


def test_tracks_and_drawings_are_read_through_the_raw_containers(items: Any) -> None:
    """GetTracks()/GetDrawings() list() the container, which fails on SWIG 4.5."""
    track, drawing = SimpleNamespace(kind="track"), SimpleNamespace(kind="drawing")

    def broken() -> Any:
        raise AttributeError("'SwigPyIterator' object has no attribute 'next'")

    board = SimpleNamespace(
        Tracks=lambda: _Swig45Container([_Uncast(track)]),
        GetTracks=broken,
        Drawings=lambda: _Swig45Container([_Uncast(drawing)]),
        GetDrawings=broken,
    )
    assert items.has_collection(board, "GetTracks")
    assert items.collection_items(board, "GetTracks") == (track,)
    assert items.has_collection(board, "GetDrawings")
    assert items.collection_items(board, "GetDrawings") == (drawing,)


def test_other_collections_are_read_through_their_own_getter(items: Any) -> None:
    """A board without the raw container still reads through the named getter."""
    footprint, zone = SimpleNamespace(kind="footprint"), SimpleNamespace(kind="zone")
    board = SimpleNamespace(
        GetFootprints=lambda: [footprint],
        Zones=lambda: _Swig45Container([_Uncast(zone)]),
        GetTracks=lambda: [],
    )
    assert items.collection_items(board, "GetFootprints") == (footprint,)
    assert items.collection_items(board, "Zones") == (zone,)
    assert items.collection_items(board, "GetTracks") == ()


def test_a_collection_the_board_lacks_is_reported_missing(items: Any) -> None:
    """KiCad 7 has no Generators(); a non-callable attribute is no getter either."""
    board = SimpleNamespace(Groups=None)
    assert not items.has_collection(board, "Generators")
    assert not items.has_collection(board, "Groups")
    assert not items.has_collection(board, "GetTracks")
