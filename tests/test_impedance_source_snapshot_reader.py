"""Every read asks for the board's facts; only building from equal ones is spared."""

from collections.abc import Callable
from dataclasses import replace

import pytest

from impedance.board_snapshot import SnapshotSource, build_snapshot
from impedance.model import BoardSnapshot
from impedance.source_reader import SourceSnapshotChanged, SourceSnapshotReader
from kicad_backend.records import CopperFacts, CopperTrack

_TRACK = CopperTrack("t", "F.Cu", "CLK", 150_000, (0, 0), (2_000_000, 0))
_SOURCE = SnapshotSource(CopperFacts(("F.Cu", "B.Cu"), (_TRACK,)), ("rules",))


def _read(reader: SourceSnapshotReader, source: SnapshotSource) -> BoardSnapshot:
    """Read ``source`` as an equal copy, as another read of a board gives one."""
    copy = replace(source, facts=replace(source.facts))
    return reader.read(lambda _guard: copy)


def test_an_equal_source_gives_the_kept_snapshot() -> None:
    """The snapshot shows the facts, and one of an equal read is the same object."""
    reader = SourceSnapshotReader()
    first = _read(reader, _SOURCE)
    assert first == build_snapshot(_SOURCE)
    assert _read(reader, _SOURCE) is first


@pytest.mark.parametrize(
    "changed",
    [
        replace(
            _SOURCE,
            facts=replace(_SOURCE.facts, tracks=(replace(_TRACK, width_nm=150_001),)),
        ),
        replace(_SOURCE, facts=replace(_SOURCE.facts, context_records=("text",))),
        replace(_SOURCE, project_records=("other rules",)),
        replace(_SOURCE, variant=""),
    ],
    ids=["copper", "context", "project", "variant"],
)
def test_any_changed_part_of_the_source_gives_a_new_snapshot(
    changed: SnapshotSource,
) -> None:
    """Copper, what is around it, the project's rules and the variant all count."""
    reader = SourceSnapshotReader()
    first = _read(reader, _SOURCE)
    second = _read(reader, changed)
    assert second == build_snapshot(changed) != first
    assert _read(reader, _SOURCE) == first


def test_a_failed_read_gives_no_snapshot() -> None:
    """What could not be read is not answered with the kept snapshot."""
    reader = SourceSnapshotReader()
    first = _read(reader, _SOURCE)

    def fail(_guard: Callable[[], None]) -> SnapshotSource:
        raise RuntimeError("native read failed")

    with pytest.raises(RuntimeError, match="native read failed"):
        reader.read(fail)
    assert _read(reader, _SOURCE) == first


def test_a_closed_reader_reads_nothing() -> None:
    """Neither a read nor a guard starts once its owner closed."""
    reader = SourceSnapshotReader()
    reader.close()
    with pytest.raises(SourceSnapshotChanged):
        reader.read(lambda _guard: pytest.fail("a closed owner's board was read"))
    with pytest.raises(SourceSnapshotChanged):
        reader.lifetime_guard()


@pytest.mark.parametrize("change", ["close", "invalidate", "nested_read"])
def test_a_superseded_read_stops_at_its_guard_and_publishes_nothing(
    change: str,
) -> None:
    """A close or a newer read while KiCad answers ends the read; a newer one's stays."""
    reader = SourceSnapshotReader()
    newer = replace(_SOURCE, project_records=("newer rules",))
    calls: list[str] = []

    def acquire(guard: Callable[[], None]) -> SnapshotSource:
        calls.append("board")
        if change == "nested_read":
            _read(reader, newer)
        else:
            getattr(reader, change)()
        guard()
        calls.append("metadata")
        return _SOURCE

    with pytest.raises(SourceSnapshotChanged):
        reader.read(acquire)
    assert calls == ["board"]
    expected = build_snapshot(newer) if change == "nested_read" else None
    assert reader._snapshot == expected


def test_a_read_superseded_at_its_end_is_not_published() -> None:
    """The reader asks once more itself, whether or not ``acquire`` did."""
    reader = SourceSnapshotReader()

    def acquire(_guard: Callable[[], None]) -> SnapshotSource:
        reader.invalidate()
        return _SOURCE

    with pytest.raises(SourceSnapshotChanged):
        reader.read(acquire)
    assert reader._snapshot is None
