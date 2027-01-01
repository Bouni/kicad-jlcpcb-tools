"""The session reads and writes the board, and reports what goes wrong once."""

from collections.abc import Callable
from dataclasses import replace
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from .app_support import app

__all__ = ["app"]


def _edit(app: SimpleNamespace, component: Any, **operations: Any) -> Any:
    """Edit a footprint's own fields and flags from the footprint read."""
    return app.api.ComponentEdit(component.key, component.revision, **operations)


def test_the_session_holds_the_board_it_last_read(app: SimpleNamespace) -> None:
    """A lookup answers from the held snapshot; a read replaces it."""
    session = app.session(app.fake.component("R1"))

    first = session.held_board()
    assert session.backend.reads == 1
    assert session.held_board() is first
    assert session.backend.reads == 1
    second = session.read_board()
    assert session.board is second is not first


def test_another_board_is_refused_and_the_held_snapshot_kept(
    app: SimpleNamespace,
) -> None:
    """The board token must stay the one the session was opened for.

    A read that finds another board trips the lock: the board is refused
    for that reason from then on, closed since or back again.
    """
    session = app.session(app.fake.component("R1"))
    held = session.read_board()
    session.backend.board = app.fake.board_info(token="another-board")

    with pytest.raises(app.api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.read_board()
    with pytest.raises(app.api.BoardChanged):
        session.held_board()
    assert session.board is held
    for board in (None, app.fake.board_info()):
        session.backend.board = board
        with pytest.raises(app.api.BoardChanged) as raised:
            session.check_board()
        assert str(raised.value) == app.api.BOARD_REPLACED


def test_another_boards_placeholders_are_not_counted(app: SimpleNamespace) -> None:
    """Their number decides how this board is ordered."""
    session = app.session(app.fake.component("R1"))
    session.backend.count_order_number_placeholders = MagicMock()
    session.backend.board = app.fake.board_info(token="another-board")

    with pytest.raises(app.api.BoardChanged):
        session.count_order_number_placeholders()
    session.backend.count_order_number_placeholders.assert_not_called()


def test_a_closed_board_is_refused_until_the_plugin_is_reopened(
    app: SimpleNamespace,
) -> None:
    """A check that finds no board trips the lock, so its return is refused too."""
    session = app.session(app.fake.component("R1"))
    session.backend.board = None

    for _ in range(2):
        with pytest.raises(app.api.BoardChanged, match="no longer has an open board"):
            session.read_board()
        session.backend.board = app.fake.board_info()
    assert session.lock.reason == "The PCB editor no longer has an open board"


def test_the_windows_check_sees_the_board_the_lock_admitted(
    app: SimpleNamespace,
) -> None:
    """The backend names the board once, for the lock and then the window's check.

    Another board is refused without asking the window.
    """
    session = app.session(app.fake.component("R1"))
    info = session.backend.info
    named: list[Any] = []
    checked: list[Any] = []

    def name(guard: Any) -> Any:
        named.append(info(guard))
        return named[-1]

    session.backend.info = name
    session._check = checked.append

    session.check_board()
    assert len(named) == 1
    assert checked == named
    session.backend.board = app.fake.board_info(token="another-board")
    with pytest.raises(app.api.BoardChanged, match="replaced"):
        session.check_board()
    assert len(checked) == 1


@pytest.mark.parametrize("stop_at", [1, 2])
def test_a_caller_that_stops_the_board_check_leaves_the_board_trusted(
    app: SimpleNamespace, stop_at: int
) -> None:
    """The caller's guard says the caller is gone, which says nothing of the board.

    The check ends with the guard's error before the window is asked, and
    the board is still there for everyone else.
    """
    session = app.session(app.fake.component("R1"))
    checked: list[Any] = []
    session._check = checked.append
    calls = 0

    def guard() -> None:
        nonlocal calls
        calls += 1
        if calls == stop_at:
            raise RuntimeError("the caller closed")

    with pytest.raises(RuntimeError, match="the caller closed"):
        session.check_board(guard)
    assert calls == stop_at and checked == []
    assert not session.lock.tripped
    session.check_board()
    assert len(checked) == 1


def test_a_lock_tripped_elsewhere_stops_reads_and_edits(
    app: SimpleNamespace,
) -> None:
    """The lock is shared: once the matrix trips it, the session refuses too.

    It refuses in the lock's words, before it looks at the board.
    """
    session = app.session(app.fake.component("R1"))
    (r1,) = session.read_board().components
    session.lock.trip(app.api.EDIT_RECOVERY_FAILED)
    session.backend.info = lambda _guard: pytest.fail("the board was looked at")

    with pytest.raises(app.api.BoardChanged) as raised:
        session.read_board()
    assert str(raised.value) == app.api.EDIT_RECOVERY_FAILED
    assert not session.apply(
        "toggle", [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    )
    (notice,) = session.notices
    assert notice.blocking and notice.text == app.api.EDIT_RECOVERY_FAILED
    assert session.backend.applied == []


def test_a_batch_that_changes_nothing_is_not_written(app: SimpleNamespace) -> None:
    """KiCad marks the board modified for every write it wraps, so none is made."""
    session = app.session(app.fake.component("R1", fields={"LCSC": "C1"}))
    (r1,) = session.read_board().components

    assert session.apply("assign", [_edit(app, r1, set_fields=(("LCSC", "C1"),))])
    assert session.backend.applied == []
    assert session.apply("assign", [_edit(app, r1, set_fields=(("LCSC", "C2"),))])
    assert session.backend.applied == ["assign"]
    assert session.board.get(r1.uuid).default.fields["LCSC"].text == "C2"
    assert session.notices == []


def test_no_edit_is_written_while_generating(app: SimpleNamespace) -> None:
    """Generation reads the board while it runs; edits wait for it."""
    session = app.session(app.fake.component("R1"))
    (r1,) = session.read_board().components
    session.generating = True

    assert not session.apply(
        "apply LCSC assignments", [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    )
    assert session.backend.applied == []
    assert session.notices.texts == [
        "Unable to apply LCSC assignments: Finish generation before editing part assignments."
    ]
    assert not session.notices[0].blocking


@pytest.mark.parametrize("problem", ["rejected", "stale", "recheck"])
def test_a_refused_batch_is_reported_and_editing_goes_on(
    app: SimpleNamespace, problem: str
) -> None:
    """Nothing is written; the board stays usable."""
    session = app.session(app.fake.component("R1"), app.fake.component("R2"))
    r1, r2 = session.read_board().components
    edits = [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    recheck = None
    if problem == "rejected":
        edits.append(_edit(app, r1, flags=(("exclude_from_bom", False),)))
    elif problem == "stale":
        edits.append(
            replace(_edit(app, r2, flags=(("exclude_from_bom", True),)), based_on="old")
        )
    else:

        def recheck() -> None:
            raise RuntimeError("Legacy recovery sources changed; retry initialization.")

    assert not session.apply("recover legacy assignments", edits, recheck=recheck)

    assert session.backend.applied == []
    (notice,) = session.notices
    assert notice.text.startswith("Unable to recover legacy assignments: ")
    assert not notice.blocking
    assert not session.lock.tripped
    session.read_board()


def test_a_batch_for_a_board_the_session_did_not_open_writes_nothing(
    app: SimpleNamespace,
) -> None:
    """The session checks the board before it writes, not only when it reads."""
    session = app.session(app.fake.component("R1"))
    (r1,) = session.read_board().components
    session.backend.board = app.fake.board_info(token="another-board")

    assert not session.apply(
        "assign", [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    )

    assert session.backend.applied == []
    (notice,) = session.notices
    assert notice.blocking and session.lock.reason == notice.text


def test_a_session_opened_without_a_token_keeps_the_first_board_it_sees(
    app: SimpleNamespace,
) -> None:
    """A lock made without a token is for the first board the check sees."""
    session = app.session(app.fake.component("R1"))
    session.lock.board_token = None

    session.read_board()
    assert session.lock.board_token == session.backend.info().board_token
    session.backend.board = app.fake.board_info(token="another-board")
    with pytest.raises(app.api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.read_board()


def test_a_recheck_runs_only_when_a_write_is_needed(app: SimpleNamespace) -> None:
    """A batch that changes nothing has nothing to recheck."""
    session = app.session(app.fake.component("R1", fields={"LCSC": "C1"}))
    (r1,) = session.read_board().components
    calls = []

    session.apply(
        "assign",
        [_edit(app, r1, set_fields=(("LCSC", "C1"),))],
        recheck=lambda: calls.append(1),
    )
    session.apply(
        "assign",
        [_edit(app, r1, set_fields=(("LCSC", "C2"),))],
        recheck=lambda: calls.append(2),
    )
    assert calls == [2]


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("recovery", "Board edit recovery failed"),
        ("closed", "no longer has an open board"),
        ("replaced", "closed, replaced"),
    ],
)
def test_a_write_that_leaves_the_board_unknown_stops_every_later_read(
    app: SimpleNamespace, problem: str, reason: str
) -> None:
    """After a write could not be undone or the board went, editing stops.

    Every later read gives the reason the session stopped on, even with the
    board back. A backend reports a batch it read back from another board as
    BoardUnread; the session still refuses one that hands it that read.
    """
    session = app.session(app.fake.component("R1"), app.fake.component("R2"))
    r1, r2 = session.read_board().components
    if problem == "recovery":
        session.backend.fail_writes.add(r2.uuid)
        session.backend.fail_restores.add(r2.uuid)
    elif problem == "closed":
        session.backend.board = None
    else:
        apply = session.backend.apply

        def apply_then_replace(label: str, edits: Any) -> Any:
            snapshot = apply(label, edits)
            return replace(snapshot, info=replace(snapshot.info, board_token="other"))

        session.backend.apply = apply_then_replace

    assert not session.apply(
        "assign",
        [
            _edit(app, r1, flags=(("exclude_from_bom", True),)),
            _edit(app, r2, flags=(("exclude_from_bom", True),)),
        ],
    )

    (notice,) = session.notices
    assert notice.blocking and isinstance(
        notice.error, (app.api.BoardChanged, app.api.EditRecoveryFailed)
    )
    assert reason in notice.text
    assert session.lock.reason == notice.text
    session.backend.board = app.fake.board_info()
    with pytest.raises(app.api.BoardChanged, match=reason) as raised:
        session.read_board()
    assert str(raised.value) == notice.text


def test_a_write_that_cannot_be_read_back_says_so_on_every_later_read(
    app: SimpleNamespace,
) -> None:
    """Later board checks give the read-back's reason, not a failed restore."""
    session = app.session(app.fake.component("R1"))
    (r1,) = session.read_board().components
    apply = session.backend.apply

    def apply_then_fail_the_read(label: str, edits: Any) -> Any:
        apply(label, edits)
        raise app.api.BoardUnread(f"{app.api.BOARD_UNREAD} (read failed)")

    session.backend.apply = apply_then_fail_the_read

    assert not session.apply(
        "toggle", [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    )

    assert session.notices.texts == [f"{app.api.BOARD_UNREAD} (read failed)"]
    assert session.lock.reason == session.notices.texts[0]
    with pytest.raises(app.api.BoardChanged, match="applied to the open PCB"):
        session.read_board()
    # Nor does a board closed since, or another opened, hide that it landed.
    for board in (None, app.fake.board_info(token="another-board")):
        session.backend.board = board
        with pytest.raises(app.api.BoardChanged, match="applied to the open PCB"):
            session.check_board()


def test_an_edit_refused_before_writing_keeps_its_reason(
    app: SimpleNamespace,
) -> None:
    """A board refused before the write stops editing in the window's own words.

    Nothing was written, so a later check must not say that an edit could
    not be restored, even once the window would accept the board again.
    """
    session = app.session(app.fake.component("R1"))
    (r1,) = session.read_board().components
    refusal = "The PCB now contains variants. Reopen JLCPCB Tools to edit them."

    def refuse(_info: Any) -> None:
        raise app.api.BoardChanged(refusal)

    session._check = refuse
    assert not session.apply(
        "toggle", [_edit(app, r1, flags=(("exclude_from_bom", True),))]
    )
    session._check = lambda _info: None

    assert session.notices.texts == [refusal]
    assert session.backend.applied == []
    with pytest.raises(app.api.BoardChanged) as raised:
        session.check_board()
    assert str(raised.value) == refusal


def test_the_session_remembers_parts_for_a_view(app: SimpleNamespace) -> None:
    """A view remembers preferences through the session, as it calls the rest."""
    session = app.session()

    outcome = session.remember([("R_0603", "10k", " c25804 ")])

    assert session.catalog.saved == [[("R_0603", "10k", " c25804 ")]]
    assert [m.text for m in outcome.messages] == ["Saved 1 part preference(s)."]


def test_errors_are_reported_by_kind(app: SimpleNamespace) -> None:
    """A board error blocks editing; a catalog error is shown with its wording.

    The board error trips the lock, as any failed board check does; the
    catalog error leaves it as it was.
    """
    session = app.session()
    board_error = app.api.BoardChanged("The PCB editor no longer has an open board")
    catalog_error = sqlite3.OperationalError("database is locked")

    session.report(
        catalog_error, "Unable to apply LCSC assignments: database is locked"
    )
    assert not session.lock.tripped
    session.report(board_error)

    assert [(n.text, n.error, n.blocking) for n in session.notices] == [
        ("Unable to apply LCSC assignments: database is locked", catalog_error, False),
        ("The PCB editor no longer has an open board", board_error, True),
    ]
    assert session.lock.reason == "The PCB editor no longer has an open board"


@pytest.mark.parametrize(
    ("operation", "action"),
    [
        (lambda s: s.assign({"R1": "C1"}), "apply LCSC assignments"),
        (lambda s: s.clear(["R1"]), "clear LCSC assignments"),
        (
            lambda s: s.toggle(["R1"], bom=True, pos=False),
            "change assembly exclusions",
        ),
        (lambda s: s.save_preferences(["R1"]), "save part preferences"),
        (lambda s: s.apply_preferences(["R1"]), "apply part preferences"),
        (
            lambda s: s.fill_empty_assignments(),
            "fill assignments from part preferences",
        ),
    ],
    ids=["assign", "clear", "toggle", "save", "apply", "fill"],
)
def test_an_operation_whose_board_read_fails_stops_before_writing(
    app: SimpleNamespace, operation: Callable[[Any], Any], action: str
) -> None:
    """A read that fails before the write is reported with the operation's name.

    Nothing was written, and the board is still the one opened, so the lock
    is not tripped, unlike for a batch written and then not read again.
    """
    session = app.session(app.fake.component("R1", fields={"LCSC": "C2"}))

    def unreadable() -> Any:
        raise RuntimeError("footprint list unavailable")

    session.backend.snapshot = unreadable

    outcome = operation(session)

    assert not outcome.ok
    assert session.notices.texts == [
        f"Unable to {action}: the PCB could not be read, so nothing was changed "
        "(footprint list unavailable)."
    ]
    assert session.backend.applied == []
    assert not session.lock.tripped


def test_a_view_selects_footprints_on_the_sessions_board(
    app: SimpleNamespace,
) -> None:
    """Another board keeps its selection, and trips the lock as a read does."""
    session = app.session(app.fake.component("R1"), app.fake.component("R2"))
    r1, r2 = (component.key for component in session.read_board().components)

    session.select([r2])
    assert session.backend.selected == (r2,)

    session.backend.board = app.fake.board_info(token="another-board")
    with pytest.raises(app.api.BoardChanged, match="Reopen JLCPCB Tools"):
        session.select([r1])
    assert session.backend.selected == (r2,)
    assert session.lock.tripped


def test_a_selection_that_fails_is_only_logged(
    app: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing the plugin does rests on what the editor shows as selected."""
    session = app.session(app.fake.component("R1"))

    def fail(_keys: object) -> None:
        raise RuntimeError("no footprints")

    monkeypatch.setattr(session.backend, "select", fail)

    session.select([])

    assert "Could not select PCB footprints: no footprints" in caplog.text
    assert not session.lock.tripped and not session.notices
