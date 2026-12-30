"""Board backends and reads for impedance tests whose window has a pcbnew double."""

from collections.abc import Callable
from dataclasses import replace
import importlib
from types import ModuleType, SimpleNamespace
from typing import Any, Optional

import pytest

from kicad_backend.fake import FakeBackend, board_info
from kicad_backend.guards import unguarded
from kicad_backend.records import BoardInfo, Capabilities
from kicad_backend.swig.dialects import select
from kicad_backend.swig.read import board_identity


class WindowBackend(FakeBackend):
    """Identify whatever board the window's pcbnew double has open.

    A test that closes the double's board or opens another one in it then sees
    the backend report the same, by the identity the SWIG backend computes.
    """

    def __init__(self, pcbnew: Any, version: str = "10.0") -> None:
        super().__init__()
        self._pcbnew = pcbnew
        self.set_kicad(version)

    def set_kicad(self, version: str) -> None:
        """Stand for KiCad ``version``, with what its dialect says it can do."""
        dialect = select(SimpleNamespace(GetMajorMinorVersion=lambda: version))
        self.capabilities = Capabilities(version, layer_plots=dialect.layer_plots)

    def info(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardInfo:
        """Describe the open board; raise BoardChanged when there is none."""
        guard = guard or unguarded
        guard()
        board = self._pcbnew.GetBoard()
        token = board_identity(board, guard)
        filename = str(board.GetFileName())
        guard()
        return board_info(filename, token=token)


def serve_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    integration: ModuleType,
    read: Callable[[Any], Any],
) -> None:
    """Have the controls read each board snapshot from ``read``.

    ``read`` is given the backend, or the view of an output variant. The checks
    around a read, the reuse of an equal one and the binding of its digest to
    the variant the controls name stay the controls' own.
    """
    source_reader = importlib.import_module(f"{integration.__package__}.source_reader")
    bind = importlib.import_module(
        f"{integration.__package__}.board_snapshot"
    )._output_digest

    def build(source: tuple[Any, Optional[str]]) -> Any:
        snapshot, variant = source
        if variant is None:
            return snapshot
        return replace(snapshot, context_digest=bind(snapshot.context_digest, variant))

    monkeypatch.setattr(
        integration,
        "read_source",
        lambda output, _path, variant, _guard: (read(output), variant),
    )
    monkeypatch.setattr(source_reader, "build_snapshot", build)
