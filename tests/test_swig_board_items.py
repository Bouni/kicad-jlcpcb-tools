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


# KiCad's bindings have no class for PCB_GENERATOR (KiCad 8 to 10), so
# BOARD.Generators() hands out bare pointers that Format() refuses. A
# generator's member points back at it through GetParentGroup(), as a
# PCB_GROUP on KiCad 8 and 9 and as an EDA_GROUP on KiCad 10.
_GENERATOR_T, _GROUP_T = 21, 20


class _BoardItem:
    """A BOARD_ITEM proxy: what Format() accepts."""

    def __init__(self, uuid: str, kind: int) -> None:
        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self._kind = kind
        self.parent: Any = None

    def Type(self) -> int:
        return self._kind

    def GetParentGroup(self) -> Any:
        return self.parent


class _Pointer:
    """A bare SwigPyObject: a pointer to a class the bindings never wrapped."""


class _EdaGroup:
    """KiCad 10's EDA_GROUP proxy, which reaches its item only through AsEdaItem()."""

    def __init__(self, item: _BoardItem) -> None:
        self._item = item

    def AsEdaItem(self) -> Any:
        return SimpleNamespace(board_item=self._item)


def _kicad(version: str) -> SimpleNamespace:
    """Return a pcbnew of this major, with the names the generator route uses."""
    return SimpleNamespace(
        GetMajorMinorVersion=lambda: version,
        BOARD_ITEM=_BoardItem,
        PCB_GENERATOR_T=_GENERATOR_T,
        Cast_to_BOARD_ITEM=lambda eda_item: eda_item.board_item,
    )


def _as_parent(group: Any, version: str) -> Any:
    """Return ``group`` as GetParentGroup() hands it back on this major."""
    if group is not None and version.startswith("10"):
        return _EdaGroup(group)
    return group


def _member(group: Any, version: str) -> SimpleNamespace:
    """Return a board item in ``group``."""
    parent = _as_parent(group, version)
    return SimpleNamespace(GetParentGroup=lambda: parent)


def _board(listed: int, members: list[Any]) -> SimpleNamespace:
    """Return a board listing ``listed`` unwrapped generators, with these tracks."""
    return SimpleNamespace(
        Generators=lambda: [_Pointer() for _ in range(listed)],
        Tracks=lambda: list(members),
        Drawings=lambda: [],
    )


@pytest.mark.parametrize("version", ["8.0", "9.0", "10.0"])
def test_unwrapped_generators_are_reached_through_their_members(
    items: Any, version: str
) -> None:
    """Each generator once, ordered by UUID; plain groups and loose items are not."""
    late = _BoardItem("b-generator", _GENERATOR_T)
    early = _BoardItem("a-generator", _GENERATOR_T)
    group = _BoardItem("c-group", _GROUP_T)
    # The scan stops at the last generator, so what it must skip comes first.
    members = [
        _member(late, version),
        _member(group, version),
        _member(None, version),
        _member(late, version),
        _member(early, version),
    ]
    found = items.generator_items(_board(2, members), _kicad(version))
    assert found.items == (early, late)
    assert found.unreached == 0


@pytest.mark.parametrize("collection", ["Drawings", "Groups", "GetFootprints", "Zones"])
def test_any_board_item_can_be_a_generator_member(items: Any, collection: str) -> None:
    """Members are looked for in every collection that can hold one."""
    generator = _BoardItem("generator", _GENERATOR_T)
    board = _board(1, [])
    setattr(board, collection, lambda: [_member(generator, "9.0")])
    assert items.generator_items(board, _kicad("9.0")).items == (generator,)


@pytest.mark.parametrize("version", ["8.0", "9.0", "10.0"])
def test_every_generator_above_a_member_is_reached(items: Any, version: str) -> None:
    """A generator can hold a plain group, or another generator, over its tracks."""
    outer = _BoardItem("b-outer", _GENERATOR_T)
    inner = _BoardItem("a-inner", _GENERATOR_T)
    group = _BoardItem("c-group", _GROUP_T)
    inner.parent = _as_parent(outer, version)
    group.parent = _as_parent(inner, version)
    found = items.generator_items(_board(2, [_member(group, version)]), _kicad(version))
    assert found.items == (inner, outer)
    assert found.unreached == 0


def test_a_group_is_climbed_from_once(items: Any) -> None:
    """Members of one group share its climb, so the scan stays linear."""
    generator = _BoardItem("generator", _GENERATOR_T)
    group = _BoardItem("group", _GROUP_T)
    climbs = []

    def parent() -> Any:
        climbs.append(group)
        return generator

    group.GetParentGroup = parent  # type: ignore[method-assign]
    # A second, unreachable generator keeps the scan going past the first.
    board = _board(2, [_member(group, "9.0") for _ in range(3)])
    found = items.generator_items(board, _kicad("9.0"))
    assert found.items == (generator,)
    assert found.unreached == 1
    assert len(climbs) == 1


def test_the_scan_stops_once_every_listed_generator_is_reached(items: Any) -> None:
    """No member is asked for its group once every listed generator is found.

    The tracks are still read in full first; only the scan of them, and the
    other collections, are skipped.
    """
    generator = _BoardItem("generator", _GENERATOR_T)

    def unread() -> Any:
        raise AssertionError("read past the last generator")

    board = _board(
        1, [_member(generator, "9.0"), SimpleNamespace(GetParentGroup=unread)]
    )
    for collection in ("Drawings", "Groups", "GetFootprints", "Zones"):
        setattr(board, collection, unread)
    assert items.generator_items(board, _kicad("9.0")).items == (generator,)


def test_a_generator_no_member_reaches_is_counted(items: Any) -> None:
    """KiCad 8 keeps a tuning pattern with no members; it can only be counted."""
    generator = _BoardItem("generator", _GENERATOR_T)
    found = items.generator_items(_board(3, [_member(generator, "8.0")]), _kicad("8.0"))
    assert found.items == (generator,)
    assert found.unreached == 2


def test_wrapped_generators_are_used_as_listed(items: Any) -> None:
    """A KiCad whose bindings wrap PCB_GENERATOR needs no detour through members."""
    listed = (_BoardItem("b", _GENERATOR_T), _BoardItem("a", _GENERATOR_T))

    def unread() -> Any:
        raise AssertionError("members are not read when the list can be used")

    board = SimpleNamespace(Generators=lambda: list(listed), Tracks=unread)
    found = items.generator_items(board, _kicad("10.0"))
    assert found.items == listed
    assert found.unreached == 0


def test_a_board_without_generators_has_none(items: Any) -> None:
    """KiCad 7's boards have no Generators()."""
    found = items.generator_items(SimpleNamespace(Tracks=lambda: []), _kicad("7.0"))
    assert found.items == ()
    assert found.unreached == 0


def test_generators_are_not_read_as_a_plain_collection(items: Any) -> None:
    """Their list holds pointers Format() refuses, so it is read only one way."""
    board = SimpleNamespace(Generators=lambda: [_Pointer()])
    with pytest.raises(ValueError, match="generator_items"):
        items.collection_items(board, "Generators")
