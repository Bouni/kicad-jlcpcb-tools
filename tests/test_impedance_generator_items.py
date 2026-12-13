"""Exercise opaque generator resolution without weakening the native type boundary."""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from impedance import board_copy
from impedance.render_context import GeneratorReadError, board_generator_items

_FIRST = "4f22a815-3048-42b3-86fa-eb71720d35ae"
_SECOND = "5f22a815-3048-42b3-86fa-eb71720d35ae"
_HEADER = '(general (thickness 1.6)) (layers (0 "F.Cu" signal)) (setup)'
_GENERATOR_TYPE = 91


class _Item:
    """Model a valid base wrapper whose generic Cast does not support generators."""

    def __init__(self, identifier: str = _FIRST, kind: int = _GENERATOR_TYPE) -> None:
        self.m_Uuid = SimpleNamespace(AsString=lambda: identifier)
        self.kind = kind

    def Type(self) -> int:
        """Return the native discriminator independently of the wrapper class."""
        return self.kind

    def Cast(self) -> Any:
        """Reject the unsupported dynamic cast even though base formatting is safe."""
        raise AssertionError("BOARD_ITEM.Cast cannot handle PCB_GENERATOR")


class _Indexed:
    """Model SWIG 4.5's broken iterator with usable indexed base wrappers."""

    def __init__(self, items: tuple[Any, ...]) -> None:
        self.items = items

    def __iter__(self) -> Iterator[Any]:
        raise AttributeError("SwigPyIterator has no next")

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, index: int) -> Any:
        return self.items[index]


def _record(identifier: str = _FIRST) -> str:
    """Include misleading quoted parentheses and a nested UUID that must be ignored."""
    return (
        f'(generated (uuid "{identifier}") (type tuning_pattern) '
        f'(name "quoted \\"(generated)\\"") (extension (uuid "{_SECOND}")) '
        '(members "track"))'
    )


class _Runtime:
    """Require shadow initialization, fresh output, live reads, and scoped lifetime."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.failure = ""
        self.raw: tuple[Any, ...] = (object(),)
        self.document = _HEADER + _record()
        self.resolved: dict[str, Any] = {_FIRST: _Item()}
        self.resolutions: list[str] = []
        self.source = SimpleNamespace(
            settings={"thickness": 1_600_000}, filename="unsaved"
        )
        self.source.Generators = lambda: self.raw
        self.source.ResolveItem = self.resolve
        runtime = self

        class Output:
            """Keep formatted native text alive for the formatter's borrowed pointer."""

            def __init__(self) -> None:
                self.text = ""

            def GetString(self) -> str:
                """Read only the output installed after priming reset m_out."""
                runtime.step("read")
                return self.text

        class Formatter:
            """Require the same context and output initialization as native KiCad."""

            def __init__(self) -> None:
                self.shadow: Any = None
                self.output: Any = None

            def FormatBoardToFormatter(self, output: Any, board: Any) -> None:
                """Model mutable initialization and its clearing of the output pointer."""
                assert board is not runtime.source
                assert board.alive
                assert board.settings == runtime.source.settings
                self.shadow = board
                output.text = "detached header"
                self.output = None
                runtime.step("prime")

            def SetOutputFormatter(self, output: Any) -> None:
                """Install a new output after mutable initialization."""
                assert output.text == ""
                self.output = output
                runtime.step("output")

            def Format(self, board: Any) -> None:
                """Accept a live BOARD but reject every opaque generator pointer."""
                assert board is runtime.source
                assert self.shadow.alive
                assert self.output is not None
                runtime.step("format")
                self.output.text = runtime.document

            def __del__(self) -> None:
                """Record destruction before the borrowed shadow closes on success."""
                runtime.events.append("destroy")

        self.module = SimpleNamespace(
            BOARD_ITEM=_Item,
            PCB_GENERATOR_T=_GENERATOR_TYPE,
            KIID=lambda value: value,
            STRING_FORMATTER=Output,
            PCB_IO_KICAD_SEXPR=Formatter,
        )
        monkeypatch.setattr(board_copy, "empty_board", self.empty)
        monkeypatch.setattr(board_copy, "_copy_settings", self.copy_settings)

    def step(self, name: str) -> None:
        """Record each actual operation and optionally fail that boundary."""
        self.events.append(name)
        if self.failure == name:
            raise RuntimeError(f"{name} unavailable")

    @contextmanager
    def empty(self, module: Any) -> Iterator[Any]:
        """Release the detached allocation on success and every failure path."""
        assert module is self.module
        shadow = SimpleNamespace(alive=True, settings=None)
        self.step("open")
        try:
            yield shadow
        finally:
            shadow.alive = False
            self.events.append("close")

    def copy_settings(self, source: Any, shadow: Any) -> None:
        """Copy values into detached storage without changing their source."""
        assert source is self.source
        shadow.settings = dict(source.settings)
        self.step("copy")

    def resolve(self, identifier: str) -> Any:
        """Resolve the current item by identity rather than discovery through members."""
        self.step("resolve")
        self.resolutions.append(identifier)
        return self.resolved.get(identifier)

    def read(self) -> tuple[int, tuple[Any, ...]]:
        """Invoke the public helper with the current mutable native state."""
        return board_generator_items(self.source, self.module)


@pytest.mark.parametrize("board", [SimpleNamespace(), SimpleNamespace(Generators=None)])
def test_absent_generators_need_no_native_type_or_formatter(board: Any) -> None:
    """Older boards preserve their existing empty context path."""
    assert board_generator_items(board, SimpleNamespace()) == (0, ())


@pytest.mark.parametrize("container", [(), _Indexed(())])
def test_empty_generators_need_no_native_type_or_formatter(container: Any) -> None:
    """An empty optional collection must not initialize any native snapshot machinery."""
    board = SimpleNamespace(Generators=lambda: container)
    assert board_generator_items(board, SimpleNamespace()) == (0, ())


@pytest.mark.parametrize("indexed", [False, True])
def test_typed_generators_keep_base_wrappers_without_cast_or_serialization(
    indexed: bool,
) -> None:
    """A supported base pointer is already sufficient for native Format."""
    first, second = _Item(), _Item(_SECOND)
    items = (first, second)
    container = _Indexed(items) if indexed else items
    board = SimpleNamespace(Generators=lambda: container)
    module = SimpleNamespace(BOARD_ITEM=_Item, PCB_GENERATOR_T=_GENERATOR_TYPE)
    assert board_generator_items(board, module) == (2, items)


def test_opaque_generator_resolves_complete_native_record_with_safe_lifetimes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only const Format receives the source, and no opaque item reaches Format."""
    runtime = _Runtime(monkeypatch)
    original = dict(runtime.source.settings), runtime.source.filename
    assert runtime.read() == (1, (runtime.resolved[_FIRST],))
    assert runtime.resolutions == [_FIRST]
    assert runtime.events == [
        "open",
        "copy",
        "prime",
        "output",
        "format",
        "read",
        "destroy",
        "close",
        "resolve",
    ]
    assert (runtime.source.settings, runtime.source.filename) == original


def test_mixed_generators_resolve_all_serializable_items_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An opaque entry cannot hide a second ungrouped generator."""
    runtime = _Runtime(monkeypatch)
    second = _Item(_SECOND)
    runtime.raw = (runtime.resolved[_FIRST], object())
    runtime.resolved[_SECOND] = second
    runtime.document += _record(_SECOND)
    assert runtime.read() == (2, (runtime.resolved[_FIRST], second))
    assert runtime.resolutions == [_FIRST, _SECOND]


def test_inventory_is_fresh_after_addition_removal_and_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previous UUID or borrowed object must not survive a later native inventory."""
    runtime = _Runtime(monkeypatch)
    first = runtime.read()[1][0]
    replacement = _Item()
    runtime.resolved[_FIRST] = replacement
    assert runtime.read()[1] == (replacement,)
    assert runtime.read()[1][0] is not first
    runtime.raw = (object(), object())
    runtime.resolved[_SECOND] = _Item(_SECOND)
    runtime.document += _record(_SECOND)
    assert runtime.read()[0] == 2
    runtime.document = _HEADER + _record(_SECOND)
    runtime.raw = (object(),)
    assert runtime.read() == (1, (runtime.resolved[_SECOND],))
    runtime.raw = ()
    assert runtime.read() == (0, ())


def test_empty_native_tuning_patterns_retain_raw_cardinality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native omission of ghost patterns is valid and must not drop source counts."""
    runtime = _Runtime(monkeypatch)
    runtime.raw = (object(), object())
    runtime.document = _HEADER
    assert runtime.read() == (2, ())
    assert runtime.resolutions == []


@pytest.mark.parametrize(
    "stage", ["copy", "prime", "output", "format", "read", "resolve"]
)
def test_native_failures_are_actionable_and_close_the_shadow(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """A failed fresh read must never be reported as an empty generator collection."""
    runtime = _Runtime(monkeypatch)
    runtime.failure = stage
    with pytest.raises(GeneratorReadError, match=f"{stage} unavailable"):
        runtime.read()
    assert runtime.events.count("close") == 1


@pytest.mark.parametrize(
    "document",
    [
        "",
        _HEADER + "garbage",
        _HEADER + '(generated (uuid "unterminated)',
        _HEADER + f'(generated (uuid "{_FIRST}")',
        _HEADER + '(generated (name "missing UUID"))',
        _HEADER + '(generated (uuid "invalid"))',
        _HEADER + f'(generated (uuid "{_FIRST}" "extra"))',
        _HEADER + f'(generated (uuid "{_FIRST}") (uuid "{_SECOND}"))',
        _HEADER + _record() + _record(),
    ],
)
def test_malformed_or_duplicate_generator_records_fail_closed(
    monkeypatch: pytest.MonkeyPatch, document: str
) -> None:
    """Balance, quoting, root boundaries, and identity are checked before resolution."""
    runtime = _Runtime(monkeypatch)
    runtime.document = document
    with pytest.raises(GeneratorReadError):
        runtime.read()
    assert runtime.resolutions == []
    assert runtime.events.count("close") == 1


@pytest.mark.parametrize("resolved", [None, object(), _Item(kind=-1), _Item(_SECOND)])
def test_uuid_resolution_requires_the_correct_typed_generator(
    monkeypatch: pytest.MonkeyPatch, resolved: Any
) -> None:
    """Missing, opaque, wrong-class, and wrong-identity results are not usable pointers."""
    runtime = _Runtime(monkeypatch)
    runtime.resolved[_FIRST] = resolved
    with pytest.raises(GeneratorReadError, match="resolve a native generator UUID"):
        runtime.read()


def test_native_record_count_cannot_exceed_raw_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contradictory inventory cannot certify complete source evidence."""
    runtime = _Runtime(monkeypatch)
    runtime.document += _record(_SECOND)
    with pytest.raises(GeneratorReadError, match="inconsistent generator counts"):
        runtime.read()
    assert runtime.resolutions == []


def test_typed_non_generator_is_rejected_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid BOARD_ITEM wrapper alone does not establish generator semantics."""
    runtime = _Runtime(monkeypatch)
    runtime.raw = (_Item(kind=-1),)
    with pytest.raises(GeneratorReadError, match="non-generator board item"):
        runtime.read()
    assert runtime.events == []


def test_collection_failure_does_not_use_previous_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The optional collection becoming unreadable is distinct from becoming empty."""
    runtime = _Runtime(monkeypatch)
    runtime.read()

    def failed() -> Any:
        """Simulate a live API failure after a successful read."""
        raise RuntimeError("native collection no longer readable")

    runtime.source.Generators = failed
    with pytest.raises(GeneratorReadError, match="no longer readable"):
        runtime.read()
