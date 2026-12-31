"""The wait's dialog in real wx: it follows the count, and its buttons end it."""

from collections.abc import Iterator
from itertools import count
import os
from types import SimpleNamespace
from typing import Any

import pytest

from jlcfootprint.controller import Waiting

from .native_wx_support import run_native
from .wx_harness import load_siblings

pytestmark = pytest.mark.native_wx


@pytest.fixture
def native() -> Iterator[SimpleNamespace]:
    """Load the real wait against the installed wx."""
    if os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1":
        pytest.skip("native wx checks require an enabled desktop session")
    wx = pytest.importorskip("wx")
    with load_siblings("_footprint_wait_native", ("footprint_wait",), {}) as modules:
        yield SimpleNamespace(wx=wx, module=modules["footprint_wait"])


def _dialogs(wx: Any, frame: Any) -> list[Any]:
    """Return the window's open modal dialogs, which it ends when KiCad closes it."""
    return [
        child
        for child in frame.GetChildren()
        if isinstance(child, wx.Dialog) and child.IsModal()
    ]


def test_the_dialog_follows_the_footprints_and_closes(native: SimpleNamespace) -> None:
    """Parts arrive while it is open; it is gone once the last one is there."""

    def exercise(frame: Any, wx: Any) -> None:
        shown: list[int] = []

        def waiting() -> Waiting:
            shown.append(len(_dialogs(wx, frame)))
            names = ("Q1", "Q2", "D1")[: max(0, 5 - len(shown))]
            return Waiting(names, 2.0 * len(names))

        result = native.module.wait_for_footprints(frame, waiting)
        assert result is native.module.WaitResult.ARRIVED
        assert shown == [0, 1, 1, 1, 1]
        wx.SafeYield()
        assert _dialogs(wx, frame) == []

    run_native(exercise)


@pytest.mark.parametrize(
    ("label", "result"), [("Skip", "SKIPPED"), ("Cancel", "CANCELLED")]
)
def test_a_button_ends_the_wait(
    native: SimpleNamespace, label: str, result: str
) -> None:
    """Skip and Cancel are both offered and each gives its own answer."""

    def exercise(frame: Any, wx: Any) -> None:
        polls = count(1)

        def waiting() -> Waiting:
            assert next(polls) < 50, f"{label} does not end the wait"
            for dialog in _dialogs(wx, frame):
                for child in dialog.GetChildren():
                    if isinstance(child, wx.Button) and child.GetLabelText() == label:
                        event = wx.CommandEvent(wx.wxEVT_BUTTON, child.GetId())
                        event.SetEventObject(child)
                        child.GetEventHandler().ProcessEvent(event)
            return Waiting(("Q1",), 2.0)

        ended = native.module.wait_for_footprints(frame, waiting)
        assert ended.name == result

    run_native(exercise)
