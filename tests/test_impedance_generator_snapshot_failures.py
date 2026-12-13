"""Exercise generator edge cases through both complete source readers."""

from typing import Any, Optional

import pytest

from impedance.pcbnew_adapter import snapshot_board
from impedance.source_evidence import SourceSnapshotReader, acquire_source_evidence
from tests.test_impedance_source_evidence import _fixture


class _TypedGenerator:
    """Model a typed empty generator that native formatting deliberately omits."""

    def __init__(self, serialized: str) -> None:
        self.serialized = serialized
        self.formats = 0

    def Type(self) -> int:
        """Expose the generator discriminator used by the typed collection path."""
        return 91


def _typed_generator_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, list[_TypedGenerator]]:
    """Extend the effective-copper fixture with mutable typed native generators."""
    board, module, _ = _fixture(monkeypatch)
    generators: list[_TypedGenerator] = []
    board.Generators = lambda: generators
    original_formatter = module.PCB_IO_KICAD_SEXPR

    class Formatter(original_formatter):
        """Capture each generator's current native record at Format time."""

        def __init__(self) -> None:
            self.generator_output: Optional[str] = None

        def Format(self, item: Any) -> None:
            """Preserve ordinary fixture records while observing generator reads."""
            if isinstance(item, _TypedGenerator):
                item.formats += 1
                self.generator_output = item.serialized
            else:
                self.generator_output = None
                super().Format(item)

        def GetStringOutput(self, clear: bool) -> str:
            """Return the actual captured empty record instead of inventing context."""
            if self.generator_output is None:
                return super().GetStringOutput(clear)
            output = self.generator_output
            if clear:
                self.generator_output = None
            return output

    module.PCB_IO_KICAD_SEXPR = Formatter
    module.BOARD_ITEM = _TypedGenerator
    module.PCB_GENERATOR_T = 91
    return board, module, generators


@pytest.mark.parametrize("serialized", ["", " \n\t "])
def test_typed_empty_generators_preserve_snapshots_but_invalidate_source_reuse(
    monkeypatch: pytest.MonkeyPatch,
    serialized: str,
) -> None:
    """Omitted records leave context unchanged while their raw count stays fresh."""
    board, module, generators = _typed_generator_fixture(monkeypatch)
    acquire = lambda: acquire_source_evidence(board, module)
    build = lambda: snapshot_board(board, module)
    reader = SourceSnapshotReader()
    try:
        original_evidence = previous_evidence = acquire()
        original = previous = reader.read(acquire, build, owner_key=(1,))
        for count in (1, 2):
            generators.append(_TypedGenerator(serialized))
            assert len(generators) == count
            evidence = acquire()
            assert evidence != previous_evidence
            expected = build()
            assert expected == original
            assert expected.context_digest == original.context_digest
            current = reader.read(acquire, build, owner_key=(1,))
            assert current == expected
            assert current is not previous
            assert reader.read(acquire, build, owner_key=(1,)) is current
            assert all(generator.formats > 0 for generator in generators)
            previous, previous_evidence = current, evidence
        generators.clear()
        assert acquire() == original_evidence
        restored = reader.read(acquire, build, owner_key=(1,))
        assert restored == build() == original
        assert restored is not previous
        assert reader.statistics.builds == 4
        assert reader.statistics.hits == 2
        assert reader.statistics.fallbacks == 0
    finally:
        reader.close()
