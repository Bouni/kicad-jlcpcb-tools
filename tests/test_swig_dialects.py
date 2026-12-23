"""The SWIG backend speaks one dialect per KiCad major, chosen by the major.

The native test is the dialects' oracle: it finds out what the running
KiCad's footprints hold by probing a fresh one itself, and compares that
with the facts of the dialect chosen for it.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from .native_kicad_support import add_native_field, native_bindings
from .wx_harness import load_siblings

__all__ = ["native_bindings"]


@pytest.fixture
def swig() -> Iterator[SimpleNamespace]:
    """Load the SWIG backend and its dialects under a scoped name."""
    with load_siblings(
        "_swig_dialects_tests",
        ("kicad_backend", "kicad_backend.swig", "kicad_backend.swig.dialects"),
        {},
    ) as modules:
        yield SimpleNamespace(
            api=modules["kicad_backend"],
            backend=modules["kicad_backend.swig"].SwigBackend,
            dialects=modules["kicad_backend.swig.dialects"],
        )


def _kicad(version: str) -> SimpleNamespace:
    """Return a pcbnew module reporting this major.minor version."""
    return SimpleNamespace(GetMajorMinorVersion=lambda: version, GetBoard=lambda: None)


@pytest.mark.parametrize(
    "version, major",
    [("7.0", 7), ("8.0", 8), ("9.0", 9), ("10.0", 10), ("10.99", 10)],
)
def test_the_dialect_is_chosen_by_the_major(
    swig: SimpleNamespace, version: str, major: int
) -> None:
    """Each supported major gets its own; a nightly gets the major it follows."""
    assert swig.dialects.select(_kicad(version)).major == major


@pytest.mark.parametrize(
    "version, layer_plots",
    [("7.0", False), ("8.0", False), ("9.0", False), ("10.0", True), ("10.99", True)],
)
def test_the_backend_says_what_its_kicad_can_do(
    swig: SimpleNamespace, version: str, layer_plots: bool
) -> None:
    """It needs no open board, and a nightly keeps the version KiCad gives it."""
    capabilities = swig.backend(_kicad(version)).capabilities

    assert capabilities == swig.api.Capabilities(version, layer_plots)


def _refuse() -> str:
    raise RuntimeError("no settings manager")


@pytest.mark.parametrize(
    "module, folder",
    [
        ({"SETTINGS_MANAGER": SimpleNamespace(GetUserSettingsPath=lambda: "/k")}, "/k"),
        ({"SETTINGS_MANAGER": SimpleNamespace(GetUserSettingsPath=lambda: 42)}, ""),
        ({"SETTINGS_MANAGER": SimpleNamespace(GetUserSettingsPath=lambda: None)}, ""),
        ({"SETTINGS_MANAGER": SimpleNamespace(GetUserSettingsPath=_refuse)}, ""),
        ({"SETTINGS_MANAGER": None}, ""),
        ({}, ""),
    ],
)
def test_a_settings_folder_kicad_does_not_give_is_empty(
    swig: SimpleNamespace, module: dict[str, Any], folder: str
) -> None:
    """The caller says what it wanted the folder for, so nothing is raised."""
    pcbnew = _kicad("10.0")
    vars(pcbnew).update(module)

    assert swig.backend(pcbnew).settings_dir() == folder


def test_the_log_says_why_there_is_no_settings_folder(
    swig: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The caller cannot, because all it gets is an empty folder."""
    pcbnew = _kicad("10.0")
    pcbnew.SETTINGS_MANAGER = SimpleNamespace(GetUserSettingsPath=_refuse)

    swig.backend(pcbnew).settings_dir()

    assert "no settings manager" in caplog.text


@pytest.mark.parametrize("version", ["6.0", "11.0", "", "nightly"])
def test_a_major_with_no_dialect_is_unsupported(
    swig: SimpleNamespace, version: str
) -> None:
    """The backend refuses it when it is made, naming the supported range."""
    with pytest.raises(swig.api.Unsupported, match="KiCad 7 to 10"):
        swig.dialects.select(_kicad(version))
    with pytest.raises(swig.api.Unsupported, match="KiCad 7 to 10"):
        swig.backend(_kicad(version))


def _probe(pcbnew: Any) -> dict[str, Any]:
    """Find out what this KiCad's footprints hold, from fresh ones."""
    footprint = pcbnew.FOOTPRINT(pcbnew.BOARD())
    field_objects = hasattr(footprint, "GetFields")
    if field_objects:
        builtin = tuple(str(field.GetName()) for field in footprint.GetFields())
    else:
        # Reference and Value are items of their own, beside an empty map.
        assert callable(footprint.Reference) and callable(footprint.Value)
        assert dict(footprint.GetProperties()) == {}
        builtin = ("Reference", "Value")

    # SetDNP() moves one attribute bit, which differs between majors.
    holds_dnp = callable(getattr(footprint, "SetDNP", None))
    dnp_bit = 0
    if holds_dnp:
        fitted = int(footprint.GetAttributes())
        footprint.SetDNP(True)
        holds_dnp = bool(footprint.IsDNP())
        dnp_bit = int(footprint.GetAttributes()) ^ fitted

    twice = pcbnew.FOOTPRINT(pcbnew.BOARD())
    for text in ("first", "second"):
        if field_objects:
            add_native_field(pcbnew, twice, "Twice", text)
        else:
            twice.SetProperty("Twice", text)
    if field_objects:
        held = [str(f.GetText()) for f in twice.GetFields() if f.GetName() == "Twice"]
    else:
        held = [str(twice.GetProperties()["Twice"])]

    # A field KiCad adds is shown, and can be hidden and shown again; a
    # property has nothing to show it by.
    shows_fields = False
    if field_objects:
        footprint.SetField("Shown", "x")
        (shown,) = (f for f in footprint.GetFields() if f.GetName() == "Shown")
        added = bool(shown.IsVisible())
        shown.SetVisible(False)
        hidden = not shown.IsVisible()
        shown.SetVisible(True)
        shows_fields = added and hidden and bool(shown.IsVisible())

    # Two fields added in reverse order of their names.
    order = pcbnew.FOOTPRINT(pcbnew.BOARD())
    for name in ("Zeta", "Alpha"):
        if field_objects:
            order.SetField(name, "x")
        else:
            order.SetProperty(name, "x")
    if field_objects:
        added = [str(f.GetName()) for f in order.GetFields()][len(builtin) :]
    else:
        added = [str(name) for name in order.GetProperties()]

    # KiCad 7 draws a footprint's shapes as FP_SHAPE, later KiCads as PCB_SHAPE.
    drawn = getattr(pcbnew, "FP_SHAPE", None) or pcbnew.PCB_SHAPE
    shape_class = str(drawn(pcbnew.FOOTPRINT(pcbnew.BOARD())).GetClass())

    # Where pads have padstacks, a pad's size is read on a named copper layer;
    # before them, GetSize takes no layer.
    pad = pcbnew.PAD(pcbnew.FOOTPRINT(pcbnew.BOARD()))
    try:
        pad.GetSize(pcbnew.B_Cu)
    except TypeError:
        padstacks = False
    else:
        padstacks = True

    # A board with design variants lists them after Default, and a footprint
    # gives a field its own text in one.
    board = pcbnew.BOARD()
    holds_variants = callable(getattr(board, "AddVariant", None))
    if holds_variants:
        board.AddVariant("Probe")
        varied = pcbnew.FOOTPRINT(board)
        varied.AddVariant("Probe").SetFieldValue("Value", "probed")
        listed = [str(name) for name in board.GetVariantNamesForUI()][1:]
        read = str(varied.GetFieldValueForVariant("Probe", "Value"))
        holds_variants = listed == ["Probe"] and read == "probed"

    # A copy of the board needs its settings, and KiCad's writer for its context.
    writer = getattr(pcbnew, "PCB_IO_KICAD_SEXPR", None)
    layer_plots = hasattr(pcbnew.BOARD, "SetDesignSettings") and hasattr(
        writer, "FormatBoardToFormatter"
    )

    return {
        "major": int(str(pcbnew.Version()).split(".", 1)[0]),
        "builtin_fields": builtin,
        "holds_dnp": holds_dnp,
        "dnp_bit": dnp_bit,
        "keeps_repeated_fields": held == ["first", "second"],
        "shows_fields": shows_fields,
        "sorts_fields": added == ["Alpha", "Zeta"],
        "footprint_shape_class": shape_class,
        "padstacks": padstacks,
        "holds_variants": holds_variants,
        "layer_plots": layer_plots,
    }


@pytest.mark.native_kicad
def test_the_chosen_dialect_matches_the_running_kicad(
    native_bindings: SimpleNamespace, swig: SimpleNamespace
) -> None:
    """Every fact the dialect states holds for a fresh footprint of this KiCad."""
    found = _probe(native_bindings.pcbnew)
    dialect = swig.dialects.select(native_bindings.pcbnew)

    assert {name: getattr(dialect, name) for name in found} == found


@pytest.mark.native_kicad
def test_the_dialect_reaches_a_parent_group_as_a_board_item(
    native_bindings: SimpleNamespace, swig: SimpleNamespace
) -> None:
    """KiCad 10 hands a member's group back as an EDA_GROUP; Format() needs the item.

    KiCad 7 to 9 return a PCB_GROUP, already a BOARD_ITEM. Generators are
    reached the same way, but SWIG cannot make one, so a plain group stands in.
    """
    pcbnew = native_bindings.pcbnew
    board = pcbnew.BOARD()
    track = pcbnew.PCB_TRACK(board)
    board.Add(track)
    group = pcbnew.PCB_GROUP(board)
    board.Add(group)
    group.AddItem(track)
    dialect = swig.dialects.select(pcbnew)

    item = dialect.group_board_item(pcbnew, track.GetParentGroup())

    assert isinstance(item, pcbnew.BOARD_ITEM)
    assert int(item.Type()) == int(pcbnew.PCB_GROUP_T)
    assert item.m_Uuid.AsString() == group.m_Uuid.AsString()
    # KiCad 7 names the S-expression writer PCB_PLUGIN.
    formatter = getattr(pcbnew, "PCB_IO_KICAD_SEXPR", None) or pcbnew.PCB_PLUGIN
    formatter = formatter()
    formatter.Format(item)
    assert str(formatter.GetStringOutput(True)).lstrip().startswith("(group")
