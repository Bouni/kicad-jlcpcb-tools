"""Assigning, clearing and excluding parts, through the session over a fake board."""

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from .app_support import app, lcsc

__all__ = ["app"]

LISTED = {"C25804": {"type": "Basic", "stock": 27, "description": "10k 0603"}}


def _fields(app: SimpleNamespace, component: Any, number: str) -> dict[str, Any]:
    """Return the set fields and visibility an assignment edit asks for."""
    edit = app.assignments.assignment_edit(component, number)
    return {"set": dict(edit.set_fields), "visibility": dict(edit.field_visibility)}


class TestTheAssignmentEdit:
    """Shared code decides which fields hold the number; the backend only writes."""

    def test_every_alias_gets_the_number(self, app: SimpleNamespace) -> None:
        """A stale alias never comes back once another is edited."""
        component = app.fake.component(
            "R1",
            fields={
                "LCSC Part #": "C12345 ",
                "LCSC": "C99999",
                "JLCPCB Rotation": "90",
            },
        )
        assert _fields(app, component, "C77777") == {
            "set": {"LCSC Part #": "C77777", "LCSC": "C77777"},
            "visibility": {},
        }

    def test_blank_and_invalid_aliases_keep_their_role(
        self, app: SimpleNamespace
    ) -> None:
        """Clearing leaves aliases in place; C-shaped text in other fields is not one."""
        component = app.fake.component(
            "R1",
            fields={
                "LCSC Part Number": "invalid",
                "JLCPCB Part #": "",
                "JLCPCB Customer ID": "C100",
                "JLCPCB Rotation": "C200",
            },
        )
        assert _fields(app, component, "")["set"] == {
            "LCSC Part Number": "",
            "JLCPCB Part #": "",
        }

    def test_a_footprint_without_one_gains_a_hidden_lcsc_field(
        self, app: SimpleNamespace
    ) -> None:
        """Clearing one also writes an empty hidden field, as assigning would."""
        component = app.fake.component("R1", fields={"Manufacturer": "Acme"})
        for number in ("C12345", ""):
            assert _fields(app, component, number) == {
                "set": {"LCSC": number},
                "visibility": {"LCSC": False},
            }

    def test_the_number_is_written_canonical_and_checked(
        self, app: SimpleNamespace
    ) -> None:
        """Trimmed and upper case; text that names no part is refused."""
        component = app.fake.component("R1")
        edit = app.assignments.assignment_edit(component, " c99999 ")
        assert edit.set_fields == (("LCSC", "C99999"),)
        assert edit.based_on == component.revision
        with pytest.raises(ValueError, match="C followed by digits"):
            app.assignments.assignment_edit(component, "invalid")


def test_an_assignment_returns_its_rows_and_remembers_its_parts(
    app: SimpleNamespace,
) -> None:
    """Each row carries the catalog's facts; the board holds the number."""
    session = app.session(
        app.fake.component("R1", value="10k", footprint="Lib:R_0603"),
        app.fake.component("R2", value="10k", footprint="Lib:R_0603"),
        catalog=app.Catalog(LISTED),
    )

    outcome = session.assign({"R1": " c25804 ", "R2": "C25804"}, remember=True)

    assert outcome.ok and outcome.references == ["R1", "R2"]
    update = outcome.updates[0]
    assert (update.lcsc, update.part_type, update.stock, update.params) == (
        "C25804",
        "Basic",
        27,
        "10k 0603",
    )
    assert lcsc(session, "R1") == lcsc(session, "R2") == "C25804"
    assert session.catalog.saved == [[("R_0603", "10k", "C25804")] * 2]
    assert [message.text for message in outcome.messages] == [
        "Saved 1 part preference(s). To disable automatic remembering, clear "
        "'Remember my part preferences' in Settings > Part preferences."
    ]
    assert session.catalog.reads == ["C25804"]
    assert session.backend.applied == ["apply LCSC assignments"]


def test_an_assignment_remembers_nothing_when_the_setting_is_off(
    app: SimpleNamespace,
) -> None:
    """Remembering follows the user's setting."""
    session = app.session(
        app.fake.component("R1", value="10k"),
        catalog=app.Catalog(LISTED),
        settings={"part_preferences": {"remember_lcsc_assignments": False}},
    )

    outcome = session.assign({"R1": "C25804"}, remember=True)

    assert outcome.ok and session.catalog.saved == [] and outcome.messages == ()


def test_numbers_that_name_no_part_and_references_gone_are_skipped(
    app: SimpleNamespace,
) -> None:
    """One bad entry is no reason to abandon the rest of the action."""
    session = app.session(app.fake.component("R1"), catalog=app.Catalog(LISTED))

    outcome = session.assign({"R1": "C25804", "R2": "C1", "R3": "not a part"})

    assert outcome.references == ["R1"]
    assert [(m.level, m.text) for m in outcome.messages] == [
        ("warning", "Skipped R3: 'not a part' does not name an LCSC part.")
    ]
    assert not session.assign({"R2": "C1"}).ok


@pytest.mark.parametrize("missing", ["store", "catalog"])
def test_nothing_is_read_or_written_without_the_store_or_catalog(
    app: SimpleNamespace, missing: str
) -> None:
    """Only a typed number may be assigned without a catalog.

    Without project storage, clearing and the exclusion toggles do nothing
    either.
    """
    session = app.session(app.fake.component("R1"), store=missing != "store")
    session.catalog.ready = missing != "catalog"

    assert not session.assign({"R1": "C25804"}).ok
    if missing == "store":
        assert not session.clear(["R1"]).ok
        assert not session.toggle(["R1"], bom=True, pos=True).ok
    assert session.backend.reads == 0
    if missing == "catalog":
        assert session.assign({"R1": "C25804"}, require_catalog=False).ok


def test_a_catalog_that_cannot_be_read_stops_the_assignment(
    app: SimpleNamespace,
) -> None:
    """Nothing is written; the notice names the action and the error."""
    session = app.session(app.fake.component("R1"))
    session.catalog.failure = sqlite3.OperationalError("database is locked")

    outcome = session.assign({"R1": "C25804"})

    assert not outcome.ok and session.backend.applied == []
    assert session.notices.texts == [
        "Unable to apply LCSC assignments: database is locked"
    ]
    assert not session.notices[0].blocking


def test_a_closed_board_stops_each_action_before_it_edits(
    app: SimpleNamespace,
) -> None:
    """Assign, clear and toggle each read the board first; a closed board blocks."""
    session = app.session(app.fake.component("R1"), catalog=app.Catalog(LISTED))
    session.backend.board = None

    outcomes = [
        session.assign({"R1": "C25804"}),
        session.clear(["R1"]),
        session.toggle(["R1"], bom=True, pos=False),
    ]

    assert not any(outcome.ok for outcome in outcomes)
    assert [notice.blocking for notice in session.notices] == [True] * 3
    assert all(
        isinstance(notice.error, app.api.BoardChanged) for notice in session.notices
    )


def test_a_failed_write_assigns_and_remembers_nothing(app: SimpleNamespace) -> None:
    """Every footprint is put back, and no preference is saved for the batch."""
    session = app.session(
        app.fake.component("R1", fields={"LCSC": "C1"}),
        app.fake.component("R2", fields={"LCSC": "C2"}),
        catalog=app.Catalog(LISTED),
    )
    session.backend.fail_writes.add(session.read_board().by_reference("R2")[0].uuid)

    outcome = session.assign({"R1": "C25804", "R2": "C25804"}, remember=True)

    assert not outcome.ok and outcome.updates == ()
    assert (lcsc(session, "R1"), lcsc(session, "R2")) == ("C1", "C2")
    assert session.catalog.saved == []
    assert session.notices.texts == [
        "Unable to apply LCSC assignments: Writing R2 failed: KiCad refused it. "
        "The board was put back as it was."
    ]


@pytest.mark.parametrize("listed", [True, False])
def test_the_part_selector_assigns_with_the_type_and_stock_it_showed(
    app: SimpleNamespace, listed: bool
) -> None:
    """A listed part comes back for the view's cache; an unlisted one does not."""
    session = app.session(
        app.fake.component("R1", value="10k"),
        catalog=app.Catalog(LISTED if listed else {}),
    )

    outcome = session.assign_selected(["R1"], "C25804", "Extended", 3)

    assert (outcome.updates[0].part_type, outcome.updates[0].stock) == ("Extended", 3)
    if listed:
        assert outcome.details == {
            "type": "Extended",
            "stock": 3,
            "description": "10k 0603",
        }
    else:
        assert outcome.details is None
    assert session.catalog.saved == [[("Footprint", "10k", "C25804")]]


def test_the_part_selector_reports_a_catalog_it_cannot_read(
    app: SimpleNamespace,
) -> None:
    """The selected part's facts are read first; nothing is written without them."""
    session = app.session(app.fake.component("R1"))
    session.catalog.failure = OSError("disk unavailable")

    assert not session.assign_selected(["R1"], "C25804", "Basic", 1).ok
    assert session.notices.texts == [
        "Unable to read the selected part: disk unavailable"
    ]
    assert session.backend.reads == 0


@pytest.mark.parametrize(
    "catalog, expected",
    [
        ("listed", ({"type": "Basic", "stock": 27, "description": "10k 0603"}, False)),
        ("unlisted", ({}, True)),
        ("unavailable", ({}, False)),
        ("updating", ({}, False)),
        ("broken", None),
    ],
)
def test_a_typed_number_is_looked_up_before_it_is_assigned(
    app: SimpleNamespace, catalog: str, expected: Any
) -> None:
    """Only a number the catalog does not list is asked about."""
    session = app.session(catalog=app.Catalog(LISTED))
    number = "C1" if catalog == "unlisted" else "C25804"
    session.catalog.ready = catalog != "unavailable"
    session.catalog.busy = catalog == "updating"
    if catalog == "broken":
        session.catalog.failure = sqlite3.DatabaseError("malformed")

    typed = session.check_typed_part(number)

    if expected is None:
        assert typed is None
        assert session.notices.texts == [
            "Unable to look up C25804 in the parts catalog: malformed"
        ]
    else:
        assert (typed.details, typed.unlisted) == expected


def test_clearing_empties_every_alias_of_the_footprints_found(
    app: SimpleNamespace,
) -> None:
    """References the board no longer has are left out of the result."""
    session = app.session(
        app.fake.component("R1", fields={"LCSC Part #": "C1", "LCSC": "C1"}),
        app.fake.component("R2", fields={"LCSC": "C2"}),
    )

    outcome = session.clear(["R1", "R9"])

    assert outcome.ok and outcome.references == ["R1"]
    fields = session.backend.snapshot().by_reference("R1")[0].default.fields
    assert (fields["LCSC Part #"].text, fields["LCSC"].text) == ("", "")
    assert lcsc(session, "R2") == "C2"
    assert session.backend.applied == ["clear LCSC assignments"]
    assert not session.clear(["R9"]).ok


def test_every_field_of_a_repeated_name_is_written_and_each_row_says_so(
    app: SimpleNamespace,
) -> None:
    """Assigning and clearing write each field of the name; one warning per row.

    Only assignment fields are written, so a repeated MPN goes unmentioned.
    """
    repeated = (("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2"), ("MPN", "Y"))
    session = app.session(
        app.fake.component("R1", fields=repeated),
        app.fake.component("R2", fields={"LCSC": "C3"}),
        catalog=app.Catalog(LISTED),
    )

    def copies(reference: str) -> list[str]:
        state = session.backend.snapshot().by_reference(reference)[0].default
        return [
            record.text
            for record in (*state.replaced_fields, *state.fields.values())
            if record.name == "LCSC"
        ]

    assigned = session.assign({"R1": "C25804", "R2": "C25804"})

    assert [u.reference for u in assigned.updates] == ["R1", "R2"]
    assert copies("R1") == ["C25804", "C25804"]
    assert session.backend.snapshot().components[0].default.duplicate_names == (
        "LCSC",
        "MPN",
    )
    assert [(m.level, m.text) for m in assigned.messages] == [
        (
            "warning",
            'Footprint R1 has more than one field named "LCSC"; each now holds C25804.',
        )
    ]

    cleared = session.clear(["R1", "R2"])

    assert [u.reference for u in cleared.updates] == ["R1", "R2"]
    assert copies("R1") == ["", ""]
    assert [m.text for m in cleared.messages] == [
        'Footprint R1 has more than one field named "LCSC"; each is now empty.'
    ]


def test_a_repeated_name_that_already_holds_the_number_is_reported_truly(
    app: SimpleNamespace,
) -> None:
    """Nothing is written, and the warning still says only what the fields hold."""
    session = app.session(
        app.fake.component("R1", fields=(("LCSC", "C25804"), ("LCSC", "C25804"))),
        catalog=app.Catalog(LISTED),
    )

    outcome = session.assign({"R1": "C25804"})

    assert outcome.ok and session.backend.applied == []
    assert [m.text for m in outcome.messages] == [
        'Footprint R1 has more than one field named "LCSC"; each now holds C25804.'
    ]


def _shared(reference: str, shared: str = "UUID") -> str:
    """Return the line an action logs for a footprint sharing a UUID or reference."""
    return (
        f"Skipped {reference}: it shares its {shared} with another footprint, "
        "so it can't be told apart from it for certain."
    )


def _run(session: Any, action: str, references: list[str]) -> Any:
    """Assign C25804 to, clear, or exclude from the BOM, these references."""
    if action == "assign":
        return session.assign(dict.fromkeys(references, "C25804"))
    if action == "clear":
        return session.clear(references)
    return session.toggle(references, bom=True, pos=False)


@pytest.mark.parametrize("action", ["assign", "clear", "toggle"])
def test_an_action_skips_and_names_footprints_sharing_a_uuid(
    app: SimpleNamespace, action: str
) -> None:
    """R2 has R1's UUID, so no edit can be sure which it reaches.

    The action edits R3 and leaves both out, naming each in the log.
    """
    session = app.session(
        app.fake.component("R1", uuid="shared", fields={"LCSC": "C1"}),
        app.fake.component("R2", uuid="shared", fields={"LCSC": "C2"}),
        app.fake.component("R3", fields={"LCSC": "C3"}),
        catalog=app.Catalog(LISTED),
    )

    outcome = _run(session, action, ["R1", "R2", "R3"])

    assert outcome.ok and outcome.references == ["R3"]
    assert [(m.level, m.text) for m in outcome.messages] == [
        ("warning", _shared("R1")),
        ("warning", _shared("R2")),
    ]
    assert [
        (c.reference, c.default.fields["LCSC"].text, c.default.exclude_from_bom)
        for c in session.backend.snapshot().components
    ] == [
        ("R1", "C1", False),
        ("R2", "C2", False),
        {
            "assign": ("R3", "C25804", False),
            "clear": ("R3", "", False),
            "toggle": ("R3", "C3", True),
        }[action],
    ]
    assert session.notices.texts == []


@pytest.mark.parametrize("action", ["assign", "clear", "toggle"])
def test_an_action_skips_and_names_a_reference_two_footprints_share(
    app: SimpleNamespace, action: str
) -> None:
    """Two footprints are R1, so no edit named R1 can be sure which it reaches.

    The action edits R3 and leaves both R1s alone. Each R1 has a row of its
    own, so both may be selected; the log names R1 once.
    """
    session = app.session(
        app.fake.component("R1", uuid="first", fields={"LCSC": "C1"}),
        app.fake.component("R1", uuid="second", fields={"LCSC": "C2"}),
        app.fake.component("R3", fields={"LCSC": "C3"}),
        catalog=app.Catalog(LISTED),
    )

    outcome = _run(session, action, ["R1", "R1", "R3"])

    assert outcome.ok and outcome.references == ["R3"]
    assert [(m.level, m.text) for m in outcome.messages] == [
        ("warning", _shared("R1", "reference"))
    ]
    assert [
        (c.reference, c.default.fields["LCSC"].text, c.default.exclude_from_bom)
        for c in session.backend.snapshot().components
    ] == [
        ("R1", "C1", False),
        ("R1", "C2", False),
        {
            "assign": ("R3", "C25804", False),
            "clear": ("R3", "", False),
            "toggle": ("R3", "C3", True),
        }[action],
    ]
    assert session.notices.texts == []


@pytest.mark.parametrize("action", ["clear", "toggle"])
def test_a_reference_given_twice_is_edited_once(
    app: SimpleNamespace, action: str
) -> None:
    """Naming a footprint twice edits it once, not a batch refused for editing it twice."""
    session = app.session(
        app.fake.component("R1", fields={"LCSC": "C1"}), catalog=app.Catalog(LISTED)
    )

    outcome = _run(session, action, ["R1", "R1"])

    assert outcome.ok and outcome.references == ["R1"]
    (component,) = session.backend.snapshot().components
    assert (
        component.default.fields["LCSC"].text,
        component.default.exclude_from_bom,
    ) == {
        "clear": ("", False),
        "toggle": ("C1", True),
    }[action]
    assert session.notices.texts == []


@pytest.mark.parametrize("shared", ["UUID", "reference"])
@pytest.mark.parametrize("action", ["assign", "clear", "toggle"])
def test_an_action_on_footprints_it_cannot_tell_apart_alone_writes_nothing(
    app: SimpleNamespace, action: str, shared: str
) -> None:
    """With nothing left to edit, the action fails quietly; the log says why."""
    first, second = ("R1", "shared"), ("R2", "shared")
    if shared == "reference":
        first, second = ("R2", "first"), ("R2", "second")
    session = app.session(
        app.fake.component(first[0], uuid=first[1], fields={"LCSC": "C1"}),
        app.fake.component(second[0], uuid=second[1], fields={"LCSC": "C2"}),
        catalog=app.Catalog(LISTED),
    )

    outcome = _run(session, action, ["R2"])

    assert not outcome.ok and session.backend.applied == []
    assert [m.text for m in outcome.messages] == [_shared("R2", shared)]
    assert session.notices.texts == []


def _exclusions(session: Any) -> dict[str, tuple[bool, bool]]:
    """Return each footprint's BOM and position exclusion, as the board holds them."""
    return {
        component.reference: (
            component.default.exclude_from_bom,
            component.default.exclude_from_pos,
        )
        for component in session.backend.snapshot().components
    }


def _shown(outcome: Any) -> dict[str, tuple[bool, bool]]:
    """Return the exclusions an outcome gives the rows."""
    return {
        update.reference: (update.exclude_from_bom, update.exclude_from_pos)
        for update in outcome.updates
    }


@pytest.mark.parametrize(
    "bom, pos, first, second",
    [
        (True, False, (False, False), (True, False)),
        (False, True, (True, True), (True, False)),
        (True, True, (False, False), (True, True)),
    ],
)
def test_a_toggle_leaves_every_footprint_alike(
    app: SimpleNamespace,
    bom: bool,
    pos: bool,
    first: tuple[bool, bool],
    second: tuple[bool, bool],
) -> None:
    """Any excluded footprint means include all; the next press excludes all.

    An output that is not chosen keeps each footprint's own flag, and the
    flags come from the board read, not the list.
    """
    session = app.session(
        app.fake.component("R1", exclude_from_bom=True),
        app.fake.component("R2"),
    )

    outcome = session.toggle(["R1", "R9", "R2"], bom=bom, pos=pos)

    assert outcome.references == ["R1", "R2"]
    assert _exclusions(session)["R1"] == first
    assert _shown(outcome) == _exclusions(session)
    assert session.backend.applied == ["change assembly exclusions"]
    chosen = [index for index, output in enumerate((bom, pos)) if output]
    for index in chosen:
        assert len({flags[index] for flags in _exclusions(session).values()}) == 1

    session.toggle(["R1", "R2"], bom=bom, pos=pos)

    assert _exclusions(session)["R1"] == second


@pytest.mark.parametrize("excluded", [True, False])
def test_setting_an_exclusion_gives_a_mixed_selection_one_state(
    app: SimpleNamespace, excluded: bool
) -> None:
    """Three in the BOM and two not all end up as asked, in one undo step."""
    session = app.session(
        *(
            app.fake.component(
                f"R{index}", exclude_from_bom=index > 3, exclude_from_pos=index == 1
            )
            for index in range(1, 6)
        )
    )
    references = [f"R{index}" for index in range(1, 6)]

    outcome = session.set_exclusions(references, exclude_from_bom=excluded)

    assert _exclusions(session) == {
        reference: (excluded, reference == "R1") for reference in references
    }
    assert _shown(outcome) == _exclusions(session)
    assert session.backend.applied == ["change assembly exclusions"]


def _preferred(app: SimpleNamespace, remembered: str, **options: Any) -> Any:
    """Return a session with one 10k assigned C1 and a preference for its key."""
    return app.session(
        app.fake.component(
            "R1",
            value="10k",
            footprint="Resistor_SMD:R_0603",
            fields={"LCSC": "C1"},
        ),
        catalog=app.Catalog(preferences={("R_0603", "10k"): remembered}),
        **options,
    )


def test_clearing_forgets_the_preference_that_names_the_part(
    app: SimpleNamespace,
) -> None:
    """Opening the plugin again leaves the assignment empty."""
    session = _preferred(app, "C1")

    outcome = session.clear(["R1"])

    assert session.catalog.preferences == {}
    assert [message.text for message in outcome.messages] == [
        "Forgot 1 part preference(s)."
    ]
    assert not session.fill_empty_assignments().ok
    assert lcsc(session, "R1") == ""


@pytest.mark.parametrize(
    "remembered, settings",
    [
        ("C2", {}),
        ("C1", {"part_preferences": {"remember_lcsc_assignments": False}}),
    ],
    ids=["names another part", "remembering is off"],
)
def test_clearing_keeps_a_preference_it_did_not_make(
    app: SimpleNamespace, remembered: str, settings: dict[str, Any]
) -> None:
    """Only a preference naming the cleared part goes, while remembering is on."""
    session = _preferred(app, remembered, settings=settings)

    outcome = session.clear(["R1"])

    assert outcome.ok and outcome.messages == ()
    assert session.catalog.preferences == {("R_0603", "10k"): remembered}


def test_a_preference_that_cannot_be_forgotten_leaves_the_part_cleared(
    app: SimpleNamespace,
) -> None:
    """The board edit stands; a notice names what failed."""
    session = _preferred(app, "C1")
    session.catalog.save_failure = sqlite3.OperationalError("database is locked")

    outcome = session.clear(["R1"])

    assert outcome.ok and lcsc(session, "R1") == ""
    assert session.notices.texts == [
        "Unable to forget part preferences: database is locked"
    ]


def test_clearing_fields_that_disagree_forgets_either_number(
    app: SimpleNamespace,
) -> None:
    """Whichever field the preference came from, the part is not filled in again."""
    for remembered in ("C1", "C2"):
        session = app.session(
            app.fake.component(
                "R1",
                value="10k",
                footprint="Resistor_SMD:R_0603",
                fields={"LCSC": "C1", "JLCPCB Part #": "C2"},
            ),
            catalog=app.Catalog(preferences={("R_0603", "10k"): remembered}),
        )

        assert session.clear(["R1"]).ok

        assert session.catalog.preferences == {}
        assert not session.fill_empty_assignments().ok


def test_clearing_a_repeated_field_forgets_the_number_it_replaced(
    app: SimpleNamespace,
) -> None:
    """Two fields named LCSC each held a number, and either can be remembered."""
    for remembered in ("C1", "C2"):
        session = app.session(
            app.fake.component(
                "R1",
                value="10k",
                footprint="Resistor_SMD:R_0603",
                fields=(("LCSC", "C1"), ("LCSC", "C2")),
            ),
            catalog=app.Catalog(preferences={("R_0603", "10k"): remembered}),
        )

        assert session.clear(["R1"]).ok

        assert session.catalog.preferences == {}
        assert not session.fill_empty_assignments().ok
