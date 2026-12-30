"""Snapshot a board a test or a script holds, without opening it in an editor."""

from types import SimpleNamespace
from typing import Any, Optional

from impedance import board_snapshot
from impedance.board_snapshot import SnapshotSource, build_snapshot
from impedance.model import BoardSnapshot, CopperFeature
from kicad_backend import swig
from kicad_backend.records import BoardLayer, BoardLayers, CopperFacts
from kicad_backend.swig.copper import copper_layers, read_copper_facts, read_lands


def read_board(
    board: Any, pcbnew: Any, net_class_board: Optional[Any] = None
) -> SnapshotSource:
    """Read what a snapshot of a board is built from, as impedance reads it.

    The net classes are ``net_class_board``'s, if given, as for a variant's copy.
    """
    copper = copper_layers(board, pcbnew)
    output = SimpleNamespace(
        layers=lambda _guard: BoardLayers(
            len(copper), tuple(BoardLayer(name, name) for name in copper)
        ),
        copper_facts=lambda left_out, wants_outline, _guard: read_copper_facts(
            board,
            swig.read_net_classes(net_class_board or board),
            pcbnew,
            left_out,
            wants_outline,
        ),
    )
    getter = getattr(board, "GetFileName", None)
    path = str(getter()) if callable(getter) else ""
    return board_snapshot.read_source(output, path, None, lambda: None)


def snapshot_board(
    board: Any,
    pcbnew: Any,
    net_class_board: Optional[Any] = None,
    snapshots: Any = board_snapshot,
) -> BoardSnapshot:
    """Build the snapshot impedance would review the board with.

    ``snapshots`` is the loaded plugin's own ``board_snapshot`` module, for a
    snapshot its other modules take as theirs.
    """
    return snapshots.build_snapshot(read_board(board, pcbnew, net_class_board))


def copper_features(
    board: Any, pcbnew: Any, layers: dict[str, int]
) -> tuple[CopperFeature, ...]:
    """Read only a board's lands, from a double too small for a whole snapshot."""
    vias = [item for item in board.GetTracks() if "VIA" in type(item).__name__.upper()]
    facts = CopperFacts(tuple(layers), lands=read_lands(board, vias, layers, pcbnew))
    return build_snapshot(SnapshotSource(facts, ())).copper_features
