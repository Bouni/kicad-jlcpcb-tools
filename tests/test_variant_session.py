"""Captured operations use native identity and stay independent of edit focus."""
# ruff: noqa: D103

from pathlib import Path
from typing import Any

import pytest

from .variant_data_support import _native_session, session_module
from .variant_native_support import (
    KICAD_FP_DNP,
    KICAD_FP_JUST_ADDED,
    Footprint,
    backend_api,
    native,
)


def test_assignment_requires_explicit_nonempty_single_variant_batch(
    tmp_path: Path,
) -> None:
    _, session, _, _, _ = _native_session(tmp_path)
    for targets in (
        (),
        tuple(session.snapshot.target("component-1", name) for name in ("A", "B")),
    ):
        with pytest.raises(session_module.VariantSessionError, match="one variant"):
            session.begin_assignment(targets)


@pytest.mark.parametrize("existing_record", [False, True])
def test_partial_native_write_failure_recovers_original_state_and_allows_retry(
    tmp_path: Path,
    existing_record: bool,
) -> None:
    _, session, _, _, board = _native_session(tmp_path)
    if not existing_record:
        board.parts[0].DeleteVariant("A")
        session.refresh()
    original_flags = KICAD_FP_DNP | KICAD_FP_JUST_ADDED | 128
    board.parts[0].SetAttributes(original_flags)
    second = Footprint(board, "component-2", "R2")
    board.parts.append(second)
    captured = session.refresh()
    second.fail_field = "Value"
    edits = (
        native.VariantEdit(captured.target("component-1", ""), (("pop", True),)),
        native.VariantEdit(captured.target("component-1", "A"), (("lcsc", "C999"),)),
        native.VariantEdit(captured.target("component-2", ""), (("value", "22k"),)),
    )
    with pytest.raises(native.NativeVariantError, match="restored"):
        session.apply(edits)
    assert session.reliable
    assert session.snapshot.components == captured.components
    assert second.fields["Value"] == "10k"
    assert board.parts[0].GetAttributes() == original_flags
    assert bool(board.parts[0].GetVariant("A")) is existing_record
    session.apply(edits)
    assert session.snapshot.get("component-1", "A").lcsc == "C999"


def test_failed_rollback_blocks_editing_generation_and_refresh(
    tmp_path: Path,
) -> None:
    _, session, _, adapter, board = _native_session(tmp_path)

    def fail(_variant: Any) -> None:
        raise RuntimeError("setter failed")

    board.parts[0].SetVariant = fail
    with pytest.raises(native.NativeVariantError, match="recovery is incomplete"):
        session.apply(
            (
                native.VariantEdit(
                    session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
                ),
            )
        )
    assert adapter.lock.reason == backend_api.BOARD_UNRESTORED
    assert not session.reliable
    for action in (
        session.begin_generation,
        lambda: session.apply(()),
        session.refresh,
    ):
        with pytest.raises(backend_api.BoardChanged, match="could not be restored"):
            action()


def test_generation_blocks_mutations_and_detects_assembly_changes_not_timestamps(
    tmp_path: Path,
) -> None:
    _, session, _, _, board = _native_session(tmp_path)
    source, name = session.begin_generation()
    assert source is session.snapshot and name == "A"
    for action in (lambda: session.set_output_variant("B"), lambda: session.apply(())):
        with pytest.raises(session_module.VariantSessionError, match="generation"):
            action()
    board.current = "B"
    board.GetTimeStamp = lambda: 12345
    session.validate_generation()
    board.parts[0].GetVariant("B").SetFieldValue("LCSC", "C777")
    with pytest.raises(session_module.VariantSessionError, match="changed"):
        session.validate_generation()
    session.end_generation()
    session.refresh()
    session.set_output_variant("B")
    assert session.begin_generation()[1] == "B"


@pytest.mark.parametrize("change", ["save_as", "closed"])
def test_save_as_invalidates_captured_assignment(tmp_path: Path, change: str) -> None:
    """A board saved under another name, or none open, refuses the matrix for good."""
    _, session, _, _, board = _native_session(tmp_path)
    context = session.begin_assignment((session.snapshot.target("component-1", "A"),))
    if change == "save_as":
        board.filename = tmp_path / "renamed.kicad_pcb"
    else:
        session.get_board = lambda: None
    with pytest.raises(session_module.VariantSessionError) as raised:
        session.accept_assignment(context)
    assert str(raised.value) == backend_api.BOARD_REPLACED
    assert not session.reliable
    assert session._assignment is None
    assert session.lock.reason == backend_api.BOARD_REPLACED
    with pytest.raises(backend_api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.refresh()


def test_a_lock_tripped_by_the_window_stops_the_matrix(tmp_path: Path) -> None:
    """The lock is the window's too: once it trips, the matrix refuses the board.

    A refresh cannot bring the projection back, and nothing is written.
    """
    _, session, _, _, board = _native_session(tmp_path)
    edit = native.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    session.lock.trip(backend_api.BOARD_UNREAD)

    for action in (
        session.refresh,
        lambda: session.edits_needed((edit,)),
        lambda: session.apply((edit,)),
        session.begin_generation,
    ):
        with pytest.raises(backend_api.BoardChanged) as raised:
            action()
        assert str(raised.value) == backend_api.BOARD_UNREAD
    assert not session.reliable and not board.modified


def test_preflight_checks_raw_changes_without_mutating_native_state(
    tmp_path: Path,
) -> None:
    _, session, _, _, board = _native_session(tmp_path)
    before = session.snapshot
    state = before.get("component-1", "A")
    unchanged = native.VariantEdit(
        before.target("component-1", "A"), (("lcsc", state.lcsc),)
    )
    changed = native.VariantEdit(before.target("component-1", "A"), (("lcsc", "C999"),))
    assert session.edits_needed((unchanged,)) is False
    assert session.edits_needed((changed,)) is True
    assert session.snapshot is before
    assert not board.modified
    assert board.parts[0].GetVariant("A").GetFieldValue("LCSC") == state.lcsc


@pytest.mark.parametrize("blocked_by", ["generation", "unreliable", "save_as"])
def test_preflight_rejects_session_that_cannot_edit(
    tmp_path: Path, blocked_by: str
) -> None:
    _, session, _, _, board = _native_session(tmp_path)
    if blocked_by == "generation":
        session.begin_generation()
    elif blocked_by == "unreliable":
        session.reliable = False
    else:
        board.filename = tmp_path / "renamed.kicad_pcb"
    with pytest.raises(session_module.VariantSessionError):
        session.edits_needed(())
    assert not board.modified


def test_preflight_stale_target_refreshes_projection_without_writing(
    tmp_path: Path,
) -> None:
    _, session, _, _, board = _native_session(tmp_path)
    edit = native.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    board.parts[0].GetVariant("A").SetFieldValue("LCSC", "C777")
    with pytest.raises(native.StaleVariantTarget):
        session.edits_needed((edit,))
    assert session.reliable
    assert session.snapshot.get("component-1", "A").lcsc == "C777"
    assert not board.modified


@pytest.mark.parametrize("recovers", [False, True])
def test_preflight_snapshot_failure_tracks_recovery_like_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovers: bool
) -> None:
    _, session, _, adapter, board = _native_session(tmp_path)
    read = adapter.snapshot
    calls = 0

    def failing_read() -> native.BoardVariantSnapshot:
        nonlocal calls
        calls += 1
        if calls == 1 or not recovers:
            raise native.NativeVariantError("snapshot failed")
        return read()

    monkeypatch.setattr(adapter, "snapshot", failing_read)
    with pytest.raises(native.NativeVariantError, match="snapshot failed"):
        session.edits_needed(())
    assert session.reliable is recovers
    assert calls == 2
    assert not board.modified
