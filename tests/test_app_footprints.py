"""The session's JLC footprint check: when it runs, and what the view and Generate get of it."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from .app_footprints_support import app, checking
from .jlcfootprint_fetch_support import alias, led, sod323, sot23
from .jlcfootprint_support import recorded

__all__ = ["app", "checking"]


def _refresh(session: Any) -> bool:
    """Read the board and give it to the check, as rebuilding the parts list does."""
    return session.footprints.refresh(session.read_board())


def test_nothing_starts_while_the_setting_is_off(checking: SimpleNamespace) -> None:
    """No request, no file and no thread before the user asks for the check."""
    session = checking.session(checking.part(sot23("Q1")), enabled=False)
    assert not _refresh(session)
    assert session.footprints.text("Q1") is None
    session.settings = {}
    assert not _refresh(session)
    assert checking.checks == []
    assert not list(checking.folder.glob("jlcfootprint*"))


def test_the_rows_follow_the_answers(checking: SimpleNamespace) -> None:
    """A part waits for its data, then shows its turn; the view is told of it once."""
    session = checking.session(
        checking.part(sot23("Q1")), checking.part(sot23("Q2", lcsc=""))
    )
    text = session.footprints.text
    assert _refresh(session)
    assert (text("Q1"), text("Q2"), text("gone")) == ("pending", None, None)
    assert checking.checks[0].started

    checking.answer()
    assert session.notices.checked == [("Q1",)]
    assert text("Q1") == "180°"
    assert _refresh(session)
    assert len(checking.checks) == 1
    assert (checking.folder / "jlcfootprint-cache.db").is_file()


def _shown(session: Any, key: str) -> Any:
    """Return a listed part as the details dialog holds it."""
    return session.footprints.detail(key, ()).part


def _sign(
    checking: SimpleNamespace, session: Any, key: str, corrections: Any = ()
) -> tuple[str, str]:
    """Return the glyph and the hover text of a listed part under these rules."""
    components = session.read_board().components
    component = next(each for each in components if each.key == key)
    part = checking.app.load("board_parts").part_facts(component)
    sign = session.footprints.sign(part, corrections)
    return sign.glyph, sign.help


def test_the_rows_say_what_the_check_made_of_a_part(
    checking: SimpleNamespace,
) -> None:
    """The sign follows the answers, and compares the turn with the user's rules."""
    session = checking.session(
        checking.part(sot23("Q1")), checking.part(sot23("Q2", lcsc=""))
    )
    session.settings["jlcfootprint"]["enabled"] = False
    _refresh(session)
    assert _sign(checking, session, "Q1") == ("", "")
    session.settings["jlcfootprint"]["enabled"] = True
    _refresh(session)
    assert _sign(checking, session, "Q1") == (
        "◷",
        "JLC's footprint has not arrived.\n"
        "It keeps KiCad's angle, as no correction rule matches it.",
    )
    assert _sign(checking, session, "Q2") == ("", "")

    checking.answer()
    names = "JLC's footprint: SOT-23-3_L2.9-W1.6-P1.90-LS2.8-BR\nYours: SOT-23"
    turned = "Turned 180° to match JLC's footprint."
    assert _sign(checking, session, "Q1") == ("✓", f"{turned}\n{names}")
    assert _sign(checking, session, "Q1", None) == ("✓", f"{turned}\n{names}")
    rule = checking.app.load("correction_data").LcscCorrection("C2132", 90, (0, 0))
    assert _sign(checking, session, "Q1", (rule,)) == (
        "!",
        f"{turned}\nYour correction rule for the part number says 90°. "
        f"It is not applied.\n{names}",
    )
    session.footprints.set_override(_shown(session, "Q1"), 90)
    assert _sign(checking, session, "Q1") == (
        "✓",
        f"Turned 90° as you set it.\nJLC's footprint gives 180°.\n{names}",
    )


def test_the_details_of_a_part_are_of_the_board_and_the_rules_given(
    checking: SimpleNamespace,
) -> None:
    """They have what the CPL has, and JLC's pads once they have arrived."""
    session = checking.session(
        checking.part(sot23("Q1")),
        checking.part(sot23("Q2")),
        checking.part(sot23("Q3", lcsc="")),
        checking.part(sod323("D1", "KA", lcsc="C404")),
    )
    footprints = session.footprints
    assert footprints.detail("Q1", ()) is None, "the check is not running"
    _refresh(session)
    waiting = footprints.detail("Q1", ())
    assert waiting.comparison.record is None
    checking.answer()
    rule = checking.app.load("correction_data").LcscCorrection("C404", 90, (0, 0))
    detail = footprints.detail("Q1", (rule,))
    assert (detail.part.reference, detail.turn) == ("Q1", 180)
    assert [each.reference for each in detail.sharing] == ["Q1", "Q2"]
    assert len(detail.comparison.pads) == 3
    assert detail.comparison.fetched_at == int(checking.clock())
    # EasyEDA does not know this one, so its rule places it.
    assert footprints.detail("D1", (rule,)).turn == 90
    unread = footprints.detail("D1", None)
    assert (unread.turn, unread.rules_known) == (0, False)
    for reference in ("Q3", "Q9"):
        assert footprints.detail(reference, ()) is None


@pytest.mark.parametrize("side", ["top", "bottom"])
def test_the_middle_of_a_part_is_where_the_cpl_puts_it(
    checking: SimpleNamespace, side: str
) -> None:
    """On the board, the box around the pads of a part at 30 degrees is another one."""
    part = checking.part(sot23("Q1"), position_nm=(50_000_000, 30_000_000))
    placed = replace(
        part, side=side, orientation_deg=30.0, position_nm=(51_000_000, 30_500_000)
    )
    session = checking.session(placed)
    _refresh(session)
    detail = session.footprints.detail("Q1", ())
    row = checking.app.load("placements").jlc_cpl_row
    by_pads, by_middle = (
        [float(axis) for axis in row(placed, (0, 0), 0, at, ("Q1", "", ""))[3:5]]
        for at in (None, detail.middle)
    )
    assert by_middle == pytest.approx(by_pads, abs=2e-6)
    assert by_pads == [50.0, -30.0]
    assert detail.middle != pytest.approx((-1.0, -0.5), abs=0.1), "it is turned back"


def test_the_details_place_a_part_at_jlcs_origin_as_the_cpl_does(
    checking: SimpleNamespace,
) -> None:
    """Only with that setting on, and only a part whose origin is known."""
    session = checking.session(
        checking.part(sot23("Q1")), checking.part(sot23("Q2", lcsc="C404"))
    )
    _refresh(session)
    checking.answer()
    for exact in (False, True):
        session.settings["jlcfootprint"]["exact_origin"] = exact
        placed = [
            session.footprints.detail(name, ()).placement.at_origin
            for name in ("Q1", "Q2")
        ]
        assert placed == [exact, False]


def test_a_part_gone_from_the_board_has_no_details(checking: SimpleNamespace) -> None:
    """The list still has it until it is filled again."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    session.board = replace(session.board, components=())
    assert session.footprints.detail("Q1", ()) is None


def test_the_details_are_of_the_footprint_and_not_of_its_reference(
    checking: SimpleNamespace,
) -> None:
    """Another can have the same reference, and lie at another angle."""
    first = checking.part(sot23("Q1"), uuid="first")
    other = replace(checking.part(sot23("Q1"), uuid="other"), orientation_deg=90.0)
    session = checking.session(first, other)
    _refresh(session)
    checking.answer()
    shown = [session.footprints.detail(key, ()) for key in ("first", "other")]
    assert [detail.part.key for detail in shown] == ["first", "other"]
    assert [detail.kicad_angle for detail in shown] == [0, 90]


def test_the_details_say_whether_the_cpl_has_the_part(
    checking: SimpleNamespace,
) -> None:
    """One that is not placed is checked and shown all the same."""
    session = checking.session(
        checking.part(sot23("Q1")),
        checking.part(sot23("Q2"), dnp=True),
        checking.part(sot23("Q3"), exclude_from_pos=True),
    )
    _refresh(session)
    placed = [
        session.footprints.detail(name, ()).is_placed for name in ("Q1", "Q2", "Q3")
    ]
    assert placed == [True, False, False]


def test_a_cache_that_cannot_be_read_leaves_the_rest_of_the_details(
    checking: SimpleNamespace,
) -> None:
    """The verdict is in memory, so the part keeps its turn and its sign."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    checking.checks[-1].cache.path = str(checking.folder)
    detail = session.footprints.detail("Q1", ())
    assert detail.turn == 180
    assert detail.comparison.solved is None
    assert detail.comparison.problem == "unable to open database file"
    assert not session.notices


def test_a_check_that_cannot_run_says_so_on_every_part_it_would_cover(
    checking: SimpleNamespace,
) -> None:
    """The way out is in the hover text, as the log may be long gone."""
    session = checking.session(
        checking.part(sot23("Q1")), checking.part(sot23("Q2", lcsc=""))
    )
    (checking.folder / "jlcfootprint-cache.db").mkdir()
    _refresh(session)
    glyph, text = _sign(checking, session, "Q1")
    assert glyph == "‖"
    assert text.startswith("The JLC footprint check can't run: ")
    assert str(checking.folder / "jlcfootprint-cache.db") in text
    assert _sign(checking, session, "Q2") == ("", "")


def test_footprints_that_share_a_reference_have_a_turn_each(
    checking: SimpleNamespace,
) -> None:
    """The CPL places each copy by its own pads, so the list tells them apart too."""
    parts = (checking.part(led("D1"), uuid=key) for key in ("one", "other"))
    one, other = parts
    cathode, anode = other.pads
    other = replace(
        other,
        pads=(
            replace(cathode, pin_function="A"),
            replace(anode, pin_function="K"),
        ),
    )
    session = checking.session(one, other)
    _refresh(session)
    checking.answer()
    assert session.notices.checked == [("one", "other")]
    text = session.footprints.text
    # JLC's pad 1 is the anode, which the first copy's sign warns of.
    assert (text("one"), text("other"), text("D1")) == ("0° !", "180°", None)
    glyphs = [_sign(checking, session, key)[0] for key in ("one", "other")]
    assert glyphs == ["!", "✓"]


def test_a_footprint_the_list_leaves_out_is_not_checked(
    checking: SimpleNamespace,
) -> None:
    """Nothing is asked about a part no output has."""
    session = checking.session(checking.part(sot23("*")))
    _refresh(session)
    checking.answer()
    assert checking.client.lookups == []
    judged, waiting = session.footprints.judge(session.read_board())
    assert (judged, waiting.references) == ({}, ())


def test_turning_the_setting_off_ends_the_check(checking: SimpleNamespace) -> None:
    """The view hears nothing of the answers still under way."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    session.settings["jlcfootprint"]["enabled"] = False
    assert not _refresh(session)
    assert checking.checks[0].stopped
    checking.answer()
    assert session.notices.checked == []

    session.settings["jlcfootprint"]["enabled"] = True
    assert _refresh(session)
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


def test_another_data_folder_starts_another_check(checking: SimpleNamespace) -> None:
    """The cache is the library's, which the user can move."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    elsewhere = checking.folder / "elsewhere"
    elsewhere.mkdir()
    session.catalog.folder = str(elsewhere)
    _refresh(session)
    assert [check.stopped for check in checking.checks] == [True, False]
    assert (elsewhere / "jlcfootprint-cache.db").is_file()


def test_a_check_that_cannot_run_is_reported_once_and_tried_again(
    checking: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The list says so, Generate stops with the way out, and the check recovers."""
    session = checking.session(checking.part(sot23("Q1")))
    session.catalog.folder = str(checking.folder / "missing")
    with caplog.at_level("DEBUG"):
        assert _refresh(session)
        assert _refresh(session)
    told = [each.levelname for each in caplog.records if "footprints" in each.name]
    assert told == ["WARNING", "DEBUG"]
    assert "can't run: unable to open database file" in caplog.text
    assert session.footprints.text("Q1") == "Unresolved"
    with pytest.raises(RuntimeError, match="turn off 'Use JLC footprint data"):
        session.footprints.gather()

    session.catalog.folder = str(checking.folder)
    _refresh(session)
    assert session.footprints.text("Q1") == "pending"


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE package SET pads_json = '[{'",
        "UPDATE lcsc_map SET status = 'none', fetched_at = 'x'",
        "",
    ],
    ids=["a footprint", "a date", "the file"],
)
def test_a_damaged_cache_is_fetched_anew_once_its_file_is_gone(
    checking: SimpleNamespace, damage: str
) -> None:
    """The list still comes up. Generate stops and names the file, which only has to go."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    file = checking.folder / "jlcfootprint-cache.db"
    if damage:
        with closing(sqlite3.connect(file)) as con, con:
            con.execute(damage)
    else:
        file.write_bytes(b"not a database" * 100)
    session.footprints.stop()
    assert _refresh(session)
    assert session.footprints.text("Q1") == "Unresolved"
    with pytest.raises(RuntimeError, match="can't run") as caught:
        session.footprints.gather()
    assert f"the file is {file}." in str(caught.value)

    file.unlink()
    _refresh(session)
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


def test_a_store_that_fails_later_keeps_the_rows_from_looking_settled(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh that stops halfway leaves no row with an old answer; the next starts afresh."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()

    def refuse(*_args: Any, **_options: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(checking.checks[0], "refresh", refuse)
        assert _refresh(session)
        assert session.footprints.text("Q1") == "Unresolved"
        with pytest.raises(RuntimeError, match="database is locked"):
            session.footprints.waiting()
        _refresh(session)
    assert session.footprints.text("Q1") == "180°"
    assert [check.stopped for check in checking.checks] == [True, False]
    assert session.footprints.waiting().references == ()


@pytest.mark.parametrize("name", ["jlcfootprint-cache.db", "project.db"])
def test_a_file_deleted_under_the_check_is_made_again(
    checking: SimpleNamespace, name: str
) -> None:
    """Deleting the cache is how a user has JLC's footprints fetched anew."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    (path,) = checking.folder.rglob(name)
    path.unlink()
    session.footprints.check.states.clear()
    with pytest.raises(RuntimeError, match="no such table"):
        session.footprints.gather()
    assert checking.checks[-1].stopped
    session.footprints.gather()
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


def test_a_check_without_a_thread_is_not_kept(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The system can refuse a thread; parts would then wait for one that never comes."""
    session = checking.session(checking.part(sot23("Q1")))

    def refuse(_check: Any) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(checking.real, "start", refuse)
        assert _refresh(session)
        assert session.footprints.text("Q1") == "Unresolved"
        with pytest.raises(RuntimeError, match="can't run: can't start new thread"):
            session.footprints.gather()
    _refresh(session)
    assert session.footprints.text("Q1") == "pending"


def test_an_override_reaches_the_rows_and_the_next_session(
    checking: SimpleNamespace,
) -> None:
    """Every part it turns is shown again, and the log names them."""
    parts = [checking.part(sot23(f"Q{number}")) for number in range(1, 9)]
    session = checking.session(*parts, checking.part(led("D1")))
    _refresh(session)
    outcome = session.footprints.set_override(
        _shown(session, "Q2"), 90, "seen in the preview"
    )
    names = tuple(f"Q{number}" for number in range(1, 9))
    assert outcome.ok
    assert session.notices.checked == [names]
    assert [message.text for message in outcome.messages] == [
        "C2132 on Q1, Q2, Q3, Q4, Q5, Q6 and 2 more: "
        "turned 90° from now on, as you set it."
    ]
    assert session.footprints.text("Q8") == "90° set"

    session.footprints.stop()
    _refresh(session)
    checking.answer()
    assert session.footprints.text("Q1") == "90° set"
    outcome = session.footprints.set_override(_shown(session, "Q1"), None)
    assert "the rotation you set is removed" in outcome.messages[0].text
    assert session.footprints.text("Q8") == "180°"


def test_an_override_is_not_set_on_another_board(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad can have opened one since; the turn was meant for the part of the first."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()

    def changed() -> None:
        raise RuntimeError("another board is open")

    monkeypatch.setattr(session, "check_board", changed)
    assert not session.footprints.set_override(_shown(session, "Q1"), 90).ok
    assert "another board is open" in session.notices.texts[0]
    assert session.footprints.text("Q1") == "180°"


@pytest.mark.parametrize("read_again", [False, True])
@pytest.mark.parametrize("change", ["number", "pads", "gone"])
def test_an_override_is_not_set_on_a_part_that_has_changed(
    checking: SimpleNamespace, change: str, read_again: bool
) -> None:
    """The user set it for the part that was shown, and the board now has another.

    The parts list can have been filled again since, with the details still open.
    """
    shown = sot23("Q1")
    session = checking.session(checking.part(shown), checking.part(led("D1")))
    _refresh(session)
    checking.answer()
    session.notices.checked.clear()
    part = _shown(session, "Q1")
    now = {
        "number": [replace(shown, lcsc="C2286")],
        "pads": [replace(led("Q1"), lcsc=shown.lcsc)],
        "gone": [],
    }[change]
    session.backend.components = tuple(map(checking.part, [*now, led("D1")]))
    if read_again:
        _refresh(session)
    assert not session.footprints.set_override(part, 90).ok
    assert session.notices.texts == [
        "Unable to set the rotation of Q1: it has changed on the board since it was shown"
    ]
    assert session.notices.checked == [("Q1",)], "the view shows what it is now"
    verdicts = session.footprints.check.verdicts.all()
    assert [each.override_rotation for each in verdicts] == [None] * len(verdicts)


def test_an_override_goes_by_the_footprint_and_not_by_its_reference(
    checking: SimpleNamespace,
) -> None:
    """Copies of a panel share it; another footprint that has the reference does not."""
    copies = [checking.part(sot23("Q1"), uuid=key) for key in ("one", "two")]
    session = checking.session(*copies, checking.part(led("Q1"), uuid="led"))
    _refresh(session)
    checking.answer()
    session.notices.checked.clear()
    outcome = session.footprints.set_override(_shown(session, "two"), 90)
    assert session.notices.checked == [("one", "two")]
    assert outcome.messages[0].text.startswith("C2132 on Q1: turned 90°")
    text = session.footprints.text
    assert (text("one"), text("two"), text("led")) == ("90° set", "90° set", "0° !")


@pytest.mark.parametrize("trouble", ["off", "no store"])
def test_an_override_needs_the_check(checking: SimpleNamespace, trouble: str) -> None:
    """The details can still be open when it ends; the user is told why."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    shown = _shown(session, "Q1")
    if trouble == "off":
        session.settings["jlcfootprint"]["enabled"] = False
    else:
        session.store = None
    assert not session.footprints.set_override(shown, 90).ok
    why = (
        "the footprint check is off" if trouble == "off" else session.footprints.problem
    )
    assert why
    assert session.notices.texts == [f"Unable to set the rotation of Q1: {why}"]


def test_the_view_hears_of_every_row_when_the_check_ends_or_starts_again(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It can have read the board for one of them. A check that goes on is no news."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    _refresh(session)
    assert session.notices.checked == []

    def fails(*_args: Any, **_options: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(checking.checks[0], "refresh", fails)
    for heard in (1, 2, 2):  # it fails, a new one starts, and that goes on
        _refresh(session)
        assert session.notices.checked == [("Q1", "D1")] * heard


def test_parts_are_fetched_again_on_request(checking: SimpleNamespace) -> None:
    """Only the parts named, each number once; one without a number is passed over."""
    session = checking.session(
        checking.part(sot23("Q1")),
        checking.part(sot23("Q2")),
        checking.part(sot23("Q3", lcsc="")),
        checking.part(led("D1")),
    )
    _refresh(session)
    checking.answer()
    checking.client.lookups.clear()
    session.notices.checked.clear()
    assert session.footprints.refetch(["Q1", "Q2", "Q3", "gone"]).ok
    assert session.notices.checked == [("Q1", "Q2", "Q3", "D1")]
    texts = [session.footprints.text(name) for name in ("Q1", "Q2", "Q3", "D1")]
    assert texts == ["pending", "pending", None, "0° !"]
    checking.answer()
    assert checking.client.lookups == [["C2132"]]
    assert session.footprints.text("Q1") == "180°"
    assert len(checking.checks) == 1


def test_fetching_again_works_after_the_check_gave_up(
    checking: SimpleNamespace,
) -> None:
    """The user has the network back, so everything that failed is asked for."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    checking.client.fail_lookups = True
    checking.answer()
    checking.checks[0].worker.tripped = True
    checking.client.fail_lookups = False
    assert session.footprints.refetch(["Q1"]).ok
    checking.answer()
    assert [check.stopped for check in checking.checks] == [True, False]
    assert (session.footprints.text("Q1"), session.footprints.text("D1")) == (
        "180°",
        "0° !",
    )


@pytest.mark.parametrize("way", ["generate", "another part", "opened again"])
def test_a_new_check_asks_for_the_symbol_of_a_new_footprint_as_well(
    checking: SimpleNamespace, way: str
) -> None:
    """JLC's new footprint failed to come, and its pins are not where they were."""
    parts = (checking.part(sod323("D1", "KA")), checking.part(sot23("Q1")))
    session = checking.session(*parts)
    _refresh(session)
    checking.answer()
    fitted = session.footprints.text("D1")
    record = recorded("C7502694")
    labels = [pin.label for pin in record.symbol_pins][::-1]
    pins = [replace(pin, label=each) for pin, each in zip(record.symbol_pins, labels)]
    checking.client.records["C7502694"] = replace(
        record, puuid="another", symbol_pins=pins
    )
    checking.client.failing.add("another")
    assert session.footprints.refetch(["D1"]).ok
    checking.answer()
    assert session.footprints.text("D1") != fitted
    checking.checks[0].worker.tripped = True

    checking.client.failing.clear()
    if way == "generate":
        session.footprints.gather()
    elif way == "another part":
        assert session.footprints.refetch(["Q1"]).ok
    else:
        session.footprints.stop()
        session = checking.session(*parts)
        _refresh(session)
    checking.answer()
    assert len(checking.checks) == 2
    known = checking.checks[1].cache.part("C7502694").record.symbol_pins
    assert [pin.label for pin in known] == labels
    assert session.footprints.text("D1") not in (fitted, "pending")


def test_the_whole_board_is_fetched_again_on_request(
    checking: SimpleNamespace,
) -> None:
    """The question before it says how much that is; what other boards use is kept."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    checking.answer()
    checking.checks[0].cache.store(alias("C9"))
    checking.client.lookups.clear()
    assert session.footprints.board_estimate == "2 part numbers, about 6 s"
    assert session.footprints.refetch_board().ok
    checking.answer()
    assert checking.client.lookups == [["C2132", "C2286"]]
    assert checking.checks[0].cache.counts()["parts"] == 3


def test_a_board_checked_again_costs_no_request(checking: SimpleNamespace) -> None:
    """The parts are judged from the cache by a new check, and only what is missing is fetched."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    checking.client.failing.add("sym-C2286")
    _refresh(session)
    checking.answer()
    checking.client.failing.clear()
    checking.client.lookups.clear()
    checking.client.documents.clear()
    outcome = session.footprints.recheck()
    assert [message.text for message in outcome.messages] == [
        "Every part is checked against JLC's footprint again."
    ]
    assert [check.stopped for check in checking.checks] == [True, False]
    assert session.notices.checked[-1] == ("Q1", "D1")
    assert session.footprints.text("Q1") == "180°"
    checking.answer()
    assert checking.client.lookups == []
    assert checking.client.documents == [("symbol", "sym-C2286")]
    assert session.footprints.text("D1") == "0° !"


def test_checking_the_board_again_keeps_what_was_asked_for(
    checking: SimpleNamespace,
) -> None:
    """The user wanted those footprints anew, and they have not come yet."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    checking.answer()
    checking.client.lookups.clear()
    assert session.footprints.refetch(["Q1"]).ok
    assert session.footprints.recheck().ok
    texts = [session.footprints.text(name) for name in ("Q1", "D1")]
    assert texts == ["pending", "0° !"]
    checking.answer()
    assert checking.client.lookups == [["C2132"]]
    assert session.footprints.text("Q1") == "180°"


def test_the_part_numbers_fetched_again_are_those_on_the_board_now(
    checking: SimpleNamespace,
) -> None:
    """KiCad can have given a part another one since the list was filled."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    checking.answer()
    checking.client.lookups.clear()
    session.backend.components = (
        checking.part(sot23("Q1", lcsc="C2286")),
        checking.part(led("D1")),
    )
    assert session.footprints.refetch(["Q1"]).ok
    checking.answer()
    assert checking.client.lookups == [["C2286"]]


def test_nothing_is_cleared_without_a_project_to_check_for(
    checking: SimpleNamespace,
) -> None:
    """The view drops the project's file when it can't be trusted."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    session.store = None
    outcome = session.footprints.clear_cache()
    assert not outcome.ok
    assert "can't run: the project's part storage is unavailable" in (
        outcome.messages[0].text
    )
    assert checking.checks[0].cache.counts()["parts"] == 1


def test_clearing_the_cache_keeps_the_overrides(checking: SimpleNamespace) -> None:
    """Everything fetched is gone, for every project, and the board's parts are asked for again."""
    session = checking.session(checking.part(sot23("Q1")), checking.part(led("D1")))
    _refresh(session)
    checking.answer()
    checking.checks[0].cache.store(alias("C9"))
    session.footprints.set_override(_shown(session, "D1"), 90)
    outcome = session.footprints.clear_cache()
    assert outcome.ok
    assert "for all projects are deleted" in outcome.messages[0].text
    assert checking.checks[-1].cache.counts() == {"parts": 0, "packages": 0}
    assert session.footprints.text("Q1") == "pending"
    assert session.footprints.text("D1") == "90° set"
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


@pytest.mark.parametrize("is_database", [True, False])
def test_clearing_mends_a_damaged_cache(
    checking: SimpleNamespace, is_database: bool
) -> None:
    """The check runs again without the user having to find the file."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    file = checking.folder / "jlcfootprint-cache.db"
    if is_database:
        with closing(sqlite3.connect(file)) as con, con:
            con.execute("UPDATE package SET pads_json = '[{'")
    else:
        file.write_bytes(b"not a database" * 100)
    session.footprints.stop()
    _refresh(session)
    assert session.footprints.text("Q1") == "Unresolved"
    assert session.footprints.clear_cache().ok
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


@pytest.mark.parametrize("action", ["recheck", "refetch_board", "clear_cache"])
def test_a_request_that_cannot_be_met_says_why(
    checking: SimpleNamespace, action: str
) -> None:
    """The line for the log names the ways out, and the rows show that nothing is known."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    session.catalog.folder = str(checking.folder / "missing")
    outcome = getattr(session.footprints, action)()
    assert not outcome.ok
    (message,) = outcome.messages
    assert message.level == "warning"
    assert "can't run: unable to open database file" in message.text
    assert session.notices.checked == [("Q1",)]
    assert session.footprints.text("Q1") == "Unresolved"


def test_a_cache_in_use_is_not_deleted(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another KiCad may be writing to it: it is busy then, and not damaged."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    connect = type(checking.checks[0].cache).connect
    monkeypatch.setitem(connect.__globals__, "CONNECT_TIMEOUT_S", 0.01)
    file = checking.folder / "jlcfootprint-cache.db"
    before = file.read_bytes()
    with closing(sqlite3.connect(file, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        outcome = session.footprints.clear_cache()
    assert "database is locked" in outcome.messages[0].text
    assert file.read_bytes() == before


def test_a_check_that_fails_at_generate_shows_in_the_rows(
    checking: SimpleNamespace,
) -> None:
    """The signs it gave before would say that the parts are taken care of."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    session.notices.checked.clear()
    session.catalog.folder = str(checking.folder / "missing")
    with pytest.raises(RuntimeError, match="can't run"):
        session.footprints.gather()
    assert session.notices.checked == [("Q1",)]


def test_a_request_on_another_board_changes_nothing(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board that can't be read any more ends it before the cache is touched."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()

    def gone() -> None:
        raise RuntimeError("KiCad is gone")

    monkeypatch.setattr(session, "read_board", gone)
    assert not session.footprints.clear_cache().ok
    assert "Unable to clear the footprint cache" in session.notices.texts[0]
    assert checking.checks[0].cache.counts()["parts"] == 1
    assert session.footprints.text("Q1") == "180°"


def test_a_panel_names_a_missing_part_once(checking: SimpleNamespace) -> None:
    """Every board of a panel has the part, under the same reference."""
    session = checking.session(
        *(checking.part(sot23("Q1"), uuid=f"board {number}") for number in range(4))
    )
    session.footprints.gather()
    assert session.footprints.waiting().references == ("Q1",)


def test_generate_waits_only_for_the_parts_it_places(checking: SimpleNamespace) -> None:
    """A part left out of the CPL holds nothing up."""
    session = checking.session(
        checking.part(led("D1"), dnp=True),
        checking.part(led("D2"), exclude_from_pos=True),
        checking.part(sot23("Q1")),
    )
    session.footprints.gather()
    assert session.footprints.waiting().references == ("Q1",)
    checking.answer()
    assert session.footprints.waiting().references == ()
    judged, _waiting = session.footprints.judge(session.read_board())
    assert {part.part.reference: part.rotation for part in judged.values()} == {
        "D1": 0,
        "D2": 0,
        "Q1": 180,
    }


def test_generate_asks_again_for_what_failed(checking: SimpleNamespace) -> None:
    """Rebuilding the list leaves a failed part alone; pressing Generate does not."""
    session = checking.session(checking.part(sot23("Q1")))
    checking.client.fail_lookups = True
    _refresh(session)
    checking.answer()
    assert session.footprints.text("Q1") is None
    checking.client.fail_lookups = False
    _refresh(session)
    checking.answer()
    assert len(checking.client.lookups) == 1

    session.footprints.gather()
    assert len(checking.checks) == 1
    checking.answer()
    assert session.footprints.text("Q1") == "180°"


def test_the_view_hears_of_parts_that_generate_judges_at_once(
    checking: SimpleNamespace,
) -> None:
    """A verdict that could not be saved needs no new answer, only another try."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)

    def refuse(*_args: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    verdicts = checking.checks[0].verdicts
    save, verdicts.save = verdicts.save, refuse
    checking.answer()
    assert session.footprints.text("Q1") is None
    verdicts.save = save
    session.notices.checked.clear()
    session.footprints.gather()
    assert session.notices.checked == [("Q1",)]
    assert session.footprints.text("Q1") == "180°"


def test_the_view_hears_of_a_check_that_the_cpl_starts_again(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its rows show that the last one ended, and no answer need come to change them."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()

    def fails(*_args: Any, **_options: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(checking.checks[0], "refresh", fails)
    _refresh(session)
    assert session.footprints.text("Q1") == "Unresolved"
    session.notices.checked.clear()
    session.footprints.judge(session.read_board())
    assert session.notices.checked == [("Q1",)]
    assert session.footprints.text("Q1") == "180°"


def test_generate_starts_afresh_after_the_check_gave_up_on_easyeda(
    checking: SimpleNamespace,
) -> None:
    """A worker that stopped asking serves no more; until then the list keeps it."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.checks[0].worker.tripped = True
    _refresh(session)
    assert len(checking.checks) == 1

    session.footprints.gather()
    assert [check.stopped for check in checking.checks] == [True, False]
    assert session.footprints.waiting().references == ("Q1",)
    checking.answer()
    assert session.footprints.waiting().references == ()


def test_the_board_the_cpl_is_made_from_is_judged_as_it_is(
    checking: SimpleNamespace, tmp_path: Path
) -> None:
    """A part added since the last read is judged from the cache at once."""
    session = checking.session(checking.part(sot23("Q1")))
    _refresh(session)
    checking.answer()
    session.backend.components += (checking.part(sot23("Q2"), uuid="new"),)
    judged, _waiting = session.footprints.judge(session.read_board())
    assert sorted(part.part.reference for part in judged.values()) == ["Q1", "Q2"]
    assert {part.rotation for part in judged.values()} == {180}
