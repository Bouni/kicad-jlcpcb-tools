"""What the SWIG backend records of a board's net classes and coupled nets.

The digest made from them is tested with the impedance review, on the same
doubles.
"""

from typing import Any, Callable

import pytest

from kicad_backend.records import CoupledNets, NetClassFacts, NetClassSettings
from kicad_backend.swig.net_classes import read_coupled_nets, read_net_classes

from .test_impedance_native_pairing import PairBoard
from .test_impedance_netclass_native import (
    NativeBoard,
    NativeClass,
    NativeNet,
    OpaqueVectorClass,
)


def test_every_class_and_every_named_net_is_read() -> None:
    """Classes no net has are read too, and the net without a name is not."""
    facts = read_net_classes(NativeBoard())

    assert facts.error == ""
    names = [name for name, _settings in facts.definitions]
    assert names[0] == "Default"
    assert sorted(names) == ["Default", "Label only", "USB", "Unused"]
    assert {item.net: item.classes for item in facts.memberships} == {
        "POWER": ("Default",),
        "USB_D+": ("Default", "USB"),
        "USB_D-": ("Label only", "USB"),
    }


def test_the_records_outlive_a_change_to_the_board() -> None:
    """They hold plain values, so a later edit in KiCad shows only in a new read."""
    board = NativeBoard()
    before = read_net_classes(board)
    board.settings.classes["USB"].parameters["TrackWidth"] += 1
    after = read_net_classes(board)

    widths = [
        dict(dict(facts.definitions)["USB"].constraints)["TrackWidth"]
        for facts in (before, after)
    ]
    assert widths[1] == widths[0] + 1
    assert all(
        isinstance(settings, NetClassSettings) for _name, settings in before.definitions
    )


def test_coupled_nets_list_every_named_net_and_each_pair_once() -> None:
    """A caller can tell a net with no partner from one KiCad does not know."""
    board = PairBoard()
    found = read_coupled_nets(board)

    assert found.error == ""
    assert found.pairs == (("USB_D+", "USB_D-"),)
    assert set(found.nets) == {name for name in board.nets if name}


def _rename_default(board: NativeBoard) -> None:
    board.settings.default.name = "Other"


def _count_priority_as_true(board: NativeBoard) -> None:
    board.settings.classes["USB"].priority = True


def _repeat_a_net_name(board: NativeBoard) -> None:
    board.nets["again"] = NativeNet("POWER", 99)


def _give_a_negative_net_code(board: NativeBoard) -> None:
    board.nets["POWER"].code = -1


def _answer_membership(answer: Any) -> Callable[[NativeBoard], None]:
    """Make KiCad answer ``answer`` for every class a net might have."""

    def change(board: NativeBoard) -> None:
        native = OpaqueVectorClass((NativeClass("USB"),))
        vars(native)["ContainsNetclassWithName"] = lambda _name: answer
        board.settings.effective["USB_D+"] = native

    return change


@pytest.mark.parametrize(
    "change, error",
    [
        (_rename_default, "invalid Default net class"),
        (_count_priority_as_true, "invalid net-class priority"),
        (_repeat_a_net_name, "duplicate or invalid board nets"),
        (_give_a_negative_net_code, "duplicate or invalid board nets"),
        (_answer_membership(False), "no effective net-class constituents"),
        (_answer_membership(1), "invalid class membership"),
    ],
)
def test_net_classes_that_contradict_themselves_are_refused(
    change: Callable[[NativeBoard], None], error: str
) -> None:
    """A wrong class would match the wrong tracks, so none is given."""
    board = NativeBoard()
    change(board)
    facts = read_net_classes(board)

    assert error in facts.error
    assert facts == NetClassFacts(error=facts.error)


def test_a_net_paired_with_itself_is_refused() -> None:
    """Its partner has none, so only the net itself shows what is wrong."""
    board = PairBoard()
    board.partners = {"USB_D+": board.nets["USB_D+"], "USB_D-": None, "POWER": None}
    found = read_coupled_nets(board)

    assert "'USB_D+' with itself" in found.error
    assert found == CoupledNets(error=found.error)


class _Closed:
    """A board whose every getter fails without saying why."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError


@pytest.mark.parametrize(
    "read, empty",
    [(read_net_classes, NetClassFacts()), (read_coupled_nets, CoupledNets())],
)
def test_a_failed_read_always_has_an_error(read: Any, empty: Any) -> None:
    """An exception with no text must not read as a board with no classes."""
    facts = read(_Closed())

    assert facts.error
    assert facts != empty
    assert facts == type(empty)(error=facts.error)
