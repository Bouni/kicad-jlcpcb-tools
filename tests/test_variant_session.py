"""Captured operations use native identity and stay independent of edit focus."""
# ruff: noqa: D103

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .variant_data_support import (
    SavedNativeBoard,
    _native_session,
    app_session,
    session_module,
)
from .variant_native_support import (
    KICAD_FP_DNP,
    KICAD_FP_JUST_ADDED,
    Footprint,
    assembly,
    backend_api,
    swig_doubles,
)


def test_assignment_requires_explicit_nonempty_single_variant_batch(
    tmp_path: Path,
) -> None:
    _, session, _, _ = _native_session(tmp_path)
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
    _, session, _, board = _native_session(tmp_path)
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
        assembly.VariantEdit(captured.target("component-1", ""), (("pop", True),)),
        assembly.VariantEdit(captured.target("component-1", "A"), (("lcsc", "C999"),)),
        assembly.VariantEdit(captured.target("component-2", ""), (("value", "22k"),)),
    )
    with pytest.raises(
        backend_api.EditRejected, match="simulated partial native failure"
    ):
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
    _, session, _, board = _native_session(tmp_path)
    write = board.parts[0].SetVariant
    calls: list[Any] = []

    def write_once_then_fail(variant: Any) -> None:
        if not calls:
            write(variant)
        calls.append(variant)
        raise RuntimeError("setter failed")

    board.parts[0].SetVariant = write_once_then_fail
    with pytest.raises(backend_api.EditRecoveryFailed):
        session.apply(
            (
                assembly.VariantEdit(
                    session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
                ),
            )
        )
    assert session.lock.reason == backend_api.EDIT_RECOVERY_FAILED
    assert not session.reliable
    for action in (
        session.begin_generation,
        lambda: session.apply(()),
        session.refresh,
    ):
        with pytest.raises(backend_api.BoardChanged, match="recovery failed"):
            action()


def test_generation_blocks_mutations_and_detects_assembly_changes_not_timestamps(
    tmp_path: Path,
) -> None:
    _, session, _, board = _native_session(tmp_path)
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


def test_a_part_trading_places_with_artwork_stops_a_variants_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both share R1, so only who is where tells the board from the captured one."""
    _, session, _, board = _native_session(tmp_path)
    part, drawing = board.parts[0], Footprint(board, "drawing", "R1")
    del drawing.fields["LCSC"]
    monkeypatch.setattr(drawing, "Pads", list)
    monkeypatch.setattr(part, "Pads", list)
    board.parts.append(drawing)
    here, there = (SimpleNamespace(x=x, y=0) for x in (10_000_000, 20_000_000))
    for places in ((here, there), (there, here)):
        for footprint, place in zip((part, drawing), places):
            monkeypatch.setattr(footprint, "GetPosition", lambda place=place: place)
        if places == (here, there):
            session.refresh()
            session.begin_generation()
            session.validate_generation()

    with pytest.raises(session_module.VariantSessionError, match="changed"):
        session.validate_generation()


def test_a_generation_check_returns_the_very_read_it_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The placements fabrication compares come from the board that passed."""
    _, session, _, _ = _native_session(tmp_path)
    session.begin_generation()
    read_board, reads = session.board_session.read_board, []

    def recording() -> Any:
        reads.append(read_board())
        return reads[-1]

    monkeypatch.setattr(session.board_session, "read_board", recording)
    checked = session.validate_generation()
    assert [checked is read for read in reads] == [True]


@pytest.mark.parametrize("change", ["save_as", "closed"])
def test_save_as_invalidates_captured_assignment(tmp_path: Path, change: str) -> None:
    """A board saved under another name, or none open, refuses the matrix for good."""
    _, session, _, board = _native_session(tmp_path)
    context = session.begin_assignment((session.snapshot.target("component-1", "A"),))
    if change == "save_as":
        board.filename = tmp_path / "renamed.kicad_pcb"
    else:
        session.board_session.backend._pcbnew.GetBoard = lambda: None
    reason = (
        backend_api.BOARD_REPLACED
        if change == "save_as"
        else "The PCB editor no longer has an open board"
    )
    with pytest.raises(backend_api.BoardChanged) as raised:
        session.accept_assignment(context)
    assert str(raised.value) == reason
    assert not session.reliable
    assert session._assignment is None
    assert session.lock.reason == reason
    with pytest.raises(backend_api.BoardChanged) as again:
        session.refresh()
    assert str(again.value) == reason


def test_a_lock_tripped_by_the_window_stops_the_matrix(tmp_path: Path) -> None:
    """The lock is the window's too: once it trips, the matrix refuses the board.

    A refresh cannot bring the projection back, and nothing is written.
    """
    _, session, _, board = _native_session(tmp_path)
    edit = assembly.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    session.lock.trip(backend_api.BOARD_UNREAD)

    for action in (
        session.refresh,
        lambda: session.apply((edit,)),
        session.begin_generation,
    ):
        with pytest.raises(backend_api.BoardChanged) as raised:
            action()
        assert str(raised.value) == backend_api.BOARD_UNREAD
    assert not session.reliable and not board.modified


def test_a_batch_that_changes_nothing_is_not_written(tmp_path: Path) -> None:
    """Giving a variant the text it already holds marks nothing modified."""
    _, session, _, board = _native_session(tmp_path)
    before = session.snapshot
    state = before.get("component-1", "A")
    unchanged = assembly.VariantEdit(
        before.target("component-1", "A"), (("lcsc", state.lcsc),)
    )

    after = session.apply((unchanged,))

    assert after.components == before.components
    assert not board.modified
    assert board.parts[0].GetVariant("A").fields["LCSC"] == state.lcsc


def test_a_matrix_write_hands_the_backend_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The label the matrix gives a write is the one the backend writes under."""
    _, session, _, _board = _native_session(tmp_path)
    labels = []
    write = session.board_session.write

    def recording(label: str, edits: Any, check: Any = None) -> Any:
        labels.append(label)
        return write(label, edits, check=check)

    monkeypatch.setattr(session.board_session, "write", recording)
    target = session.snapshot.target("component-1", "A")

    session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),), "paste")

    assert labels == ["paste"]
    assert session.snapshot.get("component-1", "A").lcsc == "C999"


def test_a_board_unreadable_after_a_write_says_the_write_was_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing waits for a good read, and the error says the change is on the board."""
    _, session, _, board = _native_session(tmp_path)
    write = session.board_session.write
    read = session_module.assembly_snapshot
    written: list[str] = []

    def writing(label: str, edits: Any, check: Any = None) -> Any:
        board = write(label, edits, check=check)
        written.append(label)
        return board

    def reading(snapshot: Any, board_id: str) -> Any:
        if written:
            raise assembly.NativeVariantError("unreadable")
        return read(snapshot, board_id)

    monkeypatch.setattr(session.board_session, "write", writing)
    monkeypatch.setattr(session_module, "assembly_snapshot", reading)
    target = session.snapshot.target("component-1", "A")

    with pytest.raises(
        session_module.ReadAfterWriteFailed, match="was written.*unreadable"
    ):
        session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))

    assert not session.reliable
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C999"
    with pytest.raises(session_module.VariantSessionError, match="unavailable"):
        session.require_editable()


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (
            backend_api.EditRejected("Writing R1 failed: refused."),
            "Unable to paste: Writing R1 failed: refused.",
        ),
        (backend_api.StaleTarget("R1 changed."), "Unable to paste: R1 changed."),
        (backend_api.BoardChanged("The PCB was closed."), "The PCB was closed."),
        (backend_api.BoardUnread("The edit landed."), "The edit landed."),
        (backend_api.EditRecoveryFailed("Recovery failed."), "Recovery failed."),
    ],
)
def test_a_failed_write_is_headed_by_its_action_unless_the_board_is_untrusted(
    error: Exception, text: str
) -> None:
    """Both views word a failed write alike; a lost board keeps its own words."""
    assert app_session.failure_text(error, "paste") == text


@pytest.mark.parametrize("blocked_by", ["generation", "unreliable", "save_as"])
def test_a_session_that_cannot_edit_writes_nothing(
    tmp_path: Path, blocked_by: str
) -> None:
    _, session, _, board = _native_session(tmp_path)
    edit = assembly.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    if blocked_by == "generation":
        session.begin_generation()
    elif blocked_by == "unreliable":
        session.reliable = False
    else:
        board.filename = tmp_path / "renamed.kicad_pcb"
    refused = (
        backend_api.BoardChanged
        if blocked_by == "save_as"
        else session_module.VariantSessionError
    )
    with pytest.raises(refused):
        session.apply((edit,))
    assert not board.modified


def test_a_stale_target_refreshes_the_projection_without_writing(
    tmp_path: Path,
) -> None:
    _, session, _, board = _native_session(tmp_path)
    edit = assembly.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    board.parts[0].GetVariant("A").SetFieldValue("LCSC", "C777")
    with pytest.raises(backend_api.StaleTarget):
        session.apply((edit,))
    assert session.reliable
    assert session.snapshot.get("component-1", "A").lcsc == "C777"
    assert not board.modified


@pytest.mark.parametrize("recovers", [False, True])
def test_a_failed_read_before_writing_tracks_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovers: bool
) -> None:
    """A read that fails stops the batch; the matrix is usable again once it reads."""
    _, session, _, board = _native_session(tmp_path)
    edit = assembly.VariantEdit(
        session.snapshot.target("component-1", "A"), (("lcsc", "C999"),)
    )
    read = session.board_session.read_board
    calls = 0

    def failing_read() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1 or not recovers:
            raise RuntimeError("snapshot failed")
        return read()

    monkeypatch.setattr(session.board_session, "read_board", failing_read)
    with pytest.raises(RuntimeError, match="snapshot failed"):
        session.apply((edit,))
    assert session.reliable is recovers
    assert calls == 2
    assert not board.modified


def test_variant_fields_are_each_variants_overrides_over_the_default(
    tmp_path: Path,
) -> None:
    """An override, even an empty one, wins; other Default fields show through."""
    board = SavedNativeBoard(tmp_path)
    fp = board.parts[0]
    fp.fields.update({"MPN": "LM358DR", "PART NUMBER": "ACME-0042"})
    overrides = fp.AddVariant("A")
    overrides.SetFieldValue("MPN", "LM358DT")
    overrides.SetFieldValue("PART NUMBER", "")
    overrides.SetFieldValue("Manufacturer Part", "LM358DT")
    _, session, _, _ = _native_session(tmp_path, board)
    targets = [session.snapshot.target("component-1", name) for name in ("", "A", "B")]

    default, named, inherited = (
        dict(fields) for fields in session.variant_fields(targets)
    )

    assert default == inherited == fp.fields
    assert named == {
        **fp.fields,
        "MPN": "LM358DT",
        "PART NUMBER": "",
        "Manufacturer Part": "LM358DT",
    }
    for name, text in named.items():
        assert fp.GetFieldValueForVariant("A", name) == text
    assert not board.modified


def test_variant_fields_reject_a_component_the_board_lost(tmp_path: Path) -> None:
    """A target captured before its footprint was deleted cannot be read."""
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    board.parts.clear()

    with pytest.raises(assembly.StaleVariantTarget, match="no longer exists"):
        session.variant_fields([target])


class _SecondField:
    """A second field with a name the footprint already has, as KiCad's dialog allows."""

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self.text = text

    def GetName(self) -> str:
        return self.name

    def GetText(self) -> str:
        return self.text

    def IsVisible(self) -> bool:
        return False


def _hold_twice(footprint: Footprint, name: str, text: str) -> _SecondField:
    """Give ``footprint`` a second field named ``name``, after its own."""
    second = _SecondField(name, text)
    fields = footprint.GetFields
    footprint.GetFields = lambda: [*fields(), second]  # type: ignore[method-assign]
    return second


REPEATED_LCSC = (
    'R1 has more than one field named "LCSC". KiCad reads the first and keeps '
    "the last when the board is reopened, so the variant matrix can't tell which "
    "one the footprint holds. Remove the extra field from the footprint, save, "
    "and reopen JLCPCB Tools."
)


def test_a_footprint_holding_its_part_number_twice_refuses_the_matrix(
    tmp_path: Path,
) -> None:
    """The matrix names the footprint, the field and the fix instead of opening."""
    board = SavedNativeBoard(tmp_path)
    board.parts[0].SetField("LCSC", "C100")
    board.parts[0].AddVariant("A").SetFieldValue("LCSC", "C200")
    _hold_twice(board.parts[0], "LCSC", "C900")
    with pytest.raises(assembly.NativeVariantError) as refused:
        _native_session(tmp_path, board)
    assert str(refused.value) == REPEATED_LCSC


@pytest.mark.parametrize("action", ["default", "use_base", "generate"])
def test_a_part_number_held_twice_after_opening_stops_edits_and_generation(
    tmp_path: Path, action: str
) -> None:
    """Neither copy, nor the variant's own number, changes once the board is refused."""
    _, session, _, board = _native_session(tmp_path)
    edits = {
        "default": assembly.VariantEdit(
            session.snapshot.target("component-1", ""), (("lcsc", "C555"),)
        ),
        "use_base": assembly.VariantEdit(
            session.snapshot.target("component-1", "A"), use_base=("lcsc",)
        ),
    }
    second = _hold_twice(board.parts[0], "LCSC", "C900")
    with pytest.raises(assembly.NativeVariantError) as refused:
        if action == "generate":
            session.begin_generation()
        else:
            session.apply((edits[action],))
    assert str(refused.value) == REPEATED_LCSC
    assert board.parts[0].fields["LCSC"] == "C100"
    assert second.text == "C900"
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C200"
    assert not session.reliable
    assert not session.generating


def test_a_store_that_finds_the_board_saved_as_refuses_it_for_good(
    tmp_path: Path,
) -> None:
    """The store admits the open board to the lock, so a rename it finds trips the lock.

    Putting the name back does not bring the board back: the matrix
    refreshes nothing and writes nothing until JLCPCB Tools is reopened.
    """
    _, session, store, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    original = board.filename
    board.filename = tmp_path / "renamed.kicad_pcb"
    with pytest.raises(backend_api.BoardChanged) as raised:
        store.assembly_rows(session.snapshot, "A")
    assert str(raised.value) == backend_api.BOARD_REPLACED
    assert session.lock.reason == backend_api.BOARD_REPLACED
    board.filename = original
    with pytest.raises(backend_api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.refresh()
    with pytest.raises(backend_api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C200"


def test_a_store_asks_the_lock_before_the_board(tmp_path: Path) -> None:
    """Once the lock is tripped, the store refuses with its reason and reads nothing."""
    _, session, store, _ = _native_session(tmp_path)
    session.lock.trip(backend_api.BOARD_UNREAD)
    store.backend._pcbnew.GetBoard = lambda: pytest.fail("the board was read")
    with pytest.raises(backend_api.BoardChanged) as raised:
        store.get_display_preferences()
    assert str(raised.value) == backend_api.BOARD_UNREAD


def test_a_variant_given_a_record_of_its_own_stales_edits_made_before(
    tmp_path: Path,
) -> None:
    """A record fixes the variant's flags, even ones it sets to the footprint's own.

    Before, the variant's flags followed the footprint's; after, they don't,
    so an edit made from the earlier read is refused.
    """
    board = SavedNativeBoard(tmp_path)
    _, session, _, board = _native_session(tmp_path, board)
    before = session.snapshot.target("component-1", "A")
    session.apply((assembly.VariantEdit(before, (("bom", True),)),))
    assert board.parts[0].GetVariant("A") is not None
    assert session.snapshot.get("component-1", "A").bom
    assert session.snapshot.target("component-1", "A") != before
    with pytest.raises(backend_api.StaleTarget):
        session.apply((assembly.VariantEdit(before, (("pop", False),)),))
    assert not board.parts[0].GetVariant("A").GetDNP()


def _reshape(footprint: Footprint, change: str) -> None:
    """Give ``footprint`` a third pad, move it or turn it, keeping its UUID, package and fields."""
    if change == "pads":
        pads = [swig_doubles.Pad(str(number)) for number in (1, 2, 3)]
        footprint.Pads = lambda: pads  # type: ignore[method-assign]
    elif change == "moved":
        footprint.GetPosition = lambda: SimpleNamespace(x=15_000_000, y=20_000_000)  # type: ignore[method-assign]
    else:
        footprint.GetOrientationDegrees = lambda: 180.0  # type: ignore[method-assign]


@pytest.mark.parametrize("change", ["pads", "moved", "rotated"])
def test_an_edit_made_before_its_footprint_changed_pads_or_place_is_refused(
    tmp_path: Path, change: str
) -> None:
    """The part was chosen for the pads and placement the matrix showed then.

    The variant keeps its number, and the edit goes through once made again
    from the matrix as it now reads.
    """
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    _reshape(board.parts[0], change)
    session.refresh()
    with pytest.raises(backend_api.StaleTarget):
        session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C200"
    again = session.snapshot.target("component-1", "A")
    session.apply((assembly.VariantEdit(again, (("lcsc", "C999"),)),))
    assert session.snapshot.get("component-1", "A").lcsc == "C999"


def _before_the_write(monkeypatch: pytest.MonkeyPatch, session: Any, step: Any) -> None:
    """Run ``step`` inside KiCad's action wrapper, just before the batch is written."""

    def commit(write: Any) -> None:
        step()
        write()

    monkeypatch.setattr(session.board_session.backend, "_commit", commit)


@pytest.mark.parametrize("change", ["pads", "moved", "rotated"])
def test_a_footprint_that_changes_inside_the_undo_step_is_not_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    """The matrix's targets are checked again inside the step, before the first setter."""
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    _before_the_write(monkeypatch, session, lambda: _reshape(board.parts[0], change))
    with pytest.raises(backend_api.StaleTarget):
        session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C200"


def test_a_lock_tripped_inside_the_undo_step_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Save As found inside the step stops the write, though the name is put back."""
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    original = board.filename

    def saved_as() -> None:
        board.filename = tmp_path / "renamed.kicad_pcb"
        with pytest.raises(backend_api.BoardChanged):
            session.board_session.read_board()
        board.filename = original

    _before_the_write(monkeypatch, session, saved_as)
    with pytest.raises(backend_api.BoardChanged):
        session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))
    assert board.parts[0].GetVariant("A").GetFields()["LCSC"] == "C200"


def test_an_edit_in_one_variant_survives_a_change_to_another(tmp_path: Path) -> None:
    """A target quotes its own variant and the footprint, not the board's other variants."""
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    board.parts[0].GetVariant("B").SetFieldValue("LCSC", "C301")
    session.refresh()
    session.apply((assembly.VariantEdit(target, (("lcsc", "C999"),)),))
    assert session.snapshot.get("component-1", "A").lcsc == "C999"
    assert session.snapshot.get("component-1", "B").lcsc == "C301"


def test_variant_fields_reject_a_variant_the_board_lost(tmp_path: Path) -> None:
    """A target captured in a variant the board has since dropped cannot be read."""
    _, session, _, board = _native_session(tmp_path)
    target = session.snapshot.target("component-1", "A")
    board.names.remove("A")

    with pytest.raises(assembly.StaleVariantTarget, match="Variant is unavailable"):
        session.variant_fields([target])
