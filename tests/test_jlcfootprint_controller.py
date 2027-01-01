"""Tests for the footprint check: what it asks EasyEDA for, what it judges, and what it makes of trouble."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import product
import logging
from pathlib import Path
import sqlite3

import pytest

from jlcfootprint import controller
from jlcfootprint.cache import Cache
from jlcfootprint.controller import Comparison, FootprintCheck
from jlcfootprint.easyeda_client import FOOTPRINT, SYMBOL
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.resolver import SKIPPED_PADS_NOTE
from jlcfootprint.verdicts import FAILED, PENDING, VerdictStore

from .jlcfootprint_fetch_support import (
    FakeClient,
    alias,
    footprint_check,
    led,
    sod323,
    sot23,
)
from .jlcfootprint_support import recorded

BARE = BoardPart("R1", "", "R", False, 0.0)


@pytest.fixture
def session(tmp_path):
    """Return a check over a fresh cache and store, with its client and what it reported."""
    return footprint_check(tmp_path)


def verdict(session, part):
    """Return the verdict the check has on one part."""
    return session.check.checked(part).verdict


def test_unknown_parts_are_asked_for_and_judged_as_their_data_arrives(session, caplog):
    """One lookup, then the footprints and the symbols, then a verdict and a report for each part."""
    q1, d1 = sot23("Q1"), led("D1")
    with caplog.at_level(logging.INFO, logger="jlcfootprint.controller"):
        session.check.refresh([q1, d1, BARE])
    assert "asking EasyEDA about 2 part number(s), about 6 s" in caplog.text
    assert verdict(session, q1).status == PENDING
    assert session.check.checked(q1).text == "pending"
    assert session.check.worker.run_pending() == 5
    assert session.client.lookups == [["C2132", "C2286"]]
    assert sorted(session.client.documents) == sorted(
        [
            (FOOTPRINT, recorded("C2132").puuid),
            (FOOTPRINT, recorded("C2286").puuid),
            (SYMBOL, "sym-C2132"),
            (SYMBOL, "sym-C2286"),
        ]
    )
    assert session.changes == [("Q1",), ("D1",)]
    assert "no data for" not in caplog.text
    assert (verdict(session, q1).status, verdict(session, q1).rotation) == (
        "green",
        180,
    )
    # JLC's pad 1 is the LED's anode: a wrong pin-1 marker, and the right angle.
    assert (
        verdict(session, d1).status,
        verdict(session, d1).rotation,
        verdict(session, d1).polarity_light,
    ) == ("yellow", 0, "yellow")
    assert session.check.checked(BARE).verdict is None


def test_a_cached_part_is_judged_at_once(session):
    """A part whose data the cache holds needs no request, and no report: the caller is asking."""
    session.check.cache.store(recorded("C2132"))
    session.check.refresh([sot23("Q1")])
    assert verdict(session, sot23("Q1")).rotation == 180
    assert (session.client.lookups, session.changes) == ([], [])
    assert session.check.worker.counts()["lookups"] == 0


def test_a_judged_board_is_left_alone(session, monkeypatch):
    """Refreshing a board that did not change touches neither the cache nor the store."""
    parts = [sot23("Q1"), sot23("Q2", is_bottom=True), led("D1")]
    session.check.refresh(parts)
    session.check.worker.run_pending()
    monkeypatch.setattr(session.check, "cache", None)
    monkeypatch.setattr(session.check, "verdicts", None)
    session.check.refresh([*parts, sot23("Q3")])
    assert verdict(session, sot23("Q3")).rotation == 180


def test_the_verdict_is_stored_and_judged_again_next_session(tmp_path):
    """The project keeps the verdict, but another session judges from the cache, not from it."""
    first = footprint_check(tmp_path)
    first.check.refresh([sot23("Q1")])
    first.check.worker.run_pending()
    key = sot23("Q1").footprint_hash
    stored = first.check.verdicts.get("C2132", key)
    assert stored == verdict(first, sot23("Q1"))
    with sqlite3.connect(tmp_path / "project.db") as con:
        con.execute("UPDATE footprint_verdict SET rotation = 90")
    second = footprint_check(tmp_path)
    second.check.refresh([sot23("Q1")])
    assert verdict(second, sot23("Q1")).rotation == 180
    assert second.check.verdicts.get("C2132", key).rotation == 180
    assert second.client.lookups == []


def test_one_fetch_serves_every_footprint_with_the_part_number(session):
    """Two footprints carrying one part number get a verdict each."""
    q1, q2 = sot23("Q1"), sot23("Q2")
    q2 = replace(q2, pads=q2.pads[:2])
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    assert session.client.lookups == [["C2132"]]
    assert session.changes == [("Q1", "Q2")]
    assert verdict(session, q1).status == "green"
    assert verdict(session, q2).status not in (PENDING, "green")


def test_a_part_assigned_while_its_number_is_fetched_joins_the_wait(session):
    """A second footprint with a number already asked for sends nothing more."""
    q1 = sot23("Q1")
    q2 = replace(sot23("Q2"), pads=q1.pads[:2])
    session.check.refresh([q1])
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    assert session.client.lookups == [["C2132"]]
    assert PENDING not in (verdict(session, q1).status, verdict(session, q2).status)


def test_a_shared_footprint_is_fetched_once(session):
    """Two part numbers on one JLC footprint cost one footprint document and a symbol each."""
    session.client.records = {"C1": alias("C1"), "C2": alias("C2")}
    session.check.refresh([sot23("Q1", "C1"), sot23("Q2", "C2")])
    session.check.worker.run_pending()
    kinds = [kind for kind, _uuid in session.client.documents]
    assert sorted(kinds) == [FOOTPRINT, SYMBOL, SYMBOL]
    assert verdict(session, sot23("Q1", "C1")).rotation == 180
    assert verdict(session, sot23("Q2", "C2")).rotation == 180


def test_the_lookups_package_name_is_kept(session):
    """The name the lookup gives stands in for a footprint document without one."""
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    with sqlite3.connect(session.check.cache.path) as con:
        rows = con.execute("SELECT package_name FROM lcsc_map").fetchall()
    assert rows == [(recorded("C2132").package_name,)]


def test_an_unknown_part_is_judged_as_one_and_not_asked_for_again(session):
    """A number EasyEDA does not list is unknown, and stays so for the next session too."""
    d6 = led("D6", "C404")
    session.check.refresh([d6])
    session.check.worker.run_pending()
    assert verdict(session, d6).status == "unknown"
    assert session.changes == [("D6",)]
    assert session.check.cache.needs("C404", session.clock()) == set()


def test_a_failed_lookup_leaves_the_part_without_a_verdict_until_a_retry(
    session, caplog
):
    """The reason is told, a plain refresh leaves the part alone, and a retry asks again."""
    parts = [sot23("Q1"), led("D1")]
    session.client.fail_lookups = True
    session.check.refresh(parts)
    session.check.worker.run_pending()
    assert "no data for C2132, C2286: HTTP 403 after retries" in caplog.text
    assert session.changes == [("Q1", "D1")]
    failed = verdict(session, parts[0])
    assert (failed.status, failed.notes) == (FAILED, "HTTP 403 after retries")
    assert session.check.verdicts.all() == []
    session.client.fail_lookups = False
    session.check.refresh(parts)
    assert session.check.worker.run_pending() == 0
    session.check.refresh(parts, retry=True)
    waiting = verdict(session, parts[0])
    assert (waiting.status, waiting.notes) == (PENDING, None)
    session.check.worker.run_pending()
    assert [verdict(session, part).status for part in parts] == ["green", "yellow"]


def test_an_override_turns_every_part_that_shares_the_verdict(session):
    """It holds at once, and is gone at once; the same part on other pads keeps its own turn."""
    q1, q2 = sot23("Q1"), sot23("Q2", is_bottom=True)
    renamed = replace(sot23("Q3"), footprint_name="Mine:SOT-23")
    other = replace(sot23("Q4"), pads=sot23("Q4").pads[::-1][:2])
    parts = [q1, q2, renamed, other]
    session.check.refresh(parts)
    session.check.worker.run_pending()
    before = [session.check.checked(part) for part in parts]

    session.check.set_override(q2, 90, "seen")
    assert session.check.sharing(q1) == (q1, q2, renamed)
    after = [session.check.checked(part) for part in parts]
    assert [each.text for each in after[:3]] == ["90° set"] * 3
    assert after[0].verdict.override_note == "seen"
    assert after[3] == before[3]

    session.check.set_override(q1, None)
    assert [session.check.checked(part) for part in parts] == before


def test_an_override_the_store_refuses_is_not_shown(session, monkeypatch):
    """The part keeps the turn that will still be there in the next session."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.worker.run_pending()

    def refuse(*_args, **_options):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(session.check.verdicts, "set_override", refuse)
    with pytest.raises(sqlite3.OperationalError):
        session.check.set_override(q1, 90)
    assert session.check.checked(q1).text == "180°"


def test_an_override_holds_with_or_without_a_verdict(tmp_path):
    """The turn the user set goes out while the part's data is missing, and after it arrives."""
    q1 = sot23("Q1")
    first = footprint_check(tmp_path)
    first.check.refresh([q1])
    first.check.set_override(q1, 90, "seen")
    second = footprint_check(tmp_path)
    second.client.fail_lookups = True
    second.check.refresh([q1])
    seen = [second.check.checked(q1)]
    second.check.worker.run_pending()
    seen.append(second.check.checked(q1))
    second.client.fail_lookups = False
    second.check.refresh([q1], retry=True)
    second.check.worker.run_pending()
    seen.append(second.check.checked(q1))
    assert [each.verdict.status for each in seen] == [PENDING, FAILED, "green"]
    assert [(each.rotation, each.text) for each in seen] == [(90, "90° set")] * 3
    assert seen[-1].verdict.rotation == 180


def test_a_failed_document_is_asked_for_again_without_the_rest(tmp_path):
    """The next session asks only for the document that failed."""
    first = footprint_check(tmp_path)
    first.client.failing.add("sym-C2132")
    first.check.refresh([sot23("Q1")])
    first.check.worker.run_pending()
    failed = verdict(first, sot23("Q1"))
    assert (failed.status, failed.notes) == (FAILED, "HTTP 500 after retries")
    second = footprint_check(tmp_path)
    second.check.refresh([sot23("Q1")])
    second.check.worker.run_pending()
    assert second.client.lookups == []
    assert second.client.documents == [(SYMBOL, "sym-C2132")]
    assert verdict(second, sot23("Q1")).status == "green"


@pytest.mark.parametrize("trouble", ["unreadable", "missing"])
def test_a_part_without_a_usable_symbol_is_judged_by_its_pads(tmp_path, trouble):
    """Asking again would give the same answer, so nothing asks again."""
    session = footprint_check(tmp_path)
    getattr(session.client, trouble).add("sym-C2132")
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    assert verdict(session, sot23("Q1")).status == "green"
    assert session.check.cache.needs("C2132", session.clock()) == set()


@pytest.mark.parametrize("trouble", ["unreadable", "missing"])
def test_a_part_without_a_usable_footprint_is_unknown(tmp_path, trouble):
    """There is nothing to compare, whichever of its two documents comes first."""
    session = footprint_check(tmp_path)
    getattr(session.client, trouble).add(recorded("C2132").puuid)
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    assert verdict(session, sot23("Q1")).status == "unknown"
    assert session.check.cache.status("C2132") == "none"
    assert session.changes == [("Q1",)]
    assert session.check.waiting == {}


def test_a_storage_failure_fails_the_parts_it_reaches_and_ends_the_wait(
    session, monkeypatch
):
    """An answer that cannot be stored is reported, and no part waits for it for ever."""
    real = session.check.cache.store_lookup

    def store_lookup(lcsc, *args, **kwargs):
        if lcsc == "C2286":
            raise sqlite3.OperationalError("disk full")
        real(lcsc, *args, **kwargs)

    monkeypatch.setattr(session.check.cache, "store_lookup", store_lookup)
    parts = [sot23("Q1"), led("D1"), sod323("D2", "KA")]
    session.check.refresh(parts)
    session.check.worker.run_pending()
    assert verdict(session, parts[0]).status == "green"
    for part in parts[1:]:
        assert (verdict(session, part).status, verdict(session, part).notes) == (
            FAILED,
            "disk full",
        )
    assert session.check.waiting == {}

    def store_footprint(*_args):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(session.check.cache, "store_lookup", real)
    monkeypatch.setattr(session.check.cache, "store_footprint", store_footprint)
    session.check.refresh(parts, retry=True)
    session.check.worker.run_pending()
    assert verdict(session, parts[1]).notes == "disk full"
    assert session.check.waiting == {}


@pytest.mark.parametrize("step", ["store_lookup", "store_symbol"])
def test_an_error_without_words_ends_the_wait_too(session, monkeypatch, step):
    """The part fails with the error's kind for a reason."""

    def store(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(session.check.cache, step, store)
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    assert verdict(session, sot23("Q1")).status == FAILED
    assert verdict(session, sot23("Q1")).notes == "MemoryError"
    assert session.check.waiting == {}


def test_a_fetched_footprint_keeps_its_drawings_place(session):
    """The body outline is compared with the courtyard, so both need the same origin."""
    q1 = replace(sot23("Q1"), courtyard=(-1.0, -1.0, 1.0, 1.0))
    session.check.refresh([q1])
    session.check.worker.run_pending()
    assert 0 < verdict(session, q1).body_excess_mm < 2


def test_the_caller_gets_its_turn_during_a_long_answer(session, monkeypatch):
    """The lock is free for a moment before each part, and not only at the end."""
    free = []

    def take_the_lock():
        taken = session.check.lock.acquire(blocking=False)
        if taken:
            session.check.lock.release()
        return taken

    def sleep(_seconds):
        with ThreadPoolExecutor(1) as other:
            free.append(other.submit(take_the_lock).result())

    monkeypatch.setattr(controller.time, "sleep", sleep)
    session.check.refresh([sot23("Q1"), led("D1")])
    session.check.worker.run_pending()
    assert free == [True, True]


@pytest.mark.parametrize(
    ("problem", "text"),
    [
        (OSError("disk full"), "disk full"),
        (KeyError("number"), "KeyError: 'number'"),
        (ValueError(), "ValueError"),
    ],
)
def test_a_reason_can_be_read_without_its_traceback(problem, text):
    """A bare key or nothing at all would not tell the user what went wrong."""
    assert controller.reason(problem) == text


def test_a_part_the_resolver_trips_over_does_not_stop_the_others(session, monkeypatch):
    """The part itself says why, and is not fetched again for the same to happen."""
    real = controller.resolve_record

    def resolve_record(pads, name, *args):
        if "LED" in name:
            raise ZeroDivisionError("no size")
        return real(pads, name, *args)

    monkeypatch.setattr(controller, "resolve_record", resolve_record)
    session.check.refresh([led("D1"), sot23("Q1")])
    session.check.worker.run_pending()
    assert verdict(session, sot23("Q1")).status == "green"
    assert verdict(session, led("D1")).status == "unknown"
    assert "no size" in verdict(session, led("D1")).notes
    assert verdict(session, led("D1")).puuid == recorded("C2286").puuid
    session.check.refresh([led("D1"), sot23("Q1")], retry=True)
    assert session.check.worker.run_pending() == 0


def test_a_part_without_a_footprint_does_not_wait_for_its_symbol(session):
    """It is unknown at once, and a symbol that fails afterwards changes nothing."""
    puuid = recorded("C2286").puuid
    session.client.missing = {puuid}
    session.client.failing = {"sym-C2286"}
    session.check.refresh([led("D1")])
    session.check.worker.run_pending()
    assert verdict(session, led("D1")).status == "unknown"
    assert session.check.waiting == {}


def test_a_store_that_fails_during_a_refresh_leaves_the_rest_for_the_next(
    session, monkeypatch
):
    """The error reaches the caller, and the parts not reached are asked for once it is gone."""
    q1 = sot23("Q1")

    def needs(*_args):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as broken:
        broken.setattr(session.check.cache, "needs", needs)
        with pytest.raises(sqlite3.OperationalError):
            session.check.refresh([q1])
    assert verdict(session, q1).status == PENDING
    session.check.refresh([q1])
    session.check.worker.run_pending()
    assert verdict(session, q1).status == "green"


def test_a_store_that_cannot_be_read_during_a_refresh_leaves_a_fetch_alone(
    session, monkeypatch
):
    """A part the check could not take up does not fail one with its number already asked for."""
    q1 = sot23("Q1")
    q2 = replace(sot23("Q2"), pads=q1.pads[:2])
    session.check.refresh([q1])

    def get(*_args):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as broken:
        broken.setattr(session.check.verdicts, "get", get)
        with pytest.raises(sqlite3.OperationalError):
            session.check.refresh([q2, q1])
    session.check.worker.run_pending()
    assert verdict(session, q1).status == "green"
    session.check.refresh([q2, q1])
    assert verdict(session, q2).status not in (PENDING, FAILED)


def test_data_that_changes_under_a_fetch_ends_the_wait(session):
    """A symbol another KiCad replaced in the shared cache is not asked for without end."""
    real = session.client.fetch_symbol

    def fetch_symbol(uuid):
        session.check.cache.store_lookup(
            "C2132", "sym-other", recorded("C2132").puuid, 1
        )
        return real(uuid)

    session.client.fetch_symbol = fetch_symbol
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    assert "changed while" in verdict(session, sot23("Q1")).notes
    assert session.check.waiting == {}


def test_a_footprint_with_the_same_pads_and_another_name_is_judged_for_itself(
    session, monkeypatch
):
    """KiCad's L_0402 and LED_0402 share pads; the name is what says which one is polarized."""
    led_part = led("D1")
    plain = replace(led_part, reference="L1", footprint_name="Inductor_SMD:L_0603")
    plain = replace(plain, pads=tuple(p._replace(pin_function="") for p in plain.pads))
    bare_led = replace(plain, reference="D2", footprint_name=led_part.footprint_name)
    assert plain.footprint_hash == bare_led.footprint_hash
    session.check.cache.store(recorded("C2286"))
    session.check.refresh([plain])
    judged = []
    real = controller.resolve_record

    def resolve_record(pads, name, *args):
        judged.append(name)
        return real(pads, name, *args)

    monkeypatch.setattr(controller, "resolve_record", resolve_record)
    session.check.refresh([bare_led])
    assert judged == [led_part.footprint_name]
    assert verdict(session, bare_led).footprint_name == led_part.footprint_name


def test_an_edited_courtyard_is_judged_again(session):
    """The body caveat follows the courtyard, which the stored key leaves out."""
    session.check.cache.store(recorded("C2132"))
    roomy = replace(sot23("Q1"), courtyard=(-3.0, -3.0, 3.0, 3.0))
    tight = replace(roomy, courtyard=(-0.5, -0.5, 0.5, 0.5))
    session.check.refresh([roomy])
    assert verdict(session, roomy).body_excess_mm is None
    session.check.refresh([tight])
    assert verdict(session, tight).body_excess_mm > 0


def test_swapped_pin_functions_turn_the_part_round(session):
    """Two diodes on the same pads with K and A swapped are 180 degrees apart."""
    first, second = sod323("D4", "KA"), sod323("D5", "AK")
    session.check.refresh([first, second])
    session.check.worker.run_pending()
    turns = [session.check.checked(part).rotation for part in (first, second)]
    assert (turns[1] - turns[0]) % 360 == 180


def test_a_part_taken_off_the_board_and_put_back_is_judged(session):
    """Its data arrived while it was gone, so nothing judged it then."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.refresh([])
    session.check.worker.run_pending()
    assert (verdict(session, q1).status, session.changes) == (PENDING, [()])
    session.check.refresh([q1])
    assert verdict(session, q1).status == "green"


def test_waiting_counts_the_parts_asked_about_and_not_the_overridden_ones(session):
    """A part the user turned goes out that way whatever EasyEDA says."""
    q1, d1 = sot23("Q1"), led("D1")
    session.check.refresh([q1, d1, BARE])
    waiting = session.check.waits([q1, d1, BARE])
    assert (waiting.references, waiting.seconds) == (("Q1", "D1"), 6.0)
    assert session.check.waits([d1]).references == ("D1",)
    session.check.states[controller.Target.of(q1)] = replace(
        verdict(session, q1), override_rotation=90
    )
    assert session.check.waits([q1, d1]).references == ("D1",)
    session.check.worker.run_pending()
    assert session.check.waits([q1, d1]).references == ()


def test_the_time_left_counts_what_the_request_in_flight_leads_to(session):
    """A lookup under way is followed by two documents for each of its parts."""
    parts = [sot23("Q1"), led("D1")]
    left = []

    def watched(call):
        def request(*args):
            left.append(session.check.waits(parts).seconds)
            return call(*args)

        return request

    for name in ("search_by_codes", "fetch_footprint", "fetch_symbol"):
        setattr(session.client, name, watched(getattr(session.client, name)))
    session.check.refresh(parts)
    session.check.worker.run_pending()
    assert left == [6.0, 4.0, 3.0, 2.0, 1.0]
    assert session.check.waits(parts).seconds == 0.0


def test_the_time_left_counts_a_pause_before_a_retry(session):
    """A request EasyEDA turned away is tried again only after a while."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    worker = session.check.worker
    worker.backoff_until = worker.clock() + 60
    assert session.check.waits([q1]).seconds == pytest.approx(64, abs=2)


def test_nothing_is_waited_for_once_easyeda_is_given_up_on(session, caplog):
    """Three failures in a row stop the queue; the parts left say why they have no verdict."""
    codes = [f"C{number}" for number in range(1, 5)]
    session.client.records = {code: alias(code) for code in codes}
    session.client.failing = {f"sym-{code}" for code in codes}
    parts = [sot23(f"Q{code[1:]}", code) for code in codes]
    session.check.refresh(parts)
    session.check.worker.run_pending()
    assert session.check.worker.tripped
    assert "Generate asks again" in caplog.text
    assert {verdict(session, part).status for part in parts} == {FAILED}
    unasked = verdict(session, parts[-1]).notes
    assert unasked == "EasyEDA did not answer, so the check stopped asking"
    assert sorted(session.changes) == [("Q1",), ("Q2",), ("Q3",), ("Q4",)]
    assert session.check.waits(parts) == controller.Waiting((), 0.0)

    caplog.clear()
    q9 = sot23("Q9", "C9")
    with caplog.at_level(logging.INFO, logger="jlcfootprint.controller"):
        session.check.refresh([*parts, q9])
    assert "asking EasyEDA" not in caplog.text
    assert (verdict(session, q9).status, verdict(session, q9).notes) == (
        FAILED,
        unasked,
    )


def _drawn_anew(session, lcsc="C2132"):
    """Let JLC's footprint of this part be turned by half a turn from now on."""
    record = recorded(lcsc)
    for pad in record.pads:
        pad["x"], pad["y"] = -float(pad["x"]), -float(pad["y"])
    record.footprint_shapes = []
    session.client.records[lcsc] = record


def test_a_part_fetched_again_is_judged_by_the_new_footprint(session):
    """The cached one is asked for too, once for all who wait; nothing else is, and overrides stay."""
    session.client.records["C9"] = alias("C9")
    q1, q2, d1 = sot23("Q1"), sot23("Q2", "C9"), led("D1")
    session.check.refresh([q1, q2, d1])
    session.check.worker.run_pending()
    session.check.set_override(q2, 90)
    session.client.lookups.clear()
    session.client.documents.clear()
    before = verdict(session, d1)
    turned = verdict(session, q1).rotation
    _drawn_anew(session)

    session.check.fetch_again(["C2132", "C9"])
    assert [verdict(session, part).status for part in (q1, q2)] == [PENDING] * 2
    assert session.check.checked(q2).text == "90° set"
    session.check.worker.run_pending()
    puuid = recorded("C2132").puuid
    assert session.client.lookups == [["C2132", "C9"]]
    assert session.client.documents.count((FOOTPRINT, puuid)) == 1
    assert len(session.client.documents) == 3
    assert verdict(session, q1).rotation == (turned + 180) % 360
    assert session.check.checked(q2).rotation == 90
    assert verdict(session, d1) == before


@pytest.mark.parametrize(
    ("document", "trouble"),
    [
        ("", "lookup fails"),
        ("", "not found"),
        ("", "no footprint named"),
        *product(("footprint", "symbol"), ("failing", "unreadable", "missing")),
    ],
)
def test_a_second_fetch_that_brings_nothing_costs_nothing_that_was_known(
    session, caplog, document, trouble
):
    """The part goes by its old data at once, in the CPL too, and the log says why."""
    d1 = led("D1")
    session.check.refresh([d1])
    session.check.worker.run_pending()
    before = verdict(session, d1)
    uuid = recorded("C2286").puuid if document == "footprint" else "sym-C2286"
    if trouble == "lookup fails":
        session.client.fail_lookups = True
    elif trouble == "not found":
        del session.client.records["C2286"]
    elif trouble == "no footprint named":
        session.client.records["C2286"] = replace(recorded("C2286"), puuid="")
    else:
        getattr(session.client, trouble).add(uuid)
    session.changes.clear()
    session.check.fetch_again(["C2286"])
    assert verdict(session, d1).status == PENDING
    session.check.worker.run_pending()
    assert verdict(session, d1) == before
    assert ("D1",) in session.changes
    assert "what was known of C2286 still counts" in caplog.text
    assert "no data for" not in caplog.text
    assert (session.check.waiting, session.check.anew) == ({}, set())
    assert session.check.cache.needs("C2286") == set()


@pytest.mark.parametrize("left", [0, 2], ids=["none readable", "some readable"])
def test_a_new_footprint_with_unreadable_pads_replaces_the_one_known(
    session, caplog, left
):
    """It is what JLC places now, so the part must not go by the one from before."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.worker.run_pending()
    record = recorded("C2132")
    unread = len(record.pads) - left
    session.client.records["C2132"] = replace(
        record, pads=record.pads[:left], skipped_pads=unread
    )
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    found = verdict(session, q1)
    assert (found.status, found.rotation) == ("unknown", None)
    assert found.notes == SKIPPED_PADS_NOTE
    assert "still counts" not in caplog.text
    assert (session.check.waiting, session.check.anew) == ({}, set())


def test_a_part_does_not_go_by_a_footprint_that_is_no_longer_its_own(session):
    """EasyEDA names another one, which can't be fetched: what fitted before may not now."""
    d1 = led("D1")
    session.check.refresh([d1])
    session.check.worker.run_pending()
    session.client.records["C2286"] = replace(recorded("C2286"), puuid="another")
    session.client.failing.add("another")
    session.check.fetch_again(["C2286"])
    session.check.worker.run_pending()
    assert (verdict(session, d1).status, verdict(session, d1).rotation) == (
        FAILED,
        None,
    )
    assert session.check.checked(d1).package == ""


def test_a_second_fetch_that_is_cut_short_costs_nothing_that_was_known(tmp_path):
    """The lookup was answered, and the plugin closed before the drawings came."""
    parts, codes = [sot23("Q1"), led("D1")], ["C2132", "C2286"]
    first = footprint_check(tmp_path)
    first.check.refresh(parts)
    first.check.worker.run_pending()
    before = [verdict(first, part) for part in parts]
    first.check.fetch_again(codes)
    first.check._on_lookup(codes, first.client.search_by_codes(codes))
    first.check.stop()
    second = footprint_check(tmp_path)
    second.check.refresh(parts)
    assert [verdict(second, part) for part in parts] == before


def test_a_part_still_waited_for_is_fetched_whole_when_asked_again(session):
    """Its lookup is not sent twice, and the footprint another part brought is fetched anew."""
    session.check.cache.store(alias("C9"))
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    assert session.client.lookups == [["C2132"]]
    assert (FOOTPRINT, recorded("C2132").puuid) in session.client.documents
    assert session.check.anew == set()
    assert verdict(session, q1).rotation == 180


def test_a_part_that_waits_for_its_symbol_alone_is_fetched_whole_when_asked_again(
    session,
):
    """Its footprint is asked for as well, though the cache has one."""
    session.check.cache.store(alias("C9"))
    q1 = sot23("Q1")
    session.client.failing.add("sym-C2132")
    session.check.refresh([q1])
    session.check.worker.run_pending()
    assert verdict(session, q1).status == FAILED
    session.client.failing.clear()
    session.client.lookups.clear()
    session.client.documents.clear()
    _drawn_anew(session)

    session.check.refresh([q1], retry=True)
    assert session.check.waiting == {"C2132": {(SYMBOL, "sym-C2132")}}
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    assert session.client.lookups == [["C2132"]]
    assert (FOOTPRINT, recorded("C2132").puuid) in session.client.documents
    assert verdict(session, q1).rotation == 0


def test_asking_twice_for_the_same_data_fetches_it_once(session):
    """The second time changes nothing while the drawings of the first are on their way."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.worker.run_pending()
    session.client.lookups.clear()
    session.check.fetch_again(["C2132"])
    session.check._on_lookup(["C2132"], session.client.search_by_codes(["C2132"]))
    before = dict(session.check.waiting)
    session.check.fetch_again(["C2132"])
    assert session.check.waiting == before


def test_a_new_footprint_judges_every_part_that_has_it(session):
    """One drawing gives one answer, whichever part number it was fetched for."""
    session.client.records["C9"] = alias("C9")
    q1, q2 = sot23("Q1"), sot23("Q2", "C9")
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    session.check.set_override(q2, 90)
    session.changes.clear()
    _drawn_anew(session)
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    assert [verdict(session, part).rotation for part in (q1, q2)] == [0, 0]
    assert session.check.checked(q2).rotation == 90
    assert {name for told in session.changes for name in told} == {"Q1", "Q2"}


def test_a_part_another_kicad_has_dropped_from_the_cache_is_asked_for(session):
    """It shares the footprint that comes, but its symbol and its own row are gone."""
    session.client.records["C9"] = alias("C9")
    q1, q2 = sot23("Q1"), sot23("Q2", "C9")
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    session.check.cache.clear()
    session.client.lookups.clear()
    told = []
    session.check.on_change = lambda keys: told.extend(
        (key, session.check.checked(part).text)
        for part in (q1, q2)
        for key in keys
        if key == part.key
    )
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    assert told == [("Q2", "pending"), ("Q1", "180°"), ("Q2", "180°")]
    assert session.client.lookups == [["C2132"], ["C9"]]
    assert [verdict(session, part).rotation for part in (q1, q2)] == [180, 180]


def test_a_new_footprint_leaves_a_part_that_is_fetched_as_well_to_its_symbol(session):
    """Or it would be judged by the new footprint and the old symbol, and stay so."""
    session.client.records["C9"] = alias("C9")
    q1, q2 = sot23("Q1"), sot23("Q2", "C9")
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    session.check.waiting["C9"] = {(SYMBOL, "sym-C9")}
    session.check.anew.add("C9")
    document = session.client.fetch_footprint(recorded("C2132").puuid)
    session.check._on_document(FOOTPRINT, recorded("C2132").puuid, document)
    assert session.check.waiting == {"C9": {(SYMBOL, "sym-C9")}}
    assert verdict(session, q1).rotation == 180
    assert verdict(session, q2).status == PENDING


@pytest.mark.parametrize("footprint_fails", [False, True])
def test_a_part_fetched_again_is_judged_by_the_new_symbol(session, footprint_fails):
    """Its pins say which end is which: here the other than the footprint's name does.

    The footprint is asked for first. When that fails, the one from before still counts.
    """
    part = sod323("D1", "KA")
    record = replace(recorded("C7502694"), symbol_shapes=[], footprint_shapes=[])
    session.client.records["C7502694"] = record
    session.check.refresh([part])
    session.check.worker.run_pending()
    assert verdict(session, part).rotation == 0
    first, second = record.symbol_pins
    swapped = [
        replace(first, label=second.label),
        replace(second, label=first.label),
    ]
    session.client.records["C7502694"] = replace(record, symbol_pins=swapped)
    if footprint_fails:
        session.client.failing.add(record.puuid)
    session.check.fetch_again(["C7502694"])
    session.check.worker.run_pending()
    assert session.check.cache.part("C7502694").record.symbol_pins == swapped
    assert verdict(session, part).rotation is None
    assert "symbol pin-1 label disagree" in verdict(session, part).notes
    assert (session.check.waiting, session.check.anew) == ({}, set())


def test_a_part_whose_footprint_failed_can_be_fetched_again_at_once(
    session, monkeypatch
):
    """Its symbol can be a long way down the queue, and EasyEDA may answer by now."""
    q1 = sot23("Q1")
    session.check.refresh([q1])
    session.check.worker.run_pending()
    _drawn_anew(session)
    session.client.failing.add(recorded("C2132").puuid)
    session.client.lookups.clear()
    fetch = session.client.fetch_symbol

    def asked_again_meanwhile(uuid):
        if session.client.failing:
            session.client.failing.clear()
            assert session.check.waiting == {"C2132": {(SYMBOL, uuid)}}
            # The second time changes nothing: all of it is on its way then.
            session.check.fetch_again(["C2132"])
            session.check.fetch_again(["C2132"])
        return fetch(uuid)

    monkeypatch.setattr(session.client, "fetch_symbol", asked_again_meanwhile)
    session.check.fetch_again(["C2132"])
    session.check.worker.run_pending()
    assert session.client.lookups == [["C2132"]] * 2
    assert verdict(session, q1).rotation == 0
    assert (session.check.waiting, session.check.anew) == ({}, set())


def test_what_could_not_be_fetched_again_is_all_asked_for_by_a_retry(session):
    """JLC has a new footprint that fails to come, and the same symbol with new pins."""
    part = sod323("D1", "KA")
    session.check.refresh([part])
    session.check.worker.run_pending()
    record = recorded("C7502694")
    names = [pin.label for pin in record.symbol_pins]
    swapped = [
        replace(pin, label=name) for pin, name in zip(record.symbol_pins, names[::-1])
    ]
    session.client.records["C7502694"] = replace(
        record, puuid="another", symbol_pins=swapped
    )
    session.client.failing.add("another")
    session.check.fetch_again(["C7502694"])
    session.check.worker.run_pending()
    assert verdict(session, part).status == FAILED

    session.client.failing.clear()
    session.check.refresh([part], retry=True)
    session.check.worker.run_pending()
    assert session.check.cache.part("C7502694").record.symbol_pins == swapped
    assert "symbol pin-1 label disagree" in verdict(session, part).notes
    assert (session.check.waiting, session.check.anew) == ({}, set())


def test_a_part_keeps_its_symbol_when_easyeda_names_none_any_more(session, monkeypatch):
    """Without it, nothing may be left to tell its two ends apart by."""
    d1 = led("D1")
    session.check.refresh([d1])
    session.check.worker.run_pending()
    before = verdict(session, d1)
    look_up = session.client.search_by_codes

    def without_symbols(codes):
        answer = look_up(codes)
        for code, hit in answer.devices.hits.items():
            answer.devices.hits[code] = replace(hit, symbol_uuid="")
        return answer

    monkeypatch.setattr(session.client, "search_by_codes", without_symbols)
    session.check.fetch_again(["C2286"])
    session.check.worker.run_pending()
    assert verdict(session, d1) == before
    assert session.check.cache.part("C2286").record.symbol_pins


def test_a_cache_that_fails_is_not_tried_for_each_part_given_up_on(
    session, monkeypatch
):
    """Each try can wait five seconds for a locked file, with the window behind it."""
    session.client.records["C9"] = alias("C9")
    parts = [sot23("Q1"), sot23("Q2", "C9"), led("D1")]
    session.check.refresh(parts)
    session.check.worker.run_pending()
    session.client.fail_lookups = True
    session.check.fetch_again(["C2132", "C9", "C2286"])
    tries = []

    def needs(lcsc, _now):
        tries.append(lcsc)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(session.check.cache, "needs", needs)
    session.check.worker.run_pending()
    assert len(tries) == 1
    assert {verdict(session, part).status for part in parts} == {FAILED}


def test_a_closer_look_says_how_old_the_footprint_is(session):
    """It may have come with another part number, long before this one was looked up."""
    session.check.cache.store(alias("C9"), 10)
    session.check.refresh([sot23("Q1")])
    session.check.worker.run_pending()
    assert session.check.compare(sot23("Q1")).fetched_at == 10


def test_parts_that_cannot_be_judged_by_a_new_footprint_say_so(session, monkeypatch):
    """A cache that fails then leaves no part waiting for an answer that has come."""
    session.client.records["C9"] = alias("C9")
    q1, q2 = sot23("Q1"), sot23("Q2", "C9")
    session.check.refresh([q1, q2])
    session.check.worker.run_pending()
    session.check.fetch_again(["C2132"])

    def fails(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(session.check, "_judge", fails)
    session.check.worker.run_pending()
    assert {verdict(session, part).status for part in (q1, q2)} == {FAILED}
    assert session.check.waiting == {}


def test_a_part_no_refresh_has_seen_is_pending(session):
    """Nothing passes for checked that was not."""
    assert verdict(session, sot23("Q1")).status == PENDING


def test_a_closer_look_compares_a_part_with_what_the_cache_has(session, monkeypatch):
    """It agrees with the verdict, and is short of whatever is missing."""
    part = sot23("Q1")
    session.check.refresh([part])
    assert session.check.compare(part) == Comparison()
    session.check.worker.run_pending()
    closer = session.check.compare(part)
    assert closer.record == session.check.cache.part("C2132").record
    assert closer.solved.rotation == verdict(session, part).rotation
    assert closer.solved.placement is not None
    assert sorted(pad.number for pad in closer.pads) == ["1", "2", "3"]

    def trip(*_args):
        raise ValueError("odd data")

    monkeypatch.setattr(controller, "resolve_record", trip)
    assert session.check.compare(part) == Comparison(closer.record, closer.fetched_at)
    session.check.cache.path = str(Path(session.check.cache.path).parent)
    assert session.check.compare(part).problem == "unable to open database file"


def test_a_lookup_answered_after_stop_is_dropped(session):
    """Its answer is neither stored nor reported, nor is its failure."""
    session.check.refresh([sot23("Q1")])
    answer = session.client.search_by_codes(["C2132"])
    session.client.fail_lookups = True
    failure = session.client.search_by_codes(["C2132"])
    session.check.stop()
    session.check._on_lookup(["C2132"], answer)
    session.check._on_lookup(["C2132"], failure)
    assert session.changes == []
    assert session.check.cache.status("C2132") is None
    assert verdict(session, sot23("Q1")).status == PENDING


def test_a_document_answered_after_stop_is_dropped(session):
    """A part waits for it, and it is neither stored nor reported all the same."""
    puuid = recorded("C2132").puuid
    session.check.refresh([sot23("Q1")])
    session.check._on_lookup(["C2132"], session.client.search_by_codes(["C2132"]))
    assert (FOOTPRINT, puuid) in session.check.waiting["C2132"]
    document = session.client.fetch_footprint(puuid)
    session.check.stop()
    session.check._on_document(FOOTPRINT, puuid, document)
    assert session.changes == []
    assert not session.check.cache.has_package(puuid)


def test_stopping_does_not_wait_for_a_request_in_flight(tmp_path):
    """Closing the window must not hang on EasyEDA; its client pays for requests with the worker's tokens."""
    client = FakeClient()
    check = FootprintCheck(
        Cache(str(tmp_path / "cache.db")),
        VerdictStore(str(tmp_path / "project.db")),
        lambda _references: None,
        client=client,
    )
    assert client.acquire == check.worker.acquire
    assert client.wait == check.worker.wait_for
    joined = []
    check.start()
    check.worker.stop, stop = lambda timeout: joined.append(timeout), check.worker.stop
    check.stop()
    stop()
    assert joined == [0]
    assert not check.worker.is_running()
