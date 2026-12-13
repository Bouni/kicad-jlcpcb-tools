"""Tuning patterns reach the impedance review's fingerprints on real KiCad (#930).

The fixture holds a tuning pattern over two tracks, one with no members, and a
plain group. SWIG cannot make a generator, so the board is a file; it is in
KiCad 8's format so that KiCad 8 to 10 all load it. Each test also runs with
the pattern holding the plain group in place of its tracks: KiCad loads that,
though its tuning tool never makes one.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from impedance.pcbnew_adapter import snapshot_board
from impedance.source_evidence import acquire_source_evidence
from kicad_backend.swig.board_items import generator_items
from tests.native_kicad_support import native_bindings

pytestmark = [pytest.mark.native_kicad, pytest.mark.kicad_generators]
__all__ = ["native_bindings"]

_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "impedance_generators"
    / "tuning_patterns.kicad_pcb"
)
_PATTERN = "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a31"
_TRACKS = (
    '(members "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a11"'
    ' "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a12")'
)
_PLAIN_GROUP = '(members "6a1f0b8e-3c55-4d2a-9b61-0f2e7c4d8a21")'


def _fixture(members: str) -> str:
    """Return the fixture with the tuning pattern holding ``members``."""
    text = _FIXTURE.read_text(encoding="utf-8")
    assert text.count(_TRACKS) == 1
    return text.replace(_TRACKS, members)


def _load(pcbnew: Any, path: Path, text: str) -> Any:
    """Write the board to ``path`` and load it as KiCad would."""
    path.write_text(text, encoding="utf-8")
    return pcbnew.LoadBoard(str(path))


@pytest.mark.parametrize("members", [_TRACKS, _PLAIN_GROUP], ids=["tracks", "group"])
def test_a_tuning_pattern_is_reached_and_an_empty_one_counted(
    native_bindings: SimpleNamespace, tmp_path: Path, members: str
) -> None:
    """KiCad 8 keeps the empty pattern on load; KiCad 9 and 10 drop it."""
    pcbnew = native_bindings.pcbnew
    board = _load(pcbnew, tmp_path / "board.kicad_pcb", _fixture(members))

    found = generator_items(board, pcbnew)

    assert [str(item.m_Uuid.AsString()) for item in found.items] == [_PATTERN]
    assert found.unreached == len(board.Generators()) - 1
    formatter = pcbnew.PCB_IO_KICAD_SEXPR()
    formatter.Format(found.items[0])
    assert "tuning_pattern" in str(formatter.GetStringOutput(True))


@pytest.mark.parametrize("members", [_TRACKS, _PLAIN_GROUP], ids=["tracks", "group"])
def test_the_review_reads_a_board_with_tuning_patterns(
    native_bindings: SimpleNamespace, tmp_path: Path, members: str
) -> None:
    """#930: both reads raised a SWIG TypeError from Format() on such a board."""
    pcbnew = native_bindings.pcbnew
    path = tmp_path / "board.kicad_pcb"
    original = _fixture(members)
    board = _load(pcbnew, path, original)
    before = (
        snapshot_board(board, pcbnew).context_digest,
        acquire_source_evidence(board, pcbnew).payload,
    )

    # Only the tuning pattern's own setting changes, in the same file.
    changed = original.replace("(target_length 25)", "(target_length 26)", 1)
    assert changed != original
    board = _load(pcbnew, path, changed)
    after = (
        snapshot_board(board, pcbnew).context_digest,
        acquire_source_evidence(board, pcbnew).payload,
    )

    assert after[0] != before[0]
    assert after[1] != before[1]
