"""Generate while JLC's footprints place the parts: the wait, the findings and the CPL."""

from collections.abc import Iterator
import csv
from dataclasses import replace
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import pytest

from jlcfootprint.easyeda_parse import (
    ComponentRecord,
    FootprintRecord,
    parse_puuid_response,
)
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.records import SymbolPin
from tools.jlcfootprint.kicad_library import library_pads, with_functions

from .app_footprints_support import app, checking
from .jlcfootprint_fetch_support import led, sot23, two_pads
from .jlcfootprint_support import recorded

__all__ = ["app", "checking"]


@pytest.fixture
def generating(
    checking: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """Open runs of Generate over a board with these parts."""
    app = checking.app
    module = app.load("app.generation")
    monkeypatch.setattr(
        module, "run_configured_hook", lambda **_: module.HookRunResult(succeeded=True)
    )

    def board(*parts: Any, **options: Any) -> Any:
        session = checking.session(*parts, **options)
        session.backend.board = app.fake.board_info(
            str(checking.folder / "board.kicad_pcb")
        )
        session.library = None
        session._read_board = session.read_board
        session._held_board = session.held_board
        checking.fabrication = app.load("fabrication").Fabrication(
            session, session.backend
        )
        return session

    checking.board = board
    checking.open = lambda session, variants=None: session.open_generation(
        checking.fabrication, variants, count_placeholders=lambda: 1, run_drc=list
    )
    checking.rule = app.load("correction_data").LcscCorrection
    checking.pattern = app.load("correction_data").Correction
    yield checking


def _cpl(generating: SimpleNamespace) -> dict[str, str]:
    """Return the written CPL's angle of each part."""
    path = Path(generating.fabrication.get_artifact_paths()["cpl_csv"])
    with path.open(newline="") as stream:
        return {row["Designator"]: row["Rotation"] for row in csv.DictReader(stream)}


def _answer_after(
    generating: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, reads: int
) -> None:
    """Have the answers arrive after this many verdicts are read, unless the check is kept whole."""
    check = generating.checks[-1]
    read = check.checked
    seen = []

    def arrive() -> None:
        """Do what the fetch thread does, if the lock lets it in now."""
        if check.lock.acquire(blocking=False):
            try:
                generating.answer()
            finally:
                check.lock.release()

    def checked(part: Any) -> Any:
        state = read(part)
        seen.append(part)
        if len(seen) == reads:
            thread = Thread(target=arrive)
            thread.start()
            thread.join()
        return state

    monkeypatch.setattr(check, "checked", checked)


def _finish(run: Any, *, generate_anyway: bool) -> None:
    """Take a run from its findings to its end."""
    run.run_pre_hook(generate_anyway=generate_anyway)
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    run.publish()
    run.run_post_hook()
    run.end()


def test_a_run_waits_for_the_footprints_and_places_the_parts_by_them(
    generating: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """A rule for a part the check turned is compared in the log and changes nothing."""
    session = generating.board(generating.part(sot23("Q1")))
    run = generating.open(session)
    assert run.uses_footprints
    run.gather_footprints()
    assert run.waiting_for_footprints().references == ("Q1",)
    generating.answer()
    assert run.waiting_for_footprints().references == ()

    run.begin((generating.rule("C2132", 90, (0, 0)),))
    with caplog.at_level("INFO"):
        run.check()
    assert run.check_drc() == []
    assert (
        "JLC footprint check: C2132 on SOT-23: turned 180° to match JLC's footprint "
        "(your correction rules would have turned it 90°): Q1" in caplog.messages
    )
    _finish(run, generate_anyway=False)
    assert _cpl(generating) == {"Q1": "180.0"}
    assert session.notices.steps[:4] == [
        "Checking JLC's footprints...",
        "Checking JLC's footprints done",
        "Preparing placement data...",
        "Preparing placement data done",
    ]


def test_parts_still_under_way_are_left_to_the_rules_only_on_the_users_word(
    generating: SimpleNamespace,
) -> None:
    """Skipping the wait makes each a serious issue, which is asked about in its turn."""
    session = generating.board(generating.part(sot23("Q1")))
    run = generating.open(session)
    run.gather_footprints()
    with pytest.raises(RuntimeError, match="footprints of Q1 have not arrived"):
        run.begin(())
    run.end()
    assert not session.generating

    run = generating.open(session)
    run.gather_footprints()
    rule = generating.pattern("SOT-23", 90, (0, 0))
    run.begin((rule,), skip_footprints=True)
    generating.answer()  # too late: the CPL is made from what was known
    run.check()
    (finding,) = run.check_drc()
    assert (finding.severity.name, finding.title) == (
        "ERROR",
        "Q1: JLC's footprint has not arrived; your correction rule for its footprint "
        "turned it 90°",
    )
    with pytest.raises(RuntimeError, match="Review the findings"):
        run.run_pre_hook()
    _finish(run, generate_anyway=True)
    assert _cpl(generating) == {"Q1": "90.0"}


def test_a_project_lost_during_the_wait_ends_the_run_with_a_reason(
    generating: SimpleNamespace,
) -> None:
    """The view drops the store and ends the check when it can't trust the project's data."""
    session = generating.board(generating.part(sot23("Q1")))
    run = generating.open(session)
    run.gather_footprints()
    session.store = None
    session.footprints.stop()
    with pytest.raises(RuntimeError, match="check ended during generation"):
        run.waiting_for_footprints()
    with pytest.raises(RuntimeError, match="assignments became unavailable"):
        run.begin((), skip_footprints=True)
    run.end()
    assert not session.generating


def test_a_footprint_that_arrives_while_the_cpl_is_made_never_passes_unjudged(
    generating: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is missing is read with the verdicts, so the run stops rather than goes on."""
    session = generating.board(generating.part(sot23("Q1")))
    run = generating.open(session)
    run.gather_footprints()
    _answer_after(generating, monkeypatch, reads=1)
    with pytest.raises(RuntimeError, match="footprints of Q1 have not arrived"):
        run.begin(())
    run.end()


@pytest.mark.parametrize("reads", [1, 2, 3])
def test_a_footprint_that_arrives_after_a_skip_turns_every_copy_or_none(
    generating: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, reads: int
) -> None:
    """The CPL and the review are of one moment, wherever between the reads the answer lands."""
    session = generating.board(
        generating.part(sot23("Q1")),
        generating.part(sot23("Q1"), uuid="copy", position_nm=(9_000_000, 0)),
    )
    run = generating.open(session)
    run.gather_footprints()
    _answer_after(generating, monkeypatch, reads)
    run.begin((generating.rule("C2132", 90, (0, 0)),), skip_footprints=True)
    assert [row[5] for row in run._output.cpl_rows] == [90, 90]
    run.check()
    (finding,) = run.check_drc()
    assert finding.title == (
        "Q1: JLC's footprint has not arrived; your correction rule for the part "
        "number turned it 90°"
    )
    run.end()


@pytest.mark.parametrize("enabled", [True, False])
def test_pads_that_change_after_the_check_stop_the_run(
    generating: SimpleNamespace, enabled: bool
) -> None:
    """D1's pads trade K and A where they are; only the check turns a part by them."""
    session = generating.board(generating.part(led("D1")), enabled=enabled)
    run = generating.open(session)
    if enabled:
        run.gather_footprints()
        generating.answer()
    run.begin(())
    run.check()
    run.check_drc()
    (part,) = session.backend.components
    first, second = part.pads
    traded = (
        replace(first, pin_function=second.pin_function),
        replace(second, pin_function=first.pin_function),
    )
    session.backend.components = (replace(part, pads=traded),)
    if enabled:
        with pytest.raises(RuntimeError, match="changed during generation"):
            _finish(run, generate_anyway=True)
        run.end()
    else:
        _finish(run, generate_anyway=True)
        assert _cpl(generating) == {"D1": "0.0"}


@pytest.mark.parametrize("traded", ["pads", "side"])
def test_copies_that_trade_what_turns_them_stop_the_run(
    generating: SimpleNamespace, traded: str
) -> None:
    """Two D1s lie on opposite sides at one place, and the board has the same of each after."""
    front = generating.part(led("D1"), uuid="front")
    cathode, anode = front.pads
    turned = (replace(cathode, pin_function="A"), replace(anode, pin_function="K"))
    back = replace(generating.part(led("D1"), uuid="back"), side="bottom", pads=turned)
    session = generating.board(front, back)
    run = generating.open(session)
    run.gather_footprints()
    generating.answer()
    run.begin(())
    placed = [(row[6], row[5]) for row in run._output.cpl_rows]
    run.check()
    run.check_drc()
    session.backend.components = (
        replace(front, **{traded: getattr(back, traded)}),
        replace(back, **{traded: getattr(front, traded)}),
    )
    with pytest.raises(RuntimeError, match="changed during generation"):
        _finish(run, generate_anyway=True)
    run.end()

    run = generating.open(session)
    run.gather_footprints()
    run.begin(())
    assert sorted((row[6], row[5]) for row in run._output.cpl_rows) != sorted(placed)
    run.end()


def test_a_part_added_during_the_wait_is_not_placed_unjudged(
    generating: SimpleNamespace,
) -> None:
    """The board can change between the wait and the CPL, which judges its own read."""
    session = generating.board(generating.part(sot23("Q1")))
    run = generating.open(session)
    run.gather_footprints()
    generating.answer()
    session.backend.components += (generating.part(led("D1")),)
    with pytest.raises(RuntimeError, match="footprints of D1 have not arrived"):
        run.begin(())
    run.end()


def test_each_repeat_of_a_reference_is_judged_as_the_footprint_it_is(
    generating: SimpleNamespace,
) -> None:
    """A panel repeats its references; each copy goes out turned."""
    session = generating.board(
        generating.part(sot23("Q1")),
        generating.part(sot23("Q1"), uuid="copy", position_nm=(9_000_000, 0)),
    )
    run = generating.open(session)
    run.gather_footprints()
    generating.answer()
    run.begin(())
    assert [row[5] for row in run._output.cpl_rows] == [180, 180]
    run.check()
    assert run.check_drc() == []
    run.end()


@pytest.mark.parametrize(
    ("functions", "angle", "titles"),
    [
        (("VIN", "GND"), 180, []),
        (("GND", "VIN"), 0, []),
        (
            ("Pin_1", "Pin_2"),
            90,
            [
                "J1: the check could not tell its rotation; your correction rule for "
                "the part number turned it 90°"
            ],
        ),
    ],
)
def test_a_connector_numbered_in_its_own_way_goes_by_its_pin_functions(
    generating: SimpleNamespace,
    functions: tuple[str, str],
    angle: int,
    titles: list[str],
) -> None:
    """Its pads are A and B, and JLC's are 1 on the right and 2; without functions its rule turns it."""
    record = replace(recorded("C2286"), package_name="CONN-SMD_2P")
    record.symbol_pins = [SymbolPin("1", "VIN"), SymbolPin("2", "GND")]
    record.symbol_shapes = record.footprint_shapes = []
    generating.client.records["C2286"] = record
    drawn = two_pads("J1", "C2286", "My:Conn_2P", 0.7875, (0.875, 0.95))
    pads = tuple(
        pad._replace(number=number, pin_function=function)
        for pad, number, function in zip(drawn.pads, "AB", functions)
    )
    session = generating.board(generating.part(replace(drawn, pads=pads)))
    run = generating.open(session)
    run.gather_footprints()
    generating.answer()
    run.begin((generating.rule("C2286", 90, (0, 0)),))
    assert [row[5] for row in run._output.cpl_rows] == [angle]
    run.check()
    assert [finding.title for finding in run.check_drc()] == titles
    run.end()


@pytest.mark.parametrize("numbers", [("1", "2"), ("01", "02")])
@pytest.mark.parametrize("suffixed", [True, False])
def test_functions_against_the_numbers_leave_a_connector_to_its_rule(
    generating: SimpleNamespace, numbers: tuple[str, str], suffixed: bool
) -> None:
    """KiCad's 01/GND_01 says what 1/GND_1 says: GND is on pad 1, where JLC has VIN."""
    record = replace(recorded("C2286"), package_name="CONN-SMD_2P")
    record.symbol_pins = [SymbolPin("1", "VIN"), SymbolPin("2", "GND")]
    record.symbol_shapes = record.footprint_shapes = []
    generating.client.records["C2286"] = record
    drawn = two_pads("J1", "C2286", "My:Conn_2P", 0.7875, (0.875, 0.95))
    pads = tuple(
        pad._replace(
            number=number, pin_function=f"{name}_{number}" if suffixed else name
        )
        for pad, number, name in zip(drawn.pads, numbers, ("GND", "VIN"))
    )
    session = generating.board(generating.part(replace(drawn, pads=pads)))
    run = generating.open(session)
    run.gather_footprints()
    generating.answer()
    run.begin((generating.rule("C2286", 0, (0, 0)),))
    assert [row[5] for row in run._output.cpl_rows] == [0]
    run.check()
    assert [finding.title for finding in run.check_drc()] == [
        "J1: the check could not tell its rotation; your correction rule for the "
        "part number left it as it is"
    ]
    run.end()


def _connector_with_rounded_tabs() -> FootprintRecord:
    """Return KiCad's JST PH as EasyEDA could draw it, with pin 1 on the right.

    Its two mounting tabs have no number, and an arc for a corner.
    """
    tab = (
        '["PAD","{}",0,"",1,"",{},-114.2,0,null,["POLY",[{},-47.3,"L",{},-47.3,'
        '{},-181.1,{},-181.1,{},-57.3,"ARC",90,{},-47.3]],[],0,0,90,1,0]'
    )
    lines = [
        '["DOCTYPE","FOOTPRINT","1.8"]',
        '["PAD","e1",0,"",1,"1",39.4,112.2,0,null,["RECT",39.4,137.8,0],[],0,0,90,1,0]',
        '["PAD","e2",0,"",1,"2",-39.4,112.2,0,null,["RECT",39.4,137.8,0],[],0,0,90,1,0]',
        tab.format("e3", -131.9, -151.4, -102.4, -102.4, -161.4, -161.4, -151.4),
        tab.format("e4", 131.9, 112.4, 161.4, 161.4, 102.4, 102.4, 112.4),
    ]
    result = {"display_title": "CONN-SMD_2P-P2.00", "dataStr": "\n".join(lines)}
    return parse_puuid_response({"success": True, "result": result}, "tabs")


@pytest.mark.parametrize("cached", [False, True], ids=["fetched", "cached"])
@pytest.mark.parametrize("unread", ["tabs", "all pads"])
def test_a_footprint_that_cannot_be_read_whole_leaves_the_part_to_its_rule(
    generating: SimpleNamespace, unread: str, cached: bool
) -> None:
    """The two pins alone would turn the connector by 180° and move it 5.7 mm."""
    footprint = _connector_with_rounded_tabs()
    assert len(footprint.pads) == footprint.skipped_pads == 2
    if unread == "all pads":
        footprint = replace(footprint, pads=[], skipped_pads=4)
    generating.client.records["C1"] = ComponentRecord(
        "C1",
        "ok",
        symbol_pins=[SymbolPin("1", "1"), SymbolPin("2", "2")],
        puuid=footprint.puuid,
        package_name=footprint.package_name,
        pads=footprint.pads,
        footprint_shapes=footprint.footprint_shapes,
        skipped_pads=footprint.skipped_pads,
    )
    name = "JST_PH_S2B-PH-SM4-TB_1x02-1MP_P2.00mm_Horizontal"
    pads = with_functions(
        library_pads("Connector_JST", name), {"1": "Pin_1", "2": "Pin_2"}
    )
    drawn = BoardPart("J1", "C1", name, False, 0.0, tuple(pads), key="J1")
    if cached:
        earlier = generating.board(generating.part(drawn))
        earlier.footprints.gather()
        generating.answer()
        earlier.footprints.stop()
    asked = len(generating.client.documents)

    session = generating.board(generating.part(drawn))
    session.settings["jlcfootprint"]["exact_origin"] = True
    run = generating.open(session)
    run.gather_footprints()
    if not cached:
        generating.answer()
    assert len(generating.client.documents) - asked == (0 if cached else 2)
    run.begin((generating.rule("C1", 0, (0, 0)),))
    ((_reference, _value, _footprint, x, y, angle, _side),) = run._output.cpl_rows
    assert (float(x), float(y), angle) == (0, 0, 0)
    run.check()
    assert [finding.title for finding in run.check_drc()] == [
        "J1: the check could not tell its rotation; your correction rule for the "
        "part number left it as it is"
    ]
    run.end()


@pytest.mark.parametrize("missing", [False, True], ids=["unreadable", "missing"])
def test_a_footprint_without_one_readable_pad_is_no_missing_one(
    generating: SimpleNamespace, missing: bool
) -> None:
    """JLC's preview shows no checkerboard for it, so its turn is worth a warning."""
    client = generating.client
    client.records["C1"] = ComponentRecord("C1", "ok", puuid="odd", skipped_pads=2)
    if missing:
        client.missing.add("odd")
    drawn = two_pads("SW1", "C1", "My:Switch", 2.0, (1.0, 1.0))
    run = generating.open(generating.board(generating.part(drawn)))
    run.gather_footprints()
    generating.answer()
    run.begin(())
    run.check()
    (finding,) = run.check_drc()
    assert finding.severity.name == ("INFO" if missing else "WARNING")
    assert ("checkerboard" in finding.detail) is missing
    assert ("could not be read" in finding.detail) is not missing
    run.end()


def test_the_rules_place_the_parts_while_the_setting_is_off(
    generating: SimpleNamespace,
) -> None:
    """A run without the check asks nothing and reports nothing about it."""
    session = generating.board(generating.part(sot23("Q1")), enabled=False)
    run = generating.open(session)
    assert not run.uses_footprints
    run.begin((generating.rule("C2132", 90, (0, 0)),))
    run.check()
    assert run.check_drc() == []
    assert [row[5] for row in run._output.cpl_rows] == [90]
    run.end()
    assert generating.checks == []


def test_a_board_with_variants_keeps_the_rules_and_says_so(
    generating: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting has no effect there, which a user who turned it on should see."""
    session = generating.board(generating.part(sot23("Q1")))
    variants = SimpleNamespace(
        begin_generation=lambda: (session.read_board(), "Default"),
        validate_generation=lambda: None,
        end_generation=lambda: None,
    )
    monkeypatch.setattr(
        generating.fabrication,
        "begin_generation",
        lambda *_args: SimpleNamespace(bom_groups=(), cpl_rows=()),
    )
    monkeypatch.setattr(
        generating.fabrication, "get_part_consistency_warnings", lambda: {}
    )
    monkeypatch.setattr(generating.fabrication, "fill_zone_regions", lambda: [])
    monkeypatch.setattr(generating.fabrication, "abort_generation", lambda: None)
    run = generating.open(session, variants)
    assert not run.uses_footprints
    run.begin(())
    run.check()
    (finding,) = run.check_drc()
    assert finding.severity.name == "INFO"
    assert finding.title == (
        "Your correction rules place the parts, since this board has variants"
    )
    run.end()
    assert generating.checks == []
