"""Read the text a board shows, with its project's variables filled in."""

from copy import deepcopy
import json
from types import SimpleNamespace
from typing import Any

import pytest

from impedance.render_context import unplotted_layers
from kicad_backend.swig import text_context
from kicad_backend.swig.text_context import TextContextError, resolve_text_context


def text_context_records(board: Any, pcbnew_module: Any) -> tuple[str, ...]:
    """Read the text records impedance asks for on a three-layer board."""
    layers = unplotted_layers(("F.Cu", "In1.Cu", "B.Cu"))
    return text_context.text_context_records(board, pcbnew_module, layers)


class NativeText:
    """Resolve a real mutable raw string against source-only project variables."""

    def __init__(self, uid: str, raw: str, kind: str = "PCB_TEXT") -> None:
        self.uid, self.raw, self.kind = uid, raw, kind
        self.context = {"VERSION": "revision B", "PROJECTNAME": "RF board"}
        self.position = (1200, 3400)
        self.style = ("F.SilkS", 90, 1000)
        self.writes: list[str] = []
        self.visible = True

    @property
    def m_Uuid(self) -> Any:
        """Return stable native identity rather than a wrapper object address."""
        return SimpleNamespace(AsString=lambda: self.uid)

    def GetClass(self) -> str:
        """Use native GetClass spellings, including BARCODE's special spelling."""
        return self.kind

    def GetText(self) -> str:
        """Read the actual stored text, retaining variable syntax."""
        return self.raw

    def _shown(self) -> str:
        """Expand known variables and model one native brace-token decoding pass."""
        value = self.raw
        for key, replacement in self.context.items():
            value = value.replace("${" + key + "}", replacement)
        return value.replace("{brace}", "{")

    def GetShownText(self, allow_extra: bool) -> str:
        """Match the actual plotter's True parameter, not a guessed no-argument API."""
        assert allow_extra is True
        return self._shown()

    def SetText(self, value: str) -> None:
        """Change state so later native shown-text verification is meaningful."""
        self.writes.append(value)
        self.raw = value

    def IsVisible(self) -> bool:
        """Retain native field visibility independently of the stored text."""
        return self.visible

    def GetLayer(self) -> int:
        """Read the same mutable layer subsequently serialized by the fixture."""
        return {
            "F.Cu": 0,
            "B.Cu": 2,
            "In1.Cu": 4,
            "B.Adhes": 32,
            "F.Adhes": 33,
            "F.SilkS": 37,
            "B.SilkS": 36,
            "Edge.Cuts": 44,
            "F.Fab": 49,
            "F.CrtYd": 47,
            "B.CrtYd": 46,
            "Dwgs.User": 40,
            "Cmts.User": 41,
            "Eco1.User": 42,
            "Eco2.User": 43,
            "Rescue": 59,
        }[self.style[0]]

    def Cast(self) -> Any:
        """Already typed fields must never use the incomplete generic Cast switch."""
        raise AssertionError("Do not cast a typed text item")


class Barcode(NativeText):
    """Preserve PCB_BARCODE's different native shown-text signature."""

    def __init__(self, uid: str, raw: str) -> None:
        super().__init__(uid, raw, "BARCODE")

    def GetShownText(self) -> str:
        """Require no positional boolean, as in the installed native binding."""
        return self._shown()


class Footprint:
    """Expose all fields once and independent graphical children."""

    def __init__(self, fields: tuple[Any, ...], graphics: tuple[Any, ...]) -> None:
        self.fields, self.graphics = fields, graphics

    def GetClass(self) -> str:
        """Identify the native footprint container."""
        return "FOOTPRINT"

    def GetFields(self) -> tuple[Any, ...]:
        """Include reference, value and user fields exactly once."""
        return self.fields

    def GraphicalItems(self) -> tuple[Any, ...]:
        """Read footprint-local drawings."""
        return self.graphics


class Table:
    """Allow typed future bindings but also reproduce KiCad10's opaque cells."""

    def __init__(self, cells: tuple[Any, ...], serialized: str = "") -> None:
        self.cells, self.serialized = cells, serialized

    def GetClass(self) -> str:
        """Identify a table independently of text item types."""
        return "PCB_TABLE"

    def GetCells(self) -> tuple[Any, ...]:
        """Model a runtime with typed, iterable cells when explicitly enabled."""
        return self.cells


class Board:
    """Hold independent PCB containers without any project-attachment API."""

    def __init__(
        self, drawings: tuple[Any, ...] = (), footprints: tuple[Footprint, ...] = ()
    ) -> None:
        self.drawings, self.footprints = drawings, footprints

    def GetDrawings(self) -> tuple[Any, ...]:
        """Read the top-level native drawing collection."""
        return self.drawings

    def GetFootprints(self) -> tuple[Footprint, ...]:
        """Read footprint containers without mutating their contents."""
        return self.footprints


class NativePointer:
    """Expose only SWIG's terminal address conversion, without Python identity."""

    def __init__(self, address: int) -> None:
        self.address = address

    def __int__(self) -> int:
        """Different terminal wrappers may denote one native allocation."""
        return self.address


def native_pointer(address: int, depth: int) -> Any:
    """Model BOARD().this retaining another BOARD before the terminal pointer."""
    pointer: Any = NativePointer(address)
    for _ in range(depth):
        pointer = SimpleNamespace(this=pointer)
    return pointer


def module(*, typed_cells: bool = False) -> Any:
    """Offer only audited native APIs, with explicit table-cell availability."""

    class IO:
        text = ""

        def Format(self, item: Any) -> None:
            self.text = item.serialized

        def GetStringOutput(self, clear: bool) -> str:
            assert clear
            return self.text

    names = {
        0: "F.Cu",
        2: "B.Cu",
        4: "In1.Cu",
        32: "B.Adhes",
        33: "F.Adhes",
        37: "F.SilkS",
        36: "B.SilkS",
        44: "Edge.Cuts",
        49: "F.Fab",
        47: "F.CrtYd",
        46: "B.CrtYd",
        40: "Dwgs.User",
        41: "Cmts.User",
        42: "Eco1.User",
        43: "Eco2.User",
        59: "Rescue",
    }
    display_names = {
        "F.Adhes": "F.Adhesive",
        "B.Adhes": "B.Adhesive",
        "F.SilkS": "F.Silkscreen",
        "B.SilkS": "B.Silkscreen",
        "F.CrtYd": "F.Courtyard",
        "B.CrtYd": "B.Courtyard",
        "Dwgs.User": "User.Drawings",
        "Cmts.User": "User.Comments",
        "Eco1.User": "User.Eco1",
        "Eco2.User": "User.Eco2",
    }

    def display_name(layer_id: int) -> str:
        """Model LayerName's display strings independently from file-format names."""
        name = names[layer_id]
        return display_names.get(name, name)

    result = SimpleNamespace(
        PCB_IO_KICAD_SEXPR=IO,
        LayerName=display_name,
        LSET=SimpleNamespace(Name=names.__getitem__),
    )
    if typed_cells:
        result.PCB_TABLECELL = NativeText
    return result


def test_footprint_fields_graphics_tables_and_barcode_are_enumerated() -> None:
    """Exercise all audited containers and the special barcode call signature."""
    field = NativeText("field", "${VERSION}", "PCB_FIELD")
    graphic = NativeText("graphic", "${VERSION}", "PCB_TEXTBOX")
    cell = NativeText("cell", "${VERSION}", "PCB_TABLECELL")
    barcode = Barcode("barcode", "${VERSION}")
    source = Board((barcode,), (Footprint((field,), (graphic, Table((cell,)))),))
    values = resolve_text_context(source, module(typed_cells=True))
    assert {value.item_id: value.shown_text for value in values} == dict.fromkeys(
        ("barcode", "field", "graphic", "cell"), "revision B"
    )
    assert all(item.writes == [] for item in (field, graphic, cell, barcode))


def test_text_records_detect_unsaved_project_changes_but_ignore_item_order() -> None:
    """Invalidate review on live project changes even when raw text is identical."""
    first = NativeText("one", "${VERSION}")
    second = Barcode("two", "literal")
    board = Board((first, second))
    original = text_context_records(board, module())
    board.drawings = (second, first)
    assert text_context_records(board, module()) == original
    first.context["VERSION"] = "unsaved revision C"
    assert first.GetText() == "${VERSION}"
    assert text_context_records(board, module()) != original
    assert all(item.writes == [] for item in board.drawings)


def test_hidden_field_edits_do_not_change_review_text_records() -> None:
    """Adding, editing, clearing and deleting unshown metadata preserves review."""
    footprint = Footprint((), ())
    board = Board(footprints=(footprint,))
    original = text_context_records(board, module())
    field = NativeText("new-lcsc-field", "C123", "PCB_FIELD")
    field.visible = False
    footprint.fields = (field,)
    for value in ("C123", "C456", ""):
        field.SetText(value)
        assert text_context_records(board, module()) == original
    footprint.fields = ()
    assert text_context_records(board, module()) == original


@pytest.mark.parametrize("kind", ["PCB_TEXT", "PCB_FIELD", "PCB_TEXTBOX"])
@pytest.mark.parametrize("layer", ["F.Fab", "F.CrtYd", "Dwgs.User"])
def test_nonplotted_text_is_not_an_approval_dependency(kind: str, layer: str) -> None:
    """Layer exclusion applies to fields and both board and footprint text."""
    item = NativeText("nonplotted", "${VERSION}", kind)
    item.style = (layer, 90, 1000)
    board = Board((item,))
    original = text_context_records(board, module())
    item.context["VERSION"] = "unplotted revision"
    item.SetText("${VERSION} changed")
    assert text_context_records(board, module()) == original
    assert (
        resolve_text_context(board, module())[0].shown_text
        == "unplotted revision changed"
    )
    item.style = ("F.SilkS", 90, 1000)
    assert text_context_records(board, module()) != original
    item.style = (layer, 90, 1000)
    assert text_context_records(board, module()) == original


@pytest.mark.parametrize("kind", ["PCB_TEXT", "PCB_FIELD", "PCB_TEXTBOX"])
@pytest.mark.parametrize(
    "layer",
    [
        "F.CrtYd",
        "B.CrtYd",
        "Dwgs.User",
        "Cmts.User",
        "Eco1.User",
        "Eco2.User",
        "F.Adhes",
        "B.Adhes",
    ],
)
def test_canonical_nonplotted_layers_override_native_display_names(
    kind: str, layer: str
) -> None:
    """Match KiCad's distinct LayerName display and LSET.Name serialized strings."""
    api = module()
    item = NativeText("native-layer", "${VERSION}", kind)
    item.style = (layer, 90, 1000)
    assert api.LSET.Name(item.GetLayer()) == layer
    assert api.LayerName(item.GetLayer()) != layer
    board = Board((item,))
    empty = text_context_records(Board(), api)
    assert text_context_records(board, api) == empty
    item.SetText("changed unplotted text")
    assert text_context_records(board, api) == empty
    assert resolve_text_context(board, api)[0].shown_text == "changed unplotted text"


@pytest.mark.parametrize(
    "layer", ["F.Cu", "B.Cu", "In1.Cu", "F.SilkS", "B.SilkS", "Edge.Cuts"]
)
def test_canonical_capture_layers_remain_text_dependencies(layer: str) -> None:
    """Canonical lookup must retain copper, both silkscreens and the outline."""
    item = NativeText("capture-layer", "${VERSION}")
    item.style = (layer, 90, 1000)
    api = module()
    board = Board((item,))
    before = text_context_records(board, api)
    assert before != text_context_records(Board(), api)
    item.SetText("changed plotted text")
    assert text_context_records(board, api) != before


def test_canonical_layer_lookup_does_not_use_translated_display_names() -> None:
    """Rescue's translated display string cannot change canonical classification."""
    api = module()
    api.LayerName = lambda layer_id: "Rettung"
    item = NativeText("rescue", "unplotted")
    item.style = ("Rescue", 90, 1000)
    assert text_context_records(Board((item,)), api) == text_context_records(
        Board(), api
    )


@pytest.mark.parametrize("canonical_api", [None, SimpleNamespace(Name=None)])
def test_missing_canonical_layer_api_retains_unknown_display_names(
    canonical_api: Any,
) -> None:
    """A missing binding cannot turn an unfamiliar display label into an omission."""
    api = module()
    api.LSET = canonical_api
    item = NativeText("unknown-layer", "original")
    item.style = ("F.CrtYd", 90, 1000)
    board = Board((item,))
    before = text_context_records(board, api)
    assert before != text_context_records(Board(), api)
    item.SetText("changed")
    assert text_context_records(board, api) != before


def test_unknown_canonical_layer_is_retained_despite_known_display_label() -> None:
    """An unfamiliar canonical layer is never reclassified using a display alias."""
    api = module()
    api.LSET.Name = lambda layer_id: "Future.Native.Layer"
    api.LayerName = lambda layer_id: "F.Fab"
    item = NativeText("unknown-canonical-layer", "original")
    board = Board((item,))
    before = text_context_records(board, api)
    assert before != text_context_records(Board(), api)
    item.SetText("changed")
    assert text_context_records(board, api) != before


def test_missing_layer_name_apis_retain_text_dependencies() -> None:
    """Unavailable naming APIs provide no evidence that text is unplotted."""
    api = module()
    api.LSET, api.LayerName = None, None
    item = NativeText("missing-layer-api", "original")
    item.style = ("F.Fab", 90, 1000)
    assert text_context_records(Board((item,)), api) != text_context_records(
        Board(), api
    )


def test_nonplotted_field_consumed_by_plotted_text_remains_a_dependency() -> None:
    """The consumer's native shown text keeps its omitted field dependency."""
    field = NativeText("value", "revision B", "PCB_FIELD")
    field.style = ("F.Fab", 90, 1000)

    class Consumer(NativeText):
        """Resolve the actual current field instead of recording setter calls."""

        def _shown(self) -> str:
            return field.GetText()

    consumer = Consumer("consumer", "${VALUE}")
    board = Board(footprints=(Footprint((field,), (consumer,)),))
    original = text_context_records(board, module())
    field.SetText("revision C")
    assert text_context_records(board, module()) != original
    assert field.GetText() == "revision C"
    assert consumer.writes == []


def test_field_visibility_and_visible_text_edits_change_review_records() -> None:
    """Only an unshown field is excluded; both visibility transitions matter."""
    field = NativeText("field", "C123", "PCB_FIELD")
    board = Board(footprints=(Footprint((field,), ()),))
    visible = text_context_records(board, module())
    field.SetText("C456")
    changed = text_context_records(board, module())
    assert changed != visible
    field.visible = False
    hidden = text_context_records(board, module())
    assert hidden != changed
    field.visible = True
    assert text_context_records(board, module()) == changed


@pytest.mark.parametrize("visibility", [None, 0, "false"])
def test_unavailable_field_visibility_cannot_exclude_review_text(
    visibility: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown native visibility must fail rather than omit potentially shown text."""
    field = NativeText("field", "C123", "PCB_FIELD")
    monkeypatch.setattr(field, "IsVisible", lambda: visibility)
    with pytest.raises(TextContextError, match="visibility"):
        text_context_records(Board(footprints=(Footprint((field,), ()),)), module())


@pytest.mark.parametrize("raw", ["${VERSION}", "@{1+2}", "{dollar}{brace}VERSION}"])
def test_opaque_native_tables_with_expansions_fail_closed(raw: str) -> None:
    """Never mistake an opaque cell-vector signature for a usable native binding."""
    table = Table((), f"(table (cell {json.dumps(raw)}))")
    with pytest.raises(TextContextError, match="table.*bindings"):
        resolve_text_context(Board((table,)), module())


def test_text_that_cannot_be_read_counts_only_on_a_plotted_layer() -> None:
    """A table or a new kind of text blocks no review from a layer no image shows."""
    api = module()
    table = Table((), '(table (cell "${VERSION}"))')
    table.GetLayer = lambda: 40
    label = NativeText("future", "${VERSION}", "PCB_FUTURE_TEXT")
    label.style = ("Dwgs.User", 90, 1000)
    alike = [NativeText("same id", text) for text in ("one", "two")]
    for number, text in enumerate(alike):
        text.style, text.this = label.style, native_pointer(987 + number, 0)
    board = Board((table, label, *alike))
    assert text_context_records(board, api) == text_context_records(Board(), api)

    table.GetLayer = lambda: 37
    with pytest.raises(TextContextError, match="table.*bindings"):
        text_context_records(board, api)
    table.GetLayer = lambda: 40
    label.style = ("F.SilkS", 90, 1000)
    with pytest.raises(TextContextError, match="unsupported.*PCB_FUTURE_TEXT"):
        text_context_records(board, api)


def test_opaque_literal_table_is_preserved_without_guessing_cell_api() -> None:
    """Keep ordinary literal table geometry without touching opaque cell pointers."""
    table = Table((), '(table (cell "Literal RF notes"))')

    def forbidden() -> Any:
        raise AssertionError("Opaque cell vector must not be dereferenced")

    table.GetCells = forbidden
    assert resolve_text_context(Board((table,)), module()) == ()


def test_unknown_variable_bearing_text_type_is_an_actionable_error() -> None:
    """Require an explicit API contract before materializing a future text type."""
    item = NativeText("future", "${VERSION}", "PCB_FUTURE_TEXT")
    with pytest.raises(TextContextError, match="unsupported.*PCB_FUTURE_TEXT"):
        resolve_text_context(Board((item,)), module())


def test_native_resolution_failure_is_not_silently_dropped() -> None:
    """Propagate native project-resolution errors instead of showing stale labels."""
    item = NativeText("label", "${VERSION}")

    def broken(_allow_extra: bool) -> str:
        raise RuntimeError("project resolver failed")

    item.GetShownText = broken
    with pytest.raises(TextContextError, match="project resolver failed"):
        resolve_text_context(Board((item,)), module())


def test_untyped_native_container_results_are_cast_but_typed_fields_are_not() -> None:
    """The installed generic Cast switch supports PCB_TEXT, but not PCB_FIELD."""
    item = NativeText("label", "${VERSION}")
    # Only the BOARD_ITEM API, until the specific native cast is made.
    wrapper = SimpleNamespace(GetClass=item.GetClass, Cast=lambda: item)
    (value,) = resolve_text_context(Board((wrapper,)), module())
    assert value.shown_text == "revision B"
    assert item.writes == []


@pytest.mark.parametrize(
    "failure",
    ["null", "zero", "opaque", "cycle", "deep", "missing", "text", "float", "bool"],
)
def test_two_texts_with_one_uuid_and_no_known_address_are_refused(
    failure: str,
) -> None:
    """They cannot be told from one text listed twice."""
    first = NativeText("label", "${VERSION}")
    second = deepcopy(first)
    second.this = native_pointer(452, 0)
    if failure == "cycle":
        pointer = SimpleNamespace()
        pointer.this = pointer
    else:
        pointer = {
            "null": None,
            "zero": NativePointer(0),
            "opaque": object(),
            "deep": native_pointer(451, 40),
            "missing": NativePointer(451),
            "text": "451",
            "float": 451.5,
            "bool": True,
        }[failure]
    first.this = pointer
    if failure == "missing":
        del second.this

    with pytest.raises(TextContextError, match="native pointer"):
        resolve_text_context(Board((first, second)), module())


def test_two_texts_with_one_uuid_are_refused() -> None:
    """The records could not say which of them changed."""
    first = NativeText("label", "${VERSION}")
    second = deepcopy(first)
    first.this, second.this = native_pointer(987, 0), native_pointer(988, 0)
    with pytest.raises(TextContextError, match="Duplicate rendered text UUID: label"):
        resolve_text_context(Board((first, second)), module())


def test_duplicate_text_uuid_wrappers_use_terminal_native_identity() -> None:
    """Repeated enumeration of one allocation remains one resolved text record."""
    first = NativeText("label", "${VERSION}")
    second = deepcopy(first)
    first.this, second.this = native_pointer(987, 2), native_pointer(987, 0)
    values = resolve_text_context(Board((first, second)), module())
    assert len(values) == 1
    assert values[0].shown_text == "revision B"
    assert first.writes == second.writes == []


@pytest.mark.parametrize("method", ["GetDrawings", "GetFootprints"])
def test_missing_native_collections_cannot_look_like_an_empty_board(
    method: str,
) -> None:
    """An unsupported/broken native handle must not produce a successful fingerprint."""
    source = Board()
    setattr(source, method, None)
    with pytest.raises(TextContextError, match="collection"):
        resolve_text_context(source, module())
