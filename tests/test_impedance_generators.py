"""Tuning patterns reach the impedance review's fingerprints (#930).

KiCad's bindings have no class for PCB_GENERATOR, so BOARD.Generators()
hands out bare pointers, and PCB_IO_KICAD_SEXPR.Format() refused them with a
SWIG TypeError that stopped the review on any board with a tuning pattern.
"""

from types import SimpleNamespace
from typing import Any

from impedance.pcbnew_adapter import snapshot_board
from impedance.source_evidence import acquire_source_evidence
from tests.test_impedance_board_copy import Board

_GENERATOR_T = 21


class _BoardItem:
    """A BOARD_ITEM proxy: the only thing Format() accepts."""

    def __init__(self, serialized: str, uuid: str = "", kind: int = 0) -> None:
        self.serialized = serialized
        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self._kind = kind
        self.group: Any = None

    def Type(self) -> int:
        return self._kind

    def GetParentGroup(self) -> Any:
        return self.group


class _Track(_BoardItem):
    """A routed track, read through its getters rather than formatted."""

    def GetLayer(self) -> int:
        return 0

    def GetWidth(self) -> int:
        return 200_000

    def GetStart(self) -> Any:
        return SimpleNamespace(x=0, y=0)

    def GetEnd(self) -> Any:
        return SimpleNamespace(x=1_000_000, y=0)

    def GetNetname(self) -> str:
        return "TUNED"


class _Pointer:
    """A bare SwigPyObject, as BOARD.Generators() returns on KiCad 8 to 10."""


class _Formatter:
    """Refuse anything but a BOARD_ITEM, with the message from issue #930."""

    def __init__(self) -> None:
        self._text = ""

    def Format(self, item: Any) -> None:
        if not isinstance(item, _BoardItem):
            raise TypeError(
                "in method 'PCB_IO_KICAD_SEXPR_Format', "
                "argument 2 of type 'BOARD_ITEM const *'"
            )
        self._text = item.serialized

    def GetStringOutput(self, _clear: bool = True) -> str:
        return self._text


def _kicad() -> SimpleNamespace:
    """Return a KiCad 9 pcbnew, where a member's parent group is a BOARD_ITEM."""
    return SimpleNamespace(
        GetMajorMinorVersion=lambda: "9.0",
        F_Cu=0,
        In1_Cu=4,
        B_Cu=2,
        BOARD_ITEM=_BoardItem,
        PCB_GENERATOR_T=_GENERATOR_T,
        PCB_IO_KICAD_SEXPR=_Formatter,
        PCB_VIA=type("PCB_VIA", (), {}),
        PCB_ARC=type("PCB_ARC", (), {}),
    )


class _Board(Board):
    """A board whose enabled layers answer both Seq() and CuStack()."""

    def GetEnabledLayers(self) -> Any:
        return SimpleNamespace(Seq=lambda: self.layers, CuStack=lambda: self.layers)


def _board(*, empty_patterns: int = 0) -> tuple[Board, _BoardItem]:
    """Return a board with one tuning pattern over its track, and any empty ones."""
    pattern = _BoardItem(
        '(generated (type tuning_pattern) (target_length 25) (members "t"))',
        uuid="pattern",
        kind=_GENERATOR_T,
    )
    track = _Track("", uuid="t")
    track.group = pattern
    board = _Board()
    board.filename = ""
    board.items["GetTracks"] = [track]
    board.items["GetDrawings"] = [
        _BoardItem('(gr_line (start 0 0) (end 1 0) (layer "Edge.Cuts"))')
    ]
    board.items["Generators"] = [_Pointer() for _ in range(1 + empty_patterns)]
    board.GetNetClasses = lambda: {}
    board.GetDesignSettings = lambda: SimpleNamespace(
        GetTrackWidth=lambda: 200_000, GetViasDimensionsList=lambda: ()
    )
    return board, pattern


def _fingerprints(board: Board) -> tuple[str, bytes]:
    """Read a board as the review does: its context digest and source evidence."""
    pcbnew = _kicad()
    return (
        snapshot_board(board, pcbnew).context_digest,
        acquire_source_evidence(board, pcbnew).payload,
    )


def test_the_review_reads_a_board_with_a_tuning_pattern() -> None:
    """#930: both reads formatted the bare pointer and raised a SWIG TypeError."""
    board, _ = _board()
    digest, evidence = _fingerprints(board)
    assert digest and evidence
    assert _fingerprints(board) == (digest, evidence)


def test_a_changed_tuning_pattern_changes_both_fingerprints() -> None:
    """The pattern is read, not skipped: its own settings reach both reads."""
    board, pattern = _board()
    before = _fingerprints(board)
    pattern.serialized = pattern.serialized.replace("25", "26")
    after = _fingerprints(board)
    assert after[0] != before[0]
    assert after[1] != before[1]


def test_an_empty_tuning_pattern_is_counted_in_both_fingerprints() -> None:
    """No member leads to it, so it cannot be read; it is counted instead."""
    with_one, _ = _board()
    with_two, _ = _board(empty_patterns=1)
    single = _fingerprints(with_one)
    double = _fingerprints(with_two)
    assert double[0] != single[0]
    assert double[1] != single[1]
    assert _fingerprints(with_two) == double
