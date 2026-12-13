"""Exercise generator discovery against real KiCad objects and serialization."""

from base64 import b64encode
from collections.abc import Callable
import hashlib
from pathlib import Path
import re
from time import perf_counter
from typing import Any, Optional

import pytest

from impedance.board_copy import NativeBoardOwner, empty_board
from impedance.render_context import board_generator_items
from tests.impedance_native_metrics import (
    NativeMetrics,
    assert_operation_budgets,
    isolate_with_metrics,
)
from tests.impedance_performance_fixtures import (
    PERFORMANCE_BUDGET_SECONDS,
    REPEATED_SAMPLES,
)
from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.native_wx_support import isolated_native

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad10_impedance,
    requires_native_plotting,
]
__all__ = ["native_bindings"]

FIXTURE = Path(__file__).parent / "fixtures/impedance/tuning-generator.kicad_pcb"
GENERATOR_ID = "4f22a815-3048-42b3-86fa-eb71720d35ae"
SECOND_GENERATOR_ID = "9536e6ed-311a-4f15-a6e5-dbb0e2dbda18"
_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|[()]|[^\s()]+')


def _load_fixture(
    pcbnew: Any, directory: Path, document: Optional[str] = None
) -> NativeBoardOwner:
    """Own a disposable parser allocation without changing the checked-in fixture."""
    path = directory / "tuning.kicad_pcb"
    path.write_text(
        FIXTURE.read_text(encoding="utf-8") if document is None else document,
        encoding="utf-8",
    )
    board = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(path), None)
    assert board is not None
    owner = NativeBoardOwner(board, pcbnew.BOARD.__swig_destroy__)
    try:
        board.SetFileName(str(path))
    except BaseException:
        owner.close()
        raise
    return owner


def _known_generator(pcbnew: Any, board: Any, identifier: str = GENERATOR_ID) -> Any:
    """Resolve a fixture UUID independently of generator discovery."""
    item = board.ResolveItem(pcbnew.KIID(identifier), True)
    assert isinstance(item, pcbnew.BOARD_ITEM)
    assert item.Type() == pcbnew.PCB_GENERATOR_T
    return item


def _format_item(pcbnew: Any, item: Any) -> str:
    """Use the native serializer as the oracle for a known typed board item."""
    formatter = pcbnew.PCB_IO_KICAD_SEXPR()
    formatter.Format(item)
    return str(formatter.GetStringOutput(True)).strip()


def _generator_records(pcbnew: Any, board: Any) -> tuple[int, tuple[str, ...]]:
    """Require safe returned items and collect the records KiCad actually emits."""
    count, items = board_generator_items(board, pcbnew)
    records = []
    for item in items:
        assert isinstance(item, pcbnew.BOARD_ITEM)
        assert item.Type() == pcbnew.PCB_GENERATOR_T
        record = _format_item(pcbnew, item)
        if record:
            records.append(record)
    return count, tuple(sorted(records))


def _geometry_records(pcbnew: Any, board: Any) -> tuple[tuple[object, ...], ...]:
    """Read native geometry through indexed containers, independently of the helper."""
    records = []
    for name in ("Tracks", "Footprints", "Drawings", "Zones"):
        collection = getattr(board, name)()
        for index in range(len(collection)):
            item = collection[index]
            records.append(
                (
                    name,
                    str(item.m_Uuid.AsString()),
                    int(item.GetFlags()),
                    bool(item.thisown),
                    _format_item(pcbnew, item),
                )
            )
    return tuple(sorted(records))


def _source_state(pcbnew: Any, board: Any) -> tuple[object, ...]:
    """Capture observable source state without consulting generator discovery."""
    generator = _known_generator(pcbnew, board)
    return (
        int(board.GetFlags()),
        int(board.GetTimeStamp()),
        bool(board.thisown),
        str(board.GetFileName()),
        str(board.GetProject()),
        tuple(sorted(board.GetProperties().items())),
        tuple(
            (layer, str(board.GetLayerName(layer)), int(board.GetLayerType(layer)))
            for layer in board.GetEnabledLayers().Seq()
        ),
        int(board.GetDesignSettings().GetBoardThickness()),
        int(board.GetNetCount()),
        len(board.Generators()),
        int(generator.GetFlags()),
        bool(generator.thisown),
        _format_item(pcbnew, generator),
        _geometry_records(pcbnew, board),
    )


def _font_settings(pcbnew: Any, board: Any) -> tuple[tuple[str, str, str], ...]:
    """Read font choices directly, without invoking either native formatter."""
    result = []
    drawings = board.Drawings()
    for index in range(len(drawings)):
        item = drawings[index]
        if item.Type() == pcbnew.PCB_TEXT_T:
            text = pcbnew.Cast_to_PCB_TEXT(item)
            result.append(
                (
                    str(text.m_Uuid.AsString()),
                    str(text.GetFontProp()),
                    str(text.GetFontName()),
                )
            )
    return tuple(sorted(result))


def _embedded_record(document: str) -> str:
    """Extract the exact embedded payload from independently prepared input text."""
    start = document.index("(embedded_files")
    depth = 0
    for match in _TOKENS.finditer(document, start):
        if match.group() == "(":
            depth += 1
        elif match.group() == ")":
            depth -= 1
            if depth == 0:
                return document[start : match.end()]
    raise AssertionError("The native fixture has incomplete embedded file data")


def _serialize_donor(pcbnew: Any, directory: Path, document: str) -> str:
    """Normalize fixture data on a separate allocation before loading the source."""
    with _load_fixture(pcbnew, directory, document) as donor:
        output = pcbnew.STRING_FORMATTER()
        formatter = pcbnew.PCB_IO_KICAD_SEXPR()
        try:
            formatter.FormatBoardToFormatter(output, donor)
            return str(output.GetString())
        finally:
            del formatter


def _font_document(pcbnew: Any, directory: Path) -> str:
    """Create retained font bytes whose first source read must not remove them."""
    document = FIXTURE.read_text(encoding="utf-8")
    closing = document.rindex(")")
    document = (
        document[:closing]
        + '(gr_text "Generator font preservation" (at 10 10) (layer "F.SilkS")'
        '(effects (font (face "DejaVu Sans") (size 1 1))))'
        "(embedded_fonts yes))"
    )
    document = _serialize_donor(pcbnew, directory, document)
    assert "(type font)" in _embedded_record(document)
    assert "(embedded_fonts yes)" in document
    return document.replace("(embedded_fonts yes)", "(embedded_fonts no)")


def _model_payload() -> bytes:
    """Generate a real VRML grid mesh with over one MiB of model data."""
    side = 160
    points = "\n".join(
        f"{x}.000 {y}.000 {(x + y) % 7}.000," for y in range(side) for x in range(side)
    )
    faces = []
    for y in range(side - 1):
        for x in range(side - 1):
            vertex = y * side + x
            faces.extend(
                (
                    f"{vertex}, {vertex + 1}, {vertex + side}, -1,",
                    f"{vertex + 1}, {vertex + side + 1}, {vertex + side}, -1,",
                )
            )
    return (
        "#VRML V2.0 utf8\nShape { geometry IndexedFaceSet {\n"
        "coord Coordinate { point [\n"
        + points
        + "\n] }\ncoordIndex [\n"
        + "\n".join(faces)
        + "\n] solid FALSE } }\n"
    ).encode("ascii")


def _raw_zstd(payload: bytes) -> bytes:
    """Encode valid Zstd raw blocks without introducing a test-only dependency."""
    # Zstandard format: magic, single segment, 4-byte content size, raw blocks.
    # https://github.com/facebook/zstd/blob/dev/doc/zstd_compression_format.md
    result = bytearray(b"\x28\xb5\x2f\xfd\xa0")
    result.extend(len(payload).to_bytes(4, "little"))
    block_size = 128 * 1024
    for offset in range(0, len(payload), block_size):
        block = payload[offset : offset + block_size]
        last = offset + len(block) == len(payload)
        result.extend(((len(block) << 3) | int(last)).to_bytes(3, "little"))
        result.extend(block)
    return bytes(result)


def _model_document(pcbnew: Any, directory: Path) -> tuple[str, int]:
    """Load genuine model bytes through KiCad and retain its normalized checksum."""
    payload = _model_payload()
    assert len(payload) >= 1024 * 1024
    encoded = b64encode(_raw_zstd(payload)).decode("ascii")
    data = "\n".join(
        encoded[offset : offset + 76] for offset in range(0, len(encoded), 76)
    )
    # EMBEDDED_FILES::DecompressAndDecode accepts legacy SHA-256 and updates it
    # to the current checksum. Serialize only the donor to normalize that field.
    # https://github.com/KiCad/kicad-source-mirror/blob/10.0.8/common/embedded_files.cpp
    original_checksum = hashlib.sha256(payload).hexdigest()
    embedded = (
        '(embedded_files (file (name "generator-grid.wrl") (type model)'
        f'(data |{data}|) (checksum "{original_checksum}")))'
    )
    document = FIXTURE.read_text(encoding="utf-8")
    document = document[: document.rindex(")")] + embedded + ")"
    document = _serialize_donor(pcbnew, directory, document)
    embedded = _embedded_record(document)
    assert "(type model)" in embedded
    checksum = re.search(r'\(checksum "([^"]+)"\)', embedded)
    assert checksum is not None
    # KiCad updates the hash only after decoding and validating the payload.
    # Merely retaining the model record would not prove successful decoding.
    assert checksum.group(1) != original_checksum
    return document, len(payload)


def _const_document(pcbnew: Any, board: Any) -> str:
    """Read native embedded data without invoking mutable formatting on the source."""
    with empty_board(pcbnew) as shadow:
        for suffix in (
            "DesignSettings",
            "EnabledLayers",
            "PageSettings",
            "TitleBlock",
            "Properties",
        ):
            getattr(shadow, "Set" + suffix)(getattr(board, "Get" + suffix)())
        for layer in board.GetEnabledLayers().Seq():
            shadow.SetLayerName(layer, board.GetLayerName(layer))
            shadow.SetLayerType(layer, board.GetLayerType(layer))
        formatter = pcbnew.PCB_IO_KICAD_SEXPR()
        initial = pcbnew.STRING_FORMATTER()
        formatter.FormatBoardToFormatter(initial, shadow)
        output = pcbnew.STRING_FORMATTER()
        formatter.SetOutputFormatter(output)
        try:
            formatter.Format(board)
            return str(output.GetString())
        finally:
            del formatter


def _multiple_pattern_document() -> str:
    """Split the fixture's members between two independently identified patterns."""
    document = FIXTURE.read_text(encoding="utf-8")
    start = document.index("\n\t(generated\n")
    end = document.rindex("\n)")
    pattern = document[start:end]
    members = re.search(r"\(members\s+([^)]*)\)", pattern)
    assert members is not None
    identifiers = members.group(1).split()
    assert len(identifiers) > 1
    midpoint = len(identifiers) // 2
    first = re.sub(
        r"\(members\s+[^)]*\)",
        "(members " + " ".join(identifiers[:midpoint]) + ")",
        pattern,
        count=1,
    )
    second = re.sub(
        r"\(members\s+[^)]*\)",
        "(members " + " ".join(identifiers[midpoint:]) + ")",
        pattern,
        count=1,
    )
    second = second.replace(GENERATOR_ID, SECOND_GENERATOR_ID).replace(
        '"Tuning Pattern"', '"Second tuning pattern"'
    )
    return document[:start] + first + second + document[end:]


def test_native_generator_items_match_known_uuid_serialization(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Verify opaque collection entries yield the complete native generated record."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path) as board:
        expected = _format_item(pcbnew, _known_generator(pcbnew, board))
        assert expected.startswith("(generated")
        assert "target_length" in expected and "members" in expected
        assert _generator_records(pcbnew, board) == (1, (expected,))
        assert _generator_records(pcbnew, board) == (1, (expected,))


@pytest.mark.parametrize("change", ["name", "membership"])
def test_native_generator_reads_follow_unsaved_changes(
    request: pytest.FixtureRequest, tmp_path: Path, change: str
) -> None:
    """Keep generator-only changes visible while file bytes and copper stay fixed."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path) as board:
        path = Path(board.GetFileName())
        file_bytes = path.read_bytes()
        geometry = _geometry_records(pcbnew, board)
        before = _generator_records(pcbnew, board)
        generator = _known_generator(pcbnew, board)
        group = pcbnew.Cast_to_PCB_GROUP(generator)
        if change == "name":
            group.SetName("Unsaved generator name")
        else:
            members = group.GetItemsDeque()
            assert len(members) > 1
            group.RemoveItem(members[0])
        expected = _format_item(pcbnew, generator)
        assert _generator_records(pcbnew, board) == (1, (expected,))
        assert _generator_records(pcbnew, board) != before
        assert _geometry_records(pcbnew, board) == geometry
        assert path.read_bytes() == file_bytes


def test_native_empty_generator_preserves_count_without_a_serialized_record(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Retain the live count of a ghost pattern KiCad intentionally omits."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path) as board:
        generator = _known_generator(pcbnew, board)
        pcbnew.Cast_to_PCB_GROUP(generator).RemoveAll()
        assert len(board.Generators()) == 1
        assert _format_item(pcbnew, generator) == ""
        before = _source_state(pcbnew, board)
        assert _generator_records(pcbnew, board) == (1, ())
        assert _source_state(pcbnew, board) == before


def test_native_multiple_generators_include_populated_and_empty_patterns(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Retain every populated pattern when a sibling becomes empty."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with _load_fixture(pcbnew, tmp_path, _multiple_pattern_document()) as board:
        first = _known_generator(pcbnew, board)
        second = _known_generator(pcbnew, board, SECOND_GENERATOR_ID)
        expected = tuple(
            sorted((_format_item(pcbnew, first), _format_item(pcbnew, second)))
        )
        assert all(expected)
        assert _generator_records(pcbnew, board) == (2, expected)
        pcbnew.Cast_to_PCB_GROUP(second).RemoveAll()
        assert _generator_records(pcbnew, board) == (2, (_format_item(pcbnew, first),))


@pytest.mark.parametrize("embedded_font", [False, True])
def test_native_generator_reads_preserve_source_state_and_embedded_files(
    request: pytest.FixtureRequest, tmp_path: Path, embedded_font: bool
) -> None:
    """Preserve native state, font data, ownership and source bytes during discovery."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    document = _font_document(pcbnew, tmp_path) if embedded_font else None
    embedded = _embedded_record(document) if document is not None else ""
    with _load_fixture(pcbnew, tmp_path, document) as board:
        _known_generator(pcbnew, board).SetSelected()
        fonts = _font_settings(pcbnew, board)
        source = _source_state(pcbnew, board)
        path = Path(board.GetFileName())
        file_bytes = path.read_bytes()
        # The first full source serialization must occur in the helper. The
        # expected embedded bytes came from a distinct donor allocation, so a
        # mutation during the first discovery cannot become the baseline.
        for _ in range(3):
            count, records = _generator_records(pcbnew, board)
            assert count == 1 and len(records) == 1
            assert _font_settings(pcbnew, board) == fonts
            assert _source_state(pcbnew, board) == source
            if embedded_font:
                assert _embedded_record(_const_document(pcbnew, board)) == embedded
        assert path.read_bytes() == file_bytes


def test_native_generator_reads_with_embedded_model_stay_within_interaction_budget(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    """Keep repeated model-data discovery within the existing native budget."""
    if isolate_with_metrics(
        request,
        monkeypatch,
        record_property,
        "KICAD_GENERATOR_MODEL_BUDGET_CHILD",
        native="kicad",
    ):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    document, payload_bytes = _model_document(pcbnew, tmp_path)
    embedded = _embedded_record(document)
    metrics = NativeMetrics()
    with _load_fixture(pcbnew, tmp_path, document) as board:
        expected = _format_item(pcbnew, _known_generator(pcbnew, board))
        source = _source_state(pcbnew, board)
        for sample in range(REPEATED_SAMPLES):
            started = perf_counter()
            records = _generator_records(pcbnew, board)
            elapsed = perf_counter() - started
            metrics.samples.append(
                {
                    "sample": sample,
                    "cold": sample == 0,
                    "generator_read_seconds": elapsed,
                    "strict_generator_read_target_seconds": PERFORMANCE_BUDGET_SECONDS,
                    "model_payload_bytes": payload_bytes,
                    "embedded_record_bytes": len(embedded.encode("utf-8")),
                }
            )
            metrics.dump(record_property)
            assert records == (1, (expected,))
            assert _source_state(pcbnew, board) == source
            assert _embedded_record(_const_document(pcbnew, board)) == embedded
        assert_operation_budgets(metrics.samples, "generator_read_seconds")


def test_native_generator_free_board_needs_no_serializer(
    request: pytest.FixtureRequest,
) -> None:
    """Read empty native collections without requiring generator-specific bindings."""
    if isolated_native(request, "KICAD_GENERATORS_CHILD", native="kicad"):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    with empty_board(pcbnew) as board:
        assert board_generator_items(board, object()) == (0, ())
