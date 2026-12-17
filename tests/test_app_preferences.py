"""Part preferences through the session: remember, save, apply and fill on opening."""

import sqlite3
from types import SimpleNamespace

import pytest

from .app_support import app, lcsc

__all__ = ["app"]

LISTED = {
    "C25804": {"type": "Basic", "stock": 27, "description": "10k 0603"},
    "C21190": {"type": "Basic", "stock": 9, "description": "1k 0603"},
}
TEN_K = ("R_0603", "10k")


def _resistor(app: SimpleNamespace, reference: str, **kwargs: object) -> object:
    """Return a 10k 0603 resistor footprint."""
    kwargs.setdefault("value", "10k")
    return app.fake.component(reference, footprint="Lib:R_0603", **kwargs)


def test_saving_remembers_each_selected_part_as_the_board_holds_it(
    app: SimpleNamespace,
) -> None:
    """Rows without a number or a footprint and value are left out."""
    session = app.session(
        _resistor(app, "R1", fields={"LCSC": "C25804"}),
        _resistor(app, "R2", value=""),
        catalog=app.Catalog(LISTED),
    )

    outcome = session.save_preferences(["R1", "R2", "R9"])

    assert outcome.ok
    assert session.catalog.saved == [[("R_0603", "10k", "C25804")]]
    assert [message.text for message in outcome.messages] == [
        "Saved 1 part preference(s)."
    ]


def test_saving_names_a_reference_two_parts_share(app: SimpleNamespace) -> None:
    """Two footprints are R1; neither row's part is remembered, and the log names R1.

    A lookup by reference would read the first, whichever row was selected.
    """
    session = app.session(
        _resistor(app, "R1", uuid="first", fields={"LCSC": "C100"}),
        _resistor(app, "R1", uuid="second", value="22k", fields={"LCSC": "C200"}),
        _resistor(app, "R3", fields={"LCSC": "C25804"}),
        catalog=app.Catalog(LISTED),
    )

    outcome = session.save_preferences(["R1", "R1", "R3"])

    assert outcome.ok
    assert session.catalog.saved == [[("R_0603", "10k", "C25804")]]
    assert [message.text for message in outcome.messages] == [
        "Skipped R1: it shares its reference with another footprint, "
        "so it can't be told apart from it for certain.",
        "Saved 1 part preference(s).",
    ]


def test_saving_leaves_a_row_without_a_number_to_the_catalog(
    app: SimpleNamespace,
) -> None:
    """The session passes the row on; the catalog decides what a number is."""
    session = app.session(_resistor(app, "R1"), catalog=app.Catalog(LISTED))

    outcome = session.save_preferences(["R1"])

    assert outcome.ok
    assert session.catalog.saved == [[("R_0603", "10k", "")]]


def test_a_preference_store_that_cannot_be_written_is_reported(
    app: SimpleNamespace,
) -> None:
    """The notice names the error; nothing is said to be saved."""
    session = app.session(
        _resistor(app, "R1", fields={"LCSC": "C25804"}), catalog=app.Catalog(LISTED)
    )
    session.catalog.save_failure = sqlite3.OperationalError("readonly database")

    outcome = session.save_preferences(["R1"])

    assert not outcome.ok
    assert outcome.messages == ()
    assert session.notices.texts == [
        "Unable to save part preferences: readonly database"
    ]


def test_applying_assigns_the_remembered_part_and_says_how_many(
    app: SimpleNamespace,
) -> None:
    """Rows with nothing remembered are left as they are."""
    session = app.session(
        _resistor(app, "R1"),
        _resistor(app, "R2", value="22k"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.apply_preferences(["R1", "R2"])

    assert outcome.references == ["R1"]
    assert (lcsc(session, "R1"), lcsc(session, "R2")) == ("C25804", "")
    assert [message.text for message in outcome.messages] == [
        "Applied part preferences to 1 assignment(s)."
    ]
    assert session.catalog.saved == []


def test_applying_reports_preferences_that_cannot_be_read(
    app: SimpleNamespace,
) -> None:
    """Nothing is assigned when the preferences cannot be read."""
    session = app.session(_resistor(app, "R1"), catalog=app.Catalog(LISTED))
    session.catalog.failure = sqlite3.OperationalError("database is locked")

    outcome = session.apply_preferences(["R1"])

    assert not outcome.ok and session.backend.applied == []
    assert session.notices.texts == [
        "Unable to apply part preferences: database is locked"
    ]


def test_applying_names_a_reference_two_parts_share(app: SimpleNamespace) -> None:
    """Two footprints are R1; only the second has a part remembered for it.

    A lookup by reference would read the first, so neither is assigned, and
    the log names R1 once, as every assignment does.
    """
    session = app.session(
        _resistor(app, "R1", uuid="first", value="22k"),
        _resistor(app, "R1", uuid="second"),
        _resistor(app, "R3"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.apply_preferences(["R1", "R1", "R3"])

    assert outcome.references == ["R3"]
    assert [
        "LCSC" in c.default.fields
        for c in session.backend.snapshot().by_reference("R1")
    ] == [False, False]
    assert lcsc(session, "R3") == "C25804"
    assert [message.text for message in outcome.messages] == [
        "Skipped R1: it shares its reference with another footprint, "
        "so it can't be told apart from it for certain.",
        "Applied part preferences to 1 assignment(s).",
    ]


def test_opening_names_a_shared_reference_whose_first_part_is_held_back(
    app: SimpleNamespace,
) -> None:
    """Legacy recovery holds back the first R1, which says nothing of the second."""
    session = app.session(
        _resistor(app, "R1", uuid="held-back"),
        _resistor(app, "R1", uuid="second"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.fill_empty_assignments(skip={"held-back"})

    assert not outcome.ok and session.backend.applied == []
    assert [message.text for message in outcome.messages] == [
        "Skipped R1: it shares its reference with another footprint, "
        "so it can't be told apart from it for certain."
    ]


def test_opening_fills_only_truly_empty_placed_bom_parts(app: SimpleNamespace) -> None:
    """Excluded, unplaced, held-back and occupied parts keep what they have."""
    session = app.session(
        _resistor(app, "R1"),
        _resistor(app, "R2", exclude_from_bom=True),
        _resistor(app, "R3", exclude_from_pos=True),
        _resistor(app, "R4", dnp=True),
        _resistor(app, "R5", uuid="held-back"),
        _resistor(app, "R6", fields={"JLCPCB Part #": " "}),
        _resistor(app, "R7", fields={"LCSC": "C1"}),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.fill_empty_assignments(skip={"held-back"})

    assert outcome.references == ["R1"]
    assert [lcsc(session, f"R{n}") for n in range(1, 8)] == [
        "C25804",
        "",
        "",
        "",
        "",
        "",
        "C1",
    ]
    assert [message.text for message in outcome.messages] == [
        "Skipped part preference for R6: field 'JLCPCB Part #' already contains ' '.",
        "Filled 1 empty LCSC assignment(s) from part preferences. To disable, "
        "clear 'Parts preferences fill in empty LCSC assignments' in Settings > "
        "Part preferences.",
    ]
    assert session.catalog.saved == []


def test_opening_fills_the_rest_and_names_parts_sharing_a_uuid(
    app: SimpleNamespace,
) -> None:
    """R2 has R1's UUID; neither is filled, and the log names both."""
    session = app.session(
        _resistor(app, "R1", uuid="shared"),
        _resistor(app, "R2", uuid="shared"),
        _resistor(app, "R3"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.fill_empty_assignments()

    assert outcome.references == ["R3"]
    assert [lcsc(session, f"R{n}") for n in (1, 2, 3)] == ["", "", "C25804"]
    assert [message.text for message in outcome.messages] == [
        f"Skipped {reference}: it shares its UUID with another footprint, "
        "so it can't be told apart from it for certain."
        for reference in ("R1", "R2")
    ] + [
        "Filled 1 empty LCSC assignment(s) from part preferences. To disable, "
        "clear 'Parts preferences fill in empty LCSC assignments' in Settings > "
        "Part preferences."
    ]


def test_opening_fills_the_rest_and_names_a_reference_two_parts_share(
    app: SimpleNamespace,
) -> None:
    """Two footprints are R1; the empty one is not filled, and the log names R1.

    The other R1 holds a number and is out of the BOM. Neither is the empty
    one's, so neither stops the log naming it.
    """
    session = app.session(
        _resistor(
            app, "R1", uuid="first", fields={"LCSC": "C1"}, exclude_from_bom=True
        ),
        _resistor(app, "R1", uuid="second"),
        _resistor(app, "R3"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )

    outcome = session.fill_empty_assignments()

    assert outcome.references == ["R3"]
    first, second = session.backend.snapshot().by_reference("R1")
    assert first.default.fields["LCSC"].text == "C1"
    assert "LCSC" not in second.default.fields
    assert lcsc(session, "R3") == "C25804"
    assert [message.text for message in outcome.messages] == [
        "Skipped R1: it shares its reference with another footprint, "
        "so it can't be told apart from it for certain.",
        "Filled 1 empty LCSC assignment(s) from part preferences. To disable, "
        "clear 'Parts preferences fill in empty LCSC assignments' in Settings > "
        "Part preferences.",
    ]


@pytest.mark.parametrize("problem", ["board", "preferences"])
def test_opening_reports_what_stopped_the_fill(
    app: SimpleNamespace, problem: str
) -> None:
    """A board error blocks editing; unreadable preferences are only reported."""
    first, second = _resistor(app, "R1"), _resistor(app, "R2")
    session = app.session(first, second, catalog=app.Catalog(LISTED, {TEN_K: "C25804"}))
    if problem == "board":
        session.backend.board = None
    else:
        session.catalog.failure = sqlite3.OperationalError("database is locked")

    outcome = session.fill_empty_assignments()

    assert not outcome.ok and session.backend.applied == []
    (notice,) = session.notices
    assert notice.blocking is (problem == "board")
    if problem == "preferences":
        assert notice.text == (
            "Unable to fill assignments from part preferences: database is locked"
        )


@pytest.mark.parametrize("operation", ["save", "apply", "fill"])
def test_nothing_is_read_without_project_storage(
    app: SimpleNamespace, operation: str
) -> None:
    """Without the store the operations do nothing at all."""
    session = app.session(_resistor(app, "R1"), store=False)

    outcome = {
        "save": lambda: session.save_preferences(["R1"]),
        "apply": lambda: session.apply_preferences(["R1"]),
        "fill": session.fill_empty_assignments,
    }[operation]()

    assert not outcome.ok
    assert session.backend.reads == 0


@pytest.mark.parametrize("operation", ["apply", "fill"])
def test_nothing_remembered_reads_the_board_once(
    app: SimpleNamespace, operation: str
) -> None:
    """With no preference to assign, the board is not read a second time."""
    session = app.session(_resistor(app, "R1"), catalog=app.Catalog(LISTED))

    outcome = {
        "apply": lambda: session.apply_preferences(["R1"]),
        "fill": session.fill_empty_assignments,
    }[operation]()

    assert not outcome.ok and outcome.messages == ()
    assert session.backend.reads == 1 and session.backend.applied == []


def test_the_operations_read_parts_from_the_board_not_the_store(
    app: SimpleNamespace,
) -> None:
    """Each operation only asks whether project storage is open.

    The window's store reads the board through the window, and its module
    imports wx, so the application layer takes every part's facts from the
    board it read instead.
    """
    session = app.session(
        _resistor(app, "R1", fields={"LCSC": "C25804"}),
        _resistor(app, "R2"),
        _resistor(app, "R3"),
        catalog=app.Catalog(LISTED, {TEN_K: "C25804"}),
    )
    session.store = object()

    assert session.save_preferences(["R1"]).ok
    assert session.apply_preferences(["R2"]).ok
    assert session.fill_empty_assignments().ok
    assert session.assign({"R1": "C21190"}).ok

    assert session.catalog.saved == [[("R_0603", "10k", "C25804")]]
    assert [lcsc(session, r) for r in ("R1", "R2", "R3")] == [
        "C21190",
        "C25804",
        "C25804",
    ]
