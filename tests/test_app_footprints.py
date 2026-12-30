"""The session's JLC footprint check: when it runs, and what the view and Generate get of it."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from .app_footprints_support import app, checking
from .jlcfootprint_fetch_support import led, sot23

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
    assert f"delete {file} and" in str(caught.value)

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
    outcome = session.footprints.set_override("Q2", 90, "seen in the preview")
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
    outcome = session.footprints.set_override("Q1", None)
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
    assert not session.footprints.set_override("Q1", 90).ok
    assert "another board is open" in session.notices.texts[0]
    assert session.footprints.text("Q1") == "180°"


def test_an_override_goes_by_the_footprint_and_not_by_its_reference(
    checking: SimpleNamespace,
) -> None:
    """Copies of a panel share it; another footprint that has the reference does not."""
    copies = [checking.part(sot23("Q1"), uuid=key) for key in ("one", "two")]
    session = checking.session(*copies, checking.part(led("Q1"), uuid="led"))
    _refresh(session)
    checking.answer()
    session.notices.checked.clear()
    outcome = session.footprints.set_override("two", 90)
    assert session.notices.checked == [("one", "two")]
    assert outcome.messages[0].text.startswith("C2132 on Q1: turned 90°")
    text = session.footprints.text
    assert (text("one"), text("two"), text("led")) == ("90° set", "90° set", "0° !")


@pytest.mark.parametrize(("key", "name"), [("Q2", "Q2"), ("gone", "the part")])
def test_a_part_the_check_does_not_cover_takes_no_override(
    checking: SimpleNamespace, key: str, name: str
) -> None:
    """Without an LCSC number there is nothing to keep it under; the user is told."""
    session = checking.session(
        checking.part(sot23("Q1")), checking.part(sot23("Q2", lcsc=""))
    )
    _refresh(session)
    assert not session.footprints.set_override(key, 90).ok
    assert session.notices.texts == [
        f"Unable to set the rotation of {name}: the footprint check does not cover it"
    ]
    assert session.notices.checked == []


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
