"""Exercise source snapshots with real KiCad tuning-pattern generators (#930).

Adapted from chmorgan's tests in #932 to this fixture: a tuning pattern over two
tracks, an empty pattern that KiCad 10 drops on load, and a plain group.
"""

from pathlib import Path
import re
from typing import Any, Optional

import pytest

from impedance.pcbnew_adapter import snapshot_board
from impedance.source_evidence import SourceSnapshotReader, acquire_source_evidence
from kicad_backend.swig.detached import NativeBoardOwner
from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.native_wx_support import isolated_native

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad10_impedance,
    requires_native_plotting,
]
__all__ = ["native_bindings"]

_FIXTURE = (
    Path(__file__).parent / "fixtures/impedance_generators/tuning_patterns.kicad_pcb"
)
_GENERATOR_UUID = "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a31"
_SECOND_GENERATOR_UUID = "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a33"


def _load_fixture(
    pcbnew: Any, path: Path, document: Optional[str] = None
) -> NativeBoardOwner:
    """Load the older native board format without global project ownership."""
    if document is None:
        path.write_bytes(_FIXTURE.read_bytes())
    else:
        path.write_text(document, encoding="utf-8")
    board = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(path), None)
    assert board is not None
    board.SetFileName(str(path))
    return NativeBoardOwner(board, pcbnew.BOARD.__swig_destroy__)


@pytest.mark.parametrize("operation", ["source-evidence", "snapshot"])
def test_native_tuning_generator_can_be_read_for_impedance(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    operation: str,
) -> None:
    """Issue #930: generated traces must not make either source reader fail."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path / "tuning.kicad_pcb") as board:
        assert len(board.Generators()) == 1
        assert len(board.GetTracks()) == 4
        generator = board.ResolveItem(pcbnew.KIID(_GENERATOR_UUID))
        assert isinstance(generator, pcbnew.BOARD_ITEM)
        read = (
            acquire_source_evidence
            if operation == "source-evidence"
            else snapshot_board
        )
        first = read(board, pcbnew)
        assert read(board, pcbnew) == first


def _generator(pcbnew: Any, board: Any, identifier: str = _GENERATOR_UUID) -> Any:
    """Resolve the fixture's native generator without unsupported SWIG casts."""
    item = board.ResolveItem(pcbnew.KIID(identifier))
    assert isinstance(item, pcbnew.BOARD_ITEM)
    return item


def _native_state(pcbnew: Any, board: Any) -> tuple[Any, ...]:
    """Read independent native item values and their owner associations."""
    formatter = pcbnew.PCB_IO_KICAD_SEXPR()
    records = []
    for method in ("GetTracks", "GetFootprints", "GetDrawings", "Zones", "Groups"):
        for item in getattr(board, method)():
            formatter.Format(item)
            records.append(
                (
                    str(item.m_Uuid.AsString()),
                    str(formatter.GetStringOutput(True)),
                    item.GetFlags(),
                    bool(item.thisown),
                    int(item.GetBoard().this),
                    str(item.GetParentGroupId().AsString()),
                )
            )
    generator = _generator(pcbnew, board)
    formatter.Format(generator)
    return (
        tuple(sorted(records)),
        str(formatter.GetStringOutput(True)),
        generator.GetFlags(),
        bool(generator.thisown),
        int(generator.GetBoard().this),
        len(board.Generators()),
        bool(board.thisown),
        board.GetFlags(),
        board.GetTimeStamp(),
        str(board.GetFileName()),
        str(board.GetProject()),
        board.GetDesignSettings().GetBoardThickness(),
        tuple(sorted(board.GetProperties().items())),
        tuple(
            (layer, board.GetLayerName(layer), board.GetLayerType(layer))
            for layer in board.GetEnabledLayers().Seq()
        ),
    )


@pytest.mark.parametrize("change", ["name", "locked", "membership", "member-width"])
def test_native_tuning_generator_unsaved_edits_invalidate_source_reuse(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    change: str,
) -> None:
    """Unchanged collection size cannot hide native generator or copper edits."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    path = tmp_path / "unsaved-tuning.kicad_pcb"
    with _load_fixture(pcbnew, path) as board:
        generator = _generator(pcbnew, board)
        group = pcbnew.Cast_to_PCB_GROUP(generator)
        member = next(track for track in board.GetTracks() if group.ContainsItem(track))
        acquire = lambda: acquire_source_evidence(board, pcbnew)
        build = lambda: snapshot_board(board, pcbnew)
        reader = SourceSnapshotReader()
        try:
            before = acquire()
            original = reader.read(acquire, build, owner_key=(int(board.this),))
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is original
            if change == "name":
                group.SetName('Unsaved pattern with (parentheses) and "quotes"')
            elif change == "locked":
                generator.SetLocked(not generator.IsLocked())
            elif change == "membership":
                group.RemoveItem(member)
                assert not group.ContainsItem(member)
            else:
                member.SetWidth(member.GetWidth() + 1_000)
            assert len(board.Generators()) == 1
            live_state = _native_state(pcbnew, board)
            assert acquire() != before
            expected = build()
            changed = reader.read(acquire, build, owner_key=(int(board.this),))
            assert changed == expected
            assert changed != original
            if change == "member-width":
                assert changed.traces != original.traces
            else:
                assert changed.traces == original.traces
                assert changed.context_digest != original.context_digest
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is changed
            assert reader.statistics.builds == 2
            assert reader.statistics.hits == 2
            assert reader.statistics.fallbacks == 0
            assert _native_state(pcbnew, board) == live_state
            assert path.read_bytes() == _FIXTURE.read_bytes()
        finally:
            reader.close()


def test_native_generator_removal_and_readdition_refresh_source_reuse(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """Removing a pattern, and adding it back, each invalidate the cached source."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path / "removed-tuning.kicad_pcb") as board:
        generator = _generator(pcbnew, board)
        original_ownership = bool(generator.thisown)
        acquire = lambda: acquire_source_evidence(board, pcbnew)
        build = lambda: snapshot_board(board, pcbnew)
        reader = SourceSnapshotReader()
        detached = False
        try:
            original_evidence = acquire()
            original = reader.read(acquire, build, owner_key=(int(board.this),))
            # The convenience Remove() promotes SWIG ownership. Native removal
            # retains this allocation; restore it before its board owner closes.
            board.RemoveNative(generator)
            detached = True
            assert len(board.Generators()) == 0
            assert bool(generator.thisown) == original_ownership
            assert acquire() != original_evidence
            removed = reader.read(acquire, build, owner_key=(int(board.this),))
            assert removed == build()
            assert removed.traces == original.traces
            assert removed.context_digest != original.context_digest
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is removed
            board.AddNative(generator)
            detached = False
            assert len(board.Generators()) == 1
            assert bool(generator.thisown) == original_ownership
            assert acquire() == original_evidence
            restored = reader.read(acquire, build, owner_key=(int(board.this),))
            assert restored == build() == original
            assert restored is not original
            assert reader.statistics.builds == 3
            assert reader.statistics.fallbacks == 0
        finally:
            reader.close()
            if detached:
                board.AddNative(generator)


def _two_pattern_document() -> str:
    """Give two native generators disjoint halves of the fixture's existing copper."""
    document = _FIXTURE.read_text(encoding="utf-8")
    # The populated pattern comes first; its record closes at the first line
    # indented one level.
    start = document.index("\n\t(generated\n")
    end = document.index("\n\t)", start) + len("\n\t)")
    pattern = document[start:end]
    assert _GENERATOR_UUID in pattern
    match = re.search(r"\(members\s+([^)]*)\)", pattern)
    assert match is not None
    identifiers = match.group(1).split()
    midpoint = len(identifiers) // 2
    assert midpoint > 0
    patterns = []
    for identifier, members in (
        (_GENERATOR_UUID, identifiers[:midpoint]),
        (_SECOND_GENERATOR_UUID, identifiers[midpoint:]),
    ):
        generated = re.sub(
            r"\(members\s+[^)]*\)",
            "(members " + " ".join(members) + ")",
            pattern,
            count=1,
        )
        patterns.append(generated.replace(_GENERATOR_UUID, identifier))
    return document[:start] + "".join(patterns) + document[end:]


def test_native_multiple_patterns_keep_each_generators_evidence_fresh(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """An empty sibling cannot hide edits to the remaining populated pattern."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    path = tmp_path / "multiple-tuning.kicad_pcb"
    with _load_fixture(pcbnew, path, _two_pattern_document()) as board:
        assert len(board.Generators()) == 2
        first = pcbnew.Cast_to_PCB_GROUP(_generator(pcbnew, board))
        second = pcbnew.Cast_to_PCB_GROUP(
            _generator(pcbnew, board, _SECOND_GENERATOR_UUID)
        )
        file_bytes = path.read_bytes()
        acquire = lambda: acquire_source_evidence(board, pcbnew)
        build = lambda: snapshot_board(board, pcbnew)
        reader = SourceSnapshotReader()
        try:
            previous_evidence = acquire()
            previous = reader.read(acquire, build, owner_key=(int(board.this),))
            for group in (first, second):
                group.SetName("Changed " + str(group.m_Uuid.AsString()))
                assert acquire() != previous_evidence
                changed = reader.read(acquire, build, owner_key=(int(board.this),))
                assert changed == build()
                assert changed.context_digest != previous.context_digest
                assert changed.traces == previous.traces
                previous, previous_evidence = changed, acquire()
            second.RemoveAll()
            mixed = reader.read(acquire, build, owner_key=(int(board.this),))
            assert mixed == build()
            assert mixed.context_digest != previous.context_digest
            mixed_evidence = acquire()
            first.SetName("Changed while sibling is empty")
            assert len(board.Generators()) == 2
            assert acquire() != mixed_evidence
            changed = reader.read(acquire, build, owner_key=(int(board.this),))
            assert changed == build()
            assert changed.context_digest != mixed.context_digest
            assert changed.traces == mixed.traces
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is changed
            assert reader.statistics.builds == 5
            assert reader.statistics.fallbacks == 0
            assert path.read_bytes() == file_bytes
        finally:
            reader.close()


def test_native_empty_tuning_pattern_becomes_fresh_when_repopulated(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """Native omission of an empty pattern must not cache its later populated state."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path / "empty-tuning.kicad_pcb") as board:
        group = pcbnew.Cast_to_PCB_GROUP(_generator(pcbnew, board))
        members = tuple(
            track for track in board.GetTracks() if group.ContainsItem(track)
        )
        assert members
        acquire = lambda: acquire_source_evidence(board, pcbnew)
        build = lambda: snapshot_board(board, pcbnew)
        reader = SourceSnapshotReader()
        try:
            original_evidence = acquire()
            original = reader.read(acquire, build, owner_key=(int(board.this),))
            group.RemoveAll()
            assert len(board.Generators()) == 1
            assert not any(group.ContainsItem(member) for member in members)
            empty_state = _native_state(pcbnew, board)
            empty_evidence = acquire()
            assert empty_evidence != original_evidence
            empty = reader.read(acquire, build, owner_key=(int(board.this),))
            assert empty == build()
            assert empty.traces == original.traces
            assert empty.context_digest != original.context_digest
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is empty
            assert _native_state(pcbnew, board) == empty_state
            for member in members:
                group.AddItem(member)
            assert len(board.Generators()) == 1
            assert all(group.ContainsItem(member) for member in members)
            populated_state = _native_state(pcbnew, board)
            assert acquire() == original_evidence
            restored = reader.read(acquire, build, owner_key=(int(board.this),))
            assert restored == build() == original
            assert restored is not original
            assert reader.statistics.builds == 3
            assert reader.statistics.fallbacks == 0
            assert _native_state(pcbnew, board) == populated_state
        finally:
            reader.close()


def test_native_older_tuning_pattern_reopen_matches_native_persisted_state(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """Reopen locked members with KiCad's default name after saving an older board."""
    if isolated_native(request, "KICAD_GENERATOR_SNAPSHOT_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    path = tmp_path / "reopened-tuning.kicad_pcb"
    with _load_fixture(pcbnew, path) as board:
        generator = _generator(pcbnew, board)
        group = pcbnew.Cast_to_PCB_GROUP(generator)
        native_name = str(group.GetName())
        group.SetName("Saved tuning pattern")
        generator.SetLocked(True)
        member = next(track for track in board.GetTracks() if group.ContainsItem(track))
        group.RemoveItem(member)
        expected_members = tuple(
            sorted(
                str(track.m_Uuid.AsString())
                for track in board.GetTracks()
                if group.ContainsItem(track)
            )
        )
        assert expected_members
        original = snapshot_board(board, pcbnew)
        pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(path), board)
        persisted = snapshot_board(board, pcbnew)
        assert persisted == original
        assert group.GetName() == "Saved tuning pattern"
        saved_bytes = path.read_bytes()
        assert b'(name "Saved tuning pattern")' in saved_bytes
        # KiCad reads the saved name but recreates tuning patterns with their
        # native display name. Derive the complete expected reopened state
        # without resaving, while retaining lock and membership changes.
        group.SetName(native_name)
        expected_reopened = snapshot_board(board, pcbnew)
        assert expected_reopened.context_digest != persisted.context_digest
        assert expected_reopened.traces == persisted.traces
        assert path.read_bytes() == saved_bytes
        generator = group = member = None
    assert saved_bytes != _FIXTURE.read_bytes()
    loaded = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(path), None)
    assert loaded is not None
    with NativeBoardOwner(loaded, pcbnew.BOARD.__swig_destroy__) as board:
        loaded = None
        generator = _generator(pcbnew, board)
        group = pcbnew.Cast_to_PCB_GROUP(generator)
        assert group.GetName() == native_name
        assert generator.IsLocked()
        assert (
            tuple(
                sorted(
                    str(track.m_Uuid.AsString())
                    for track in board.GetTracks()
                    if group.ContainsItem(track)
                )
            )
            == expected_members
        )
        acquire = lambda: acquire_source_evidence(board, pcbnew)
        build = lambda: snapshot_board(board, pcbnew)
        reader = SourceSnapshotReader()
        try:
            reopened = reader.read(acquire, build, owner_key=(int(board.this),))
            assert reopened == build() == expected_reopened
            assert reader.read(acquire, build, owner_key=(int(board.this),)) is reopened
            assert reader.statistics.builds == 1
            assert reader.statistics.hits == 1
            assert reader.statistics.fallbacks == 0
            assert path.read_bytes() == saved_bytes
        finally:
            reader.close()
