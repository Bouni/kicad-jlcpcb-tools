"""Tests for syncing schematic in_bom state from PCB parts."""

from collections.abc import Sequence
import importlib.util
import os
from pathlib import Path
import re
import types
from typing import Any, Optional

import pytest

from tests.wx_harness import temporary_modules

_ROOT = Path(__file__).parent.parent

# Hand-authored fixture reproducing the mixed-project table shape observed in
# KiCad's RoyalBlue54L-Feather demo. Geometry and identifiers are synthetic.
# https://gitlab.com/kicad/code/kicad/-/blob/9.0.5/demos/royalblue54L_feather/RoyalBlue54L-Feather.kicad_sch
_MIXED_PROJECT_FIXTURE = _ROOT / "tests/fixtures/kicad9_mixed_projects.kicad_sch"

_pcbnew = types.ModuleType("pcbnew")
_pcbnew.GetBuildVersion = lambda: "8.0"  # type: ignore[attr-defined]

_package = types.ModuleType("kicadplugin")
_package.__path__ = [str(_ROOT)]

_core = types.ModuleType("kicadplugin.core")
_core.__path__ = [str(_ROOT / "core")]

_version = types.ModuleType("kicadplugin.core.version")
_version.is_version7 = lambda version: False  # type: ignore[attr-defined]

_spec = importlib.util.spec_from_file_location(
    "kicadplugin.schematicexport", _ROOT / "schematicexport.py"
)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_module.__package__ = "kicadplugin"
with temporary_modules(
    {
        "pcbnew": _pcbnew,
        "kicadplugin": _package,
        "kicadplugin.core": _core,
        "kicadplugin.core.version": _version,
        "kicadplugin.schematicexport": _module,
    },
    namespaces=("kicadplugin",),
):
    _spec.loader.exec_module(_module)

SchematicExport = _module.SchematicExport
SchematicLockedError = _module.SchematicLockedError


def _backup(path: Path, project: Path) -> Path:
    """Return where the export keeps path's pre-write backup in project."""
    locate = _module.atomic_write_schematic.__globals__["schematic_backup_path"]
    return Path(locate(str(path), str(project)))


def _part(reference: str, lcsc: str, excluded: bool) -> dict[str, object]:
    """Return one explicit Default PCB row before its fixture path is attached."""
    return {
        "reference": reference,
        "lcsc": lcsc,
        "exclude_from_bom": excluded,
        "assignment_status": "valid" if lcsc else "empty",
    }


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("second", [None, "C200"])
def test_shared_symbol_preserves_unsafe_assignment_while_saving_safe_symbol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    second: Optional[str],
) -> None:
    """Incomplete or disagreeing sheet instances preserve that field, not the save."""
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "shared.kicad_sch"
    child_original = _schematic(version, "yes", ("R1", "R2"), reference="R1")
    child.write_text(child_original, encoding="utf-8")
    root_original = _schematic(version, "yes", ("R3",), reference="R3").replace(
        "\n)\n",
        "\n"
        + _sheet(version, child.name, "first")
        + _sheet(version, child.name, "second")
        + ")\n",
    )
    root.write_text(root_original, encoding="utf-8")
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-one",
            "schematic_path": "/root-R3/first/symbol-R1",
        },
        {
            **_part("R3", "C300", True),
            "component_id": "fp-safe",
            "schematic_path": "/root-R3/symbol-R3",
        },
    ]
    if second is not None:
        rows.append(
            {
                **_part("R2", second, True),
                "component_id": "fp-two",
                "schematic_path": "/root-R3/second/symbol-R1",
            }
        )

    outcome = _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    expected_child = (
        child_original
        if second is None
        else child_original.replace("(in_bom yes)", "(in_bom no)")
    )
    assert child.read_text(encoding="utf-8") == expected_child
    if second is None:
        # An unchanged sheet is not rewritten, so it gets no backup
        assert not _backup(child, tmp_path).exists()
    else:
        assert _backup(child, tmp_path).read_text(encoding="utf-8") == child_original
    assert _lcsc_values(root) == ["C300"]
    assert "(in_bom no)" in root.read_text(encoding="utf-8")
    assert _backup(root, tmp_path).read_text(encoding="utf-8") == root_original
    assert not outcome.retirement_eligible
    assert outcome.diagnostics


@pytest.mark.parametrize("version", [7, 8])
def test_pinless_symbol_receives_new_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Mechanical symbols without pins still persist their PCB assignment."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("H1",), reference="H1")
    old_property = (
        '    (property "LCSC" "OLD" (at 0 0 0))\n'
        if version == 7
        else '    (property "LCSC" "OLD"\n      (at 0 0 0)\n    )\n'
    )
    original = original.replace(old_property, "").replace(
        '    (pin "1" (uuid "pin-uuid"))\n', ""
    )
    path.write_text(original, encoding="utf-8")

    _load_schematic(
        tmp_path, monkeypatch, version, [path], [_part("H1", "C100", False)]
    )

    assert '(property "LCSC" "C100"' in path.read_text(encoding="utf-8")
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_duplicate_references_follow_distinct_native_symbol_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Identical labels do not merge independent assignments or BOM states."""
    path = tmp_path / "board.kicad_sch"
    first = _symbol(version, "yes", ("R1",), reference="R1", symbol_uuid="symbol-first")
    second = _symbol(
        version, "yes", ("R1",), reference="R1", symbol_uuid="symbol-second"
    )
    original = f'(kicad_sch\n  (uuid "root")\n{first}\n{second}\n)\n'
    path.write_text(original, encoding="utf-8")
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-one",
            "schematic_path": "/root/symbol-first",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-two",
            "schematic_path": "/root/symbol-second",
        },
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], rows)

    assert _lcsc_values(path) == ["C100", "C200"]
    assert re.findall(
        r"^\s*\(in_bom\s+(yes|no)\)", path.read_text(encoding="utf-8"), re.MULTILINE
    ) == ["no", "yes"]
    assert outcome.retirement_eligible
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_assignment_before_reference_with_escaped_text_is_updated_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Property ordering and quoted parentheses cannot hide an assignment."""
    original = _schematic(version, "yes", ("R1",), reference="R1")
    reference = (
        '    (property "Reference" "R1" (at 0 0 0))\n'
        if version == 7
        else '    (property "Reference" "R1"\n      (at 0 0 0)\n    )\n'
    )
    assignment = (
        '    (property "LCSC" "OLD" (at 0 0 0))\n'
        if version == 7
        else '    (property "LCSC" "OLD"\n      (at 0 0 0)\n    )\n'
    )
    original = original.replace(reference + assignment, assignment + reference)
    original = original.replace(
        '"LCSC" "OLD"', r'"JLCPCB Part Number" "old \"(value)\""'
    )
    path = tmp_path / "board.kicad_sch"
    path.write_text(original, encoding="utf-8")

    _load_schematic(
        tmp_path, monkeypatch, version, [path], [_part("R1", "C200", False)]
    )

    expected = original.replace(r'"old \"(value)\""', '"C200"')
    assert path.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize(
    "invalid", ["", "(other)", '(kicad_sch (property "unterminated))']
)
def test_invalid_sheet_prevents_writes_to_every_prepared_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, invalid: str
) -> None:
    """Unreadable document structure cannot count as a successful automatic save."""
    paths = [tmp_path / "first.kicad_sch", tmp_path / "invalid.kicad_sch"]
    originals = [_schematic(version, "yes", ("R1",), reference="R1"), invalid]
    for path, original in zip(paths, originals):
        path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError):
        _load_schematic(
            tmp_path, monkeypatch, version, paths, [_part("R1", "C200", False)]
        )

    for path, original in zip(paths, originals):
        assert path.read_text(encoding="utf-8") == original
        assert not _backup(path, tmp_path).exists()


def _instance_block(
    refs: Sequence[str],
    variant: bool = False,
    project_name: str = "board",
    include_foreign: bool = True,
) -> str:
    """Return nested KiCad 7+ instance groups."""
    paths = []
    for index, ref in enumerate(refs):
        if variant and index == 0:
            paths.append(
                f"""        (path "/sheet-{index}"
          (reference "{ref}")
          (unit 1)
          (variant
            (name "alternate")
            (in_bom yes)
          )
        )"""
            )
        else:
            paths.append(
                f'        (path "/sheet-{index}" (reference "{ref}") (unit 1))'
            )
    paths_text = "\n".join(paths)
    foreign = (
        """      (project "foreign"
        (path "/foreign" (reference "RV99") (unit 1))
      )
"""
        if include_foreign
        else ""
    )
    return f"""    (instances
{foreign}      (project "{project_name}"
{paths_text}
      )
    )
"""


def _symbol(
    version: int,
    initial_bom: str,
    refs: Sequence[str],
    variant: bool = False,
    reference: str = "RV2",
    project_name: str = "board",
    include_foreign: bool = True,
    symbol_uuid: Optional[str] = None,  # noqa: UP045
    instance_text: Optional[str] = None,  # noqa: UP045
    locally_modified: bool = False,
) -> str:
    """Return one placed symbol using the selected KiCad serialization."""
    symbol_uuid = symbol_uuid or f"symbol-{reference}"
    if instance_text is None:
        instances = (
            ""
            if len(refs) == 1 and not variant
            else _instance_block(refs, variant, project_name, include_foreign)
        )
    else:
        instances = instance_text
    inline_lib_name = '(lib_name "Device:R_modified") ' if locally_modified else ""
    if version == 7:
        return f"""  (symbol {inline_lib_name}(lib_id "Device:R") (at 0 0 0) (unit 1)
    (in_bom {initial_bom}) (on_board yes) (dnp no)
    (uuid "{symbol_uuid}")
    (property "Reference" "{reference}" (at 0 0 0))
    (property "LCSC" "OLD" (at 0 0 0))
    (pin "1" (uuid "pin-uuid"))
{instances}  )"""
    multiline_lib_name = (
        '    (lib_name "Device:R_modified")\n' if locally_modified else ""
    )
    return f"""  (symbol
{multiline_lib_name}    (lib_id "Device:R")
    (at 0 0 0)
    (unit 1)
    (in_bom {initial_bom})
    (on_board yes)
    (dnp no)
    (uuid "{symbol_uuid}")
    (property "Reference" "{reference}"
      (at 0 0 0)
    )
    (property "LCSC" "OLD"
      (at 0 0 0)
    )
    (pin "1" (uuid "pin-uuid"))
{instances}  )"""


def _schematic(
    version: int,
    initial_bom: str,
    refs: Sequence[str],
    variant: bool = False,
    reference: str = "RV2",
    project_name: str = "board",
    include_foreign: bool = True,
    instance_text: Optional[str] = None,  # noqa: UP045
    locally_modified: bool = False,
) -> str:
    """Return a minimal schematic using the selected KiCad serialization."""
    symbol = _symbol(
        version,
        initial_bom,
        refs,
        variant,
        reference,
        project_name,
        include_foreign,
        instance_text=instance_text,
        locally_modified=locally_modified,
    )
    return f"""(kicad_sch
  (uuid "root-{reference}")
  (lib_symbols)
{symbol}
)
"""


def _project_api(
    board_project: object, loaded_projects: dict[str, object]
) -> types.SimpleNamespace:
    """Return a minimal pcbnew API with project identity information."""
    board = types.SimpleNamespace(GetProject=lambda: board_project)
    manager = types.SimpleNamespace(
        GetProject=lambda path: loaded_projects.get(Path(path).name)
    )
    return types.SimpleNamespace(
        GetBoard=lambda: board, GetSettingsManager=lambda: manager
    )


def _ambiguous_project_api(
    tmp_path: Path,
    match_count: Optional[int],  # noqa: UP045
) -> types.SimpleNamespace:
    """Return project APIs without exactly one authenticated candidate."""
    if match_count is None:
        (tmp_path / "renamed_board.kicad_pro").write_text("{}", encoding="utf-8")
        return _project_api(None, {"renamed_board.kicad_pro": None})

    board_project = object()
    project_names = (
        ("renamed_board.kicad_pro",)
        if match_count == 0
        else ("renamed_board.kicad_pro", "realproject.kicad_pro")
    )
    loaded_projects = {}
    for project_name in project_names:
        (tmp_path / project_name).write_text("{}", encoding="utf-8")
        loaded_projects[project_name] = object() if match_count == 0 else board_project
    return _project_api(board_project, loaded_projects)


def _fixture_parts(
    paths: Sequence[Path], parts: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Give layout tests native links from their simple, hand-authored fixtures.

    Identity/ambiguity regressions supply explicit paths and bypass this helper.
    The fixture grammar is intentionally separate from the production parser;
    only the two-space-indented symbols and sheets emitted below are recognized.
    """
    links: dict[str, list[str]] = {}

    def visit(path: Path, prefix: str, ancestors: tuple[Path, ...]) -> None:
        if not path.exists() or path.resolve() in ancestors:
            return
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeError:
            return
        if not prefix:
            root = re.search(r'^  \(uuid "([^"]+)"\)', text, re.MULTILINE)
            if root is None:
                return
            prefix = "/" + root.group(1)
        for symbol in re.findall(
            r"^  \(symbol\s.*?^  \)", text, re.MULTILINE | re.DOTALL
        ):
            uuid = re.search(r'\(uuid "([^"]+)"\)', symbol)
            reference = re.search(r'\(property "Reference" "([^"]+)"', symbol)
            if uuid is not None and reference is not None:
                links.setdefault(reference.group(1), []).append(
                    prefix + "/" + uuid.group(1)
                )
        for sheet in re.findall(
            r"^  \(sheet(?:[^\n]*\)\n|[^\n]*\n.*?^  \))", text, re.MULTILINE | re.DOTALL
        ):
            uuid = re.search(r'\(uuid "([^"]+)"\)', sheet)
            filename = re.search(r'\(property "Sheetfile" "([^"]+)"', sheet)
            if uuid is not None and filename is not None:
                visit(
                    Path(os.path.abspath(path.parent / filename.group(1))),
                    prefix + "/" + uuid.group(1),
                    (*ancestors, path.resolve()),
                )

    for path in paths:
        visit(path, "", ())
    result = []
    for index, part in enumerate(parts):
        if "schematic_path" in part:
            result.append(part)
            continue
        for path in dict.fromkeys(
            links.get(str(part["reference"]), [f"/unlinked/{index}"])
        ):
            result.append(
                {
                    **part,
                    "schematic_path": path,
                    "component_id": f"footprint-{index}-{path}",
                }
            )
    return result


def _load_schematic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    paths: Sequence[Path],
    parts: list[dict[str, object]],
    board_name: str = "board.kicad_pcb",
    pcbnew: Optional[types.SimpleNamespace] = None,  # noqa: UP045
    approved_locks: Sequence[str] = (),
) -> Any:
    """Load selected paths with an explicitly captured Default PCB inventory."""
    parent = types.SimpleNamespace(
        board_name=board_name,
        project_path=str(tmp_path),
        pcbnew=pcbnew,
    )
    exporter = SchematicExport(parent)
    monkeypatch.setattr(_module, "GetBuildVersion", lambda: str(version))
    monkeypatch.setattr(_module, "is_version7", lambda _: version == 7)
    return exporter.load_schematic(
        [str(path) for path in paths],
        approved_locks=approved_locks,
        parts=_fixture_parts(paths, parts),
    )


def _run_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    initial_bom: str,
    refs: Sequence[str],
    parts: list[dict[str, object]],
    variant: bool = False,
    reference: str = "RV2",
    project_name: str = "board",
    include_foreign: bool = True,
    instance_text: Optional[str] = None,  # noqa: UP045
    board_name: str = "board.kicad_pcb",
    pcbnew: Optional[types.SimpleNamespace] = None,  # noqa: UP045
    locally_modified: bool = False,
) -> str:
    """Run the matching exporter and return the rewritten schematic."""
    path = tmp_path / "child.kicad_sch"
    path.write_text(
        _schematic(
            version,
            initial_bom,
            refs,
            variant,
            reference,
            project_name,
            include_foreign,
            instance_text,
            locally_modified,
        ),
        encoding="utf-8",
    )
    roots = [path]
    if len(refs) > 1:
        root = tmp_path / "root.kicad_sch"
        sheets = "".join(
            _sheet(version, path.name, f"sheet-{index}")
            for index, _ref in enumerate(refs)
        )
        root.write_text(
            f'(kicad_sch\n  (uuid "shared-root")\n{sheets})\n', encoding="utf-8"
        )
        roots = [root]
    enriched = []
    for index, part in enumerate(parts):
        ref = str(part["reference"])
        prefix = (
            f"/shared-root/sheet-{refs.index(ref)}"
            if len(refs) > 1 and ref in refs
            else f"/root-{reference}"
        )
        schematic_path = (
            prefix + f"/symbol-{reference}" if ref in refs else f"/unlinked/{ref}"
        )
        enriched.append(
            {
                **part,
                "component_id": f"footprint-{index}",
                "schematic_path": schematic_path,
            }
        )
    _load_schematic(
        tmp_path,
        monkeypatch,
        version,
        roots,
        enriched,
        board_name=board_name,
        pcbnew=pcbnew,
    )
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("lcsc", ["", "C200"])
@pytest.mark.parametrize(
    "alias",
    [
        "LCSC",
        "LCSC_PN",
        "JLC_PN",
        "jlcpcb Part Number",
        "LCSC-Code",
        "LCSC PartNr",
        "JLCPCB Part Nr",
    ],
)
def test_export_persists_current_assignment_in_every_supported_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    lcsc: str,
    alias: str,
) -> None:
    """An explicit native clear must persist before legacy storage is retired."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",)).replace(
        '(property "LCSC" "OLD"', f'(property "{alias}" "OLD"'
    )
    path.write_text(original, encoding="utf-8")

    _load_schematic(tmp_path, monkeypatch, version, [path], [_part("RV2", lcsc, False)])

    result = path.read_text(encoding="utf-8")
    assert f'(property "{alias}" "{lcsc}"' in result
    assert result.count(f'(property "{alias}"') == 1
    assert '(property "LCSC"' not in result or alias == "LCSC"
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("lcsc", ["", "C200"])
def test_export_preserves_unmatched_symbols_and_unrelated_prefixed_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    lcsc: str,
) -> None:
    """Only recognized assignment fields on linked symbols follow native data."""
    matched = _symbol(version, "yes", ("RV2",))
    unrelated = matched.replace('"LCSC"', '"JLCPCB Rotation"')
    unmatched = _symbol(version, "yes", ("RV3",), reference="RV3")
    path = tmp_path / "board.kicad_sch"
    path.write_text(
        f'(kicad_sch\n  (uuid "root-fixture")\n  (lib_symbols)\n{unrelated}\n{unmatched}\n)\n',
        encoding="utf-8",
    )

    _load_schematic(tmp_path, monkeypatch, version, [path], [_part("RV2", lcsc, False)])

    result = path.read_text(encoding="utf-8")
    assert '(property "JLCPCB Rotation" "OLD"' in result
    assert unmatched in result


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("lcsc", ["", "C200"])
def test_export_updates_conflicting_schematic_aliases_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    lcsc: str,
) -> None:
    """Saving native truth must not leave another alias able to revive stale data."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",))
    extra = (
        '    (property "JLCPCB Part Number" "C999" (at 0 0 0))\n'
        if version == 7
        else '    (property "JLCPCB Part Number" "C999"\n      (at 0 0 0)\n    )\n'
    )
    path.write_text(original.replace('    (pin "1"', extra + '    (pin "1"'))

    _load_schematic(tmp_path, monkeypatch, version, [path], [_part("RV2", lcsc, False)])

    result = path.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == [lcsc]
    assert re.findall(r'\(property\s+"JLCPCB Part Number"\s+"([^"]*)"', result) == [
        lcsc
    ]


@pytest.mark.parametrize("version", [7, 8])
def test_export_replaces_only_the_assignment_property_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """An invalid old value equal to its field name cannot rename the field."""
    path = tmp_path / "board.kicad_sch"
    path.write_text(
        _schematic(version, "yes", ("RV2",)).replace('"OLD"', '"LCSC"'),
        encoding="utf-8",
    )

    _load_schematic(
        tmp_path, monkeypatch, version, [path], [_part("RV2", "C200", False)]
    )

    result = path.read_text(encoding="utf-8")
    assert '(property "LCSC" "C200"' in result
    assert '(property "C200"' not in result


CASES = [
    pytest.param("yes", ("RV2",), [_part("RV2", "C101", True)], "no", id="single"),
    pytest.param(
        "yes",
        ("RV2", "RV6"),
        [_part("RV2", "C101", True), _part("RV6", "C101", True)],
        "no",
        id="reused-agree",
    ),
    pytest.param(
        "yes",
        ("RV2", "RV6"),
        [_part("RV2", "C101", True), _part("RV6", "C101", False)],
        "yes",
        id="reused-disagree",
    ),
    pytest.param(
        "yes",
        ("RV2", "RV6"),
        [_part("RV2", "C101", True)],
        "yes",
        id="reused-partial",
    ),
    pytest.param(
        "no",
        ("RV2", "RV6"),
        [_part("RV2", "C101", False), _part("RV6", "C101", False)],
        "yes",
        id="reused-included",
    ),
]


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
@pytest.mark.parametrize(("initial_bom", "refs", "parts", "expected_bom"), CASES)
def test_export_syncs_bom_with_complete_shared_assignments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    initial_bom: str,
    refs: Sequence[str],
    parts: list[dict[str, object]],
    expected_bom: str,
) -> None:
    """BOM state is independent once repeated instances have a safe assignment."""
    parts = [*parts, _part("RV99", "C104", False)]
    complete = set(refs).issubset({part["reference"] for part in parts})
    result = _run_export(tmp_path, monkeypatch, version, initial_bom, refs, parts)

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == [
        expected_bom
    ]
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == [
        "C101" if complete else "OLD"
    ]
    if version == 7:
        assert f"(in_bom {expected_bom}) (on_board yes)" in result


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_inserts_lcsc_and_replaces_backup_on_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Repeated exports update one LCSC property and back up the previous state."""
    lcsc_property = (
        '    (property "LCSC" "OLD" (at 0 0 0))\n'
        if version == 7
        else '    (property "LCSC" "OLD"\n      (at 0 0 0)\n    )\n'
    )
    original = _schematic(version, "yes", ("RV2",)).replace(lcsc_property, "")
    path = tmp_path / "board.kicad_sch"
    backup = _backup(tmp_path / "board.kicad_sch", tmp_path)
    path.write_text(original, encoding="utf-8")
    parts = [_part("RV2", "C102", True)]

    _load_schematic(tmp_path, monkeypatch, version, [path], parts)
    first = path.read_text(encoding="utf-8")
    assert backup.read_text(encoding="utf-8") == original
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', first) == ["C102"]
    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", first, re.MULTILINE) == ["no"]

    _load_schematic(
        tmp_path, monkeypatch, version, [path], [_part("RV2", "C103", False)]
    )
    second = path.read_text(encoding="utf-8")
    assert backup.read_text(encoding="utf-8") == first
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', second) == ["C103"]
    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", second, re.MULTILINE) == ["yes"]


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
def test_export_leaves_unchanged_sheets_and_their_backups_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A save that changes nothing in a sheet neither rewrites nor backs it up."""
    path = tmp_path / "board.kicad_sch"
    backup = _backup(path, tmp_path)
    path.write_text(_schematic(version, "yes", ("RV2",)), encoding="utf-8")
    parts = [_part("RV2", "C102", True)]

    _load_schematic(tmp_path, monkeypatch, version, [path], parts)
    saved = path.read_text(encoding="utf-8")
    first_backup = backup.read_bytes()
    os.utime(path, (1_000_000_000, 1_000_000_000))

    _load_schematic(tmp_path, monkeypatch, version, [path], parts)

    assert path.read_text(encoding="utf-8") == saved
    assert path.stat().st_mtime == 1_000_000_000
    assert backup.read_bytes() == first_backup
    assert not list(tmp_path.glob("*_old"))


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
def test_export_syncs_bom_for_locally_modified_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A lib_name before lib_id does not hide a placed symbol from BOM sync."""
    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2",),
        [_part("RV2", "C101", True)],
        locally_modified=True,
    )

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == ["no"]
    assert '(property "LCSC" "C101"' in result


@pytest.mark.parametrize("version", [7, 8])
def test_locally_bound_symbol_without_lib_id_uses_the_same_uuid_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
) -> None:
    """A local cache binding consistently identifies the placed target at rendering."""
    path = tmp_path / "board.kicad_sch"
    path.write_text(
        _schematic(
            version, "yes", ("R1",), reference="R1", locally_modified=True
        ).replace('(lib_id "Device:R")', ""),
        encoding="utf-8",
    )
    outcome = _load_schematic(
        tmp_path,
        monkeypatch,
        version,
        [path],
        [_part("R1", "C101", True)],
    )
    written = path.read_text(encoding="utf-8")
    assert '(property "LCSC" "C101"' in written
    assert "(in_bom no)" in written
    assert outcome.retirement_eligible


@pytest.mark.parametrize("version", [8], ids=["kicad8+"])
def test_export_updates_only_the_base_bom_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A later per-variant in_bom override remains untouched."""
    parts = [_part("RV2", "C101", True), _part("RV99", "C104", False)]
    result = _run_export(
        tmp_path, monkeypatch, version, "yes", ("RV2",), parts, variant=True
    )

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == [
        "no",
        "yes",
    ]


@pytest.mark.parametrize(
    ("secondary_excluded", "expected_bom"),
    [(True, "no"), (False, "yes")],
    ids=["agree", "disagree"],
)
@pytest.mark.parametrize("version", [8], ids=["kicad8+"])
def test_export_resolves_instances_in_empty_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    secondary_excluded: bool,
    expected_bom: str,
    version: int,
) -> None:
    """An empty project name resolves every instance in its sole group."""
    parts = [
        _part("RV2", "C101", True),
        _part("RV6", "C101", secondary_excluded),
    ]
    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2", "RV6"),
        parts,
        project_name="",
        include_foreign=False,
    )

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == [
        expected_bom
    ]


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
def test_export_ignores_foreign_top_reference_for_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Both assignment and BOM state follow native links despite stale top labels."""
    parts = [
        _part("RV2", "C105", True),
        _part("RV6", "C105", True),
        _part("RV99", "C106", False),
    ]
    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2", "RV6"),
        parts,
        reference="RV99",
    )

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == ["no"]
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C105"]


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize(
    ("board_project", "foreign_project"),
    [(None, None), (object(), object())],
    ids=["unloaded", "different-project"],
)
@pytest.mark.parametrize(
    "instance_text",
    [
        pytest.param(
            _instance_block(
                ("RV2", "RV6"), project_name="foreign", include_foreign=False
            ),
            id="sole-foreign-project",
        ),
        pytest.param("    (instances\n    )\n", id="empty-instances"),
        pytest.param(
            _instance_block(("RV2", "RV6"), project_name="other", include_foreign=True),
            id="ambiguous-projects",
        ),
    ],
)
def test_export_ignores_unresolved_instance_tables_when_native_links_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    board_project: object,
    foreign_project: object,
    instance_text: str,
) -> None:
    """Foreign, empty and ambiguous cached tables cannot block real native links."""
    (tmp_path / "foreign.kicad_pro").write_text("{}", encoding="utf-8")
    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2", "RV6"),
        [_part("RV2", "C101", True), _part("RV6", "C101", True)],
        instance_text=instance_text,
        pcbnew=_project_api(board_project, {"foreign.kicad_pro": foreign_project}),
    )
    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == ["no"]
    assert '(property "LCSC" "C101"' in result
    assert instance_text in result


def test_export_uses_paths_despite_stale_mixed_project_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale tables and PCB annotation drift cannot redirect either field update."""
    path = tmp_path / "board.kicad_sch"
    original = _MIXED_PROJECT_FIXTURE.read_text(encoding="utf-8").replace(
        "(kicad_sch\n", '(kicad_sch\n  (uuid "root-current")\n', 1
    )
    path.write_text(original, encoding="utf-8")
    rows = [
        {
            **_part("R77", "C100", True),
            "component_id": "fp-one",
            "schematic_path": "/root-current/11111111-1111-4111-8111-111111111111",
        },
        {
            **_part("R88", "C200", False),
            "component_id": "fp-two",
            "schematic_path": "/root-current/22222222-2222-4222-8222-222222222222",
        },
    ]
    outcome = _load_schematic(tmp_path, monkeypatch, 9, [path], rows)
    assert _lcsc_values(path) == ["C100", "C200"]
    assert re.findall(
        r"^\s*\(in_bom\s+(yes|no)\)", path.read_text(encoding="utf-8"), re.MULTILINE
    ) == ["no", "yes"]
    assert '(project "previous-board"' in path.read_text(encoding="utf-8")
    assert outcome.retirement_eligible


@pytest.mark.parametrize("version", [8], ids=["kicad8+"])
def test_export_keeps_symbol_resolution_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Instance resolution state does not leak between consecutive symbols."""
    symbols = "\n".join(
        [
            _symbol(version, "yes", ("RV2", "RV6")),
            _symbol(
                version,
                "no",
                ("RV3",),
                reference="RV3",
                symbol_uuid="symbol-uuid-2",
            ),
        ]
    )
    path = tmp_path / "two-symbols.kicad_sch"
    path.write_text(
        f"""(kicad_sch
  (uuid "root-fixture")
  (lib_symbols)
{symbols}
)
""",
        encoding="utf-8",
    )
    parts = [
        _part("RV2", "C102", True),
        _part("RV6", "C102", True),
        _part("RV3", "C103", False),
        _part("RV99", "C104", False),
    ]

    _load_schematic(tmp_path, monkeypatch, version, [path], parts)
    result = path.read_text(encoding="utf-8")

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == [
        "no",
        "yes",
    ]


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
def test_export_uses_loaded_project_for_renamed_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A renamed board still resolves assignments through its real UUID paths."""
    owner_project = object()
    foreign_project = object()
    (tmp_path / "realproject.kicad_pro").write_text("{}", encoding="utf-8")
    (tmp_path / "foreign.kicad_pro").write_text("{}", encoding="utf-8")
    pcbnew = _project_api(
        owner_project,
        {
            "realproject.kicad_pro": owner_project,
            "foreign.kicad_pro": foreign_project,
        },
    )
    parts = [
        _part("RV2", "C101", True),
        _part("RV6", "C101", True),
        _part("RV99", "C104", False),
    ]

    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2", "RV6"),
        parts,
        project_name="realproject",
        board_name="renamed_board.kicad_pcb",
        pcbnew=pcbnew,
    )

    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == ["no"]
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]


@pytest.mark.parametrize(
    "version",
    [7, 8],
    ids=["kicad7", "kicad8+"],
)
@pytest.mark.parametrize(
    "match_count", [None, 0, 2], ids=["unloaded", "no-match", "multiple-matches"]
)
def test_export_resolves_links_without_authenticated_project_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    match_count: Optional[int],  # noqa: UP045
) -> None:
    """Project naming is irrelevant to UUID-linked symbol and BOM synchronization."""
    result = _run_export(
        tmp_path,
        monkeypatch,
        version,
        "yes",
        ("RV2", "RV6"),
        [_part("RV2", "C101", True), _part("RV6", "C101", True)],
        project_name="renamed_board",
        board_name="renamed_board.kicad_pcb",
        pcbnew=_ambiguous_project_api(tmp_path, match_count),
    )
    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", result, re.MULTILINE) == ["no"]
    assert '(property "LCSC" "C101"' in result


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize(
    "match_count", [None, 0, 2], ids=["unloaded", "no-match", "multiple-matches"]
)
def test_unresolved_native_link_preserves_target_while_saving_linked_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    match_count: Optional[int],  # noqa: UP045
) -> None:
    """An unresolved UUID never falls back to reference or blocks a safe update."""
    path = tmp_path / "board.kicad_sch"
    first = _symbol(version, "yes", ("R1",), reference="R1")
    second = _symbol(version, "yes", ("R2",), reference="R2")
    path.write_text(
        f'(kicad_sch\n  (uuid "root")\n{first}\n{second}\n)\n', encoding="utf-8"
    )
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-unresolved",
            "schematic_path": "/root/missing-symbol",
        },
        {
            **_part("R2", "C200", True),
            "component_id": "fp-safe",
            "schematic_path": "/root/symbol-R2",
        },
    ]
    outcome = _load_schematic(
        tmp_path,
        monkeypatch,
        version,
        [path],
        rows,
        board_name="renamed_board.kicad_pcb",
        pcbnew=_ambiguous_project_api(tmp_path, match_count),
    )
    assert _lcsc_values(path) == ["OLD", "C200"]
    assert first in path.read_text(encoding="utf-8")
    assert not outcome.retirement_eligible
    assert any("R1" in str(item) for item in outcome.diagnostics)


def _sheet(version: int, file_name: str, sheet_uuid: Optional[str] = None) -> str:  # noqa: UP045
    """Return a sheet symbol that uses file_name, in the selected serialization."""
    sheet_uuid = sheet_uuid or "sheet-" + re.sub(r"[^a-zA-Z0-9-]", "-", file_name)
    if version == 7:
        return f'  (sheet (uuid "{sheet_uuid}") (at 100 50) (property "Sheetfile" "{file_name}" (at 100 60 0)))\n'
    return f"""  (sheet
    (uuid "{sheet_uuid}")
    (at 100 50)
    (property "Sheetfile" "{file_name}"
      (at 100 60 0)
    )
  )
"""


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_nothing_while_the_schematic_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A KiCad lock stops the export until the caller approves writing past it."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",))
    path.write_text(original, encoding="utf-8")
    (tmp_path / "~board.kicad_sch.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [_part("RV2", "C101", False)]

    with pytest.raises(SchematicLockedError, match="locked by alice@mac") as raised:
        _load_schematic(tmp_path, monkeypatch, version, [path], parts)
    assert path.read_text(encoding="utf-8") == original
    assert not _backup(tmp_path / "child.kicad_sch", tmp_path).exists()

    approved = [locked for locked, _info in raised.value.locks]
    _load_schematic(
        tmp_path, monkeypatch, version, [path], parts, approved_locks=approved
    )
    result = path.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_nothing_when_a_sheet_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A missing sheet stops the export before any sheet is rewritten."""
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "child.kicad_sch"
    root_text = _schematic(version, "yes", ("RV2",)).replace(
        "\n)\n",
        "\n"
        + _sheet(version, "child.kicad_sch")
        + _sheet(version, "gone.kicad_sch")
        + ")\n",
    )
    child_text = _schematic(version, "yes", ("RV3",), reference="RV3")
    root.write_text(root_text, encoding="utf-8")
    child.write_text(child_text, encoding="utf-8")
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    with pytest.raises(
        FileNotFoundError, match="'gone.kicad_sch' used in 'board.kicad_sch'"
    ):
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)

    assert root.read_text(encoding="utf-8") == root_text
    assert child.read_text(encoding="utf-8") == child_text
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "board.kicad_sch",
        "child.kicad_sch",
    ]


@pytest.mark.parametrize("target_exists", [False, True], ids=["missing", "existing"])
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_ignores_a_symbol_field_named_sheetfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, target_exists: bool
) -> None:
    """A symbol's custom Sheetfile field is neither followed nor fatal."""
    lcsc_property = (
        '    (property "LCSC" "OLD" (at 0 0 0))\n'
        if version == 7
        else '    (property "LCSC" "OLD"\n      (at 0 0 0)\n    )\n'
    )
    custom_field = lcsc_property.replace(
        '"LCSC" "OLD"', '"Sheetfile" "notes.kicad_sch"'
    )
    path = tmp_path / "board.kicad_sch"
    path.write_text(
        _schematic(version, "yes", ("RV2",)).replace(
            lcsc_property, custom_field + lcsc_property
        ),
        encoding="utf-8",
    )
    notes = tmp_path / "notes.kicad_sch"
    notes_text = _schematic(version, "yes", ("RV9",), reference="RV9")
    if target_exists:
        notes.write_text(notes_text, encoding="utf-8")
    parts = [_part("RV2", "C101", False), _part("RV9", "C111", False)]

    _load_schematic(tmp_path, monkeypatch, version, [path], parts)

    result = path.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]
    assert '(property "Sheetfile" "notes.kicad_sch"' in result
    if target_exists:
        assert notes.read_text(encoding="utf-8") == notes_text
        assert not _backup(tmp_path / "notes.kicad_sch", tmp_path).exists()


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_nothing_past_an_unapproved_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Approving the lock on one sheet does not approve a lock on another."""
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "child.kicad_sch"
    root_text = _schematic(version, "yes", ("RV2",)).replace(
        "\n)\n", "\n" + _sheet(version, "child.kicad_sch") + ")\n"
    )
    child_text = _schematic(version, "yes", ("RV3",), reference="RV3")
    root.write_text(root_text, encoding="utf-8")
    child.write_text(child_text, encoding="utf-8")
    for locked in (root, child):
        (tmp_path / f"~{locked.name}.lck").write_text(
            '{"hostname":"mac","username":"alice"}', encoding="utf-8"
        )
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    with pytest.raises(SchematicLockedError) as raised:
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)
    locked = [path for path, _info in raised.value.locks]
    assert [Path(path).name for path in locked] == [
        "board.kicad_sch",
        "child.kicad_sch",
    ]

    with pytest.raises(SchematicLockedError, match="'child.kicad_sch' is locked"):
        _load_schematic(
            tmp_path, monkeypatch, version, [root], parts, approved_locks=locked[:1]
        )
    assert root.read_text(encoding="utf-8") == root_text
    assert child.read_text(encoding="utf-8") == child_text

    _load_schematic(
        tmp_path, monkeypatch, version, [root], parts, approved_locks=locked
    )
    assert re.findall(
        r'\(property\s+"LCSC"\s+"([^"]*)"', child.read_text(encoding="utf-8")
    ) == ["C110"]


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize(
    "comment",
    [
        '  # (sheet (property "Sheetfile" "missing.kicad_sch"))\n',
        "  # ignored closing parentheses )))\n",
        '  # ignored opening parentheses ((( and an "unterminated quote\n',
    ],
    ids=["fake-sheet", "unbalanced-parentheses", "unclosed-quote"],
)
def test_export_comments_do_not_hide_child_locks_or_create_sheets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    comment: str,
) -> None:
    """Only real child sheets participate in preflight and receive the export."""
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "child#literal.kicad_sch"
    sheet = _sheet(version, child.name, "child-sheet").replace(
        '(property "Sheetfile"', "\n" + comment + '    (property "Sheetfile"', 1
    )
    root_text = _schematic(version, "yes", ("RV2",)).replace(
        "\n)\n", "\n" + sheet + ")\n"
    )
    child_text = _schematic(version, "yes", ("RV3",), reference="RV3")
    root.write_text(root_text, encoding="utf-8")
    child.write_text(child_text, encoding="utf-8")
    (tmp_path / f"~{child.name}.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [
        {
            **_part("RV2", "C200", False),
            "component_id": "root-footprint",
            "schematic_path": "/root-RV2/symbol-RV2",
        },
        {
            **_part("RV3", "C300", False),
            "component_id": "child-footprint",
            "schematic_path": "/root-RV2/child-sheet/symbol-RV3",
        },
    ]

    with pytest.raises(SchematicLockedError, match="locked by alice@mac") as raised:
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)

    approved = [path for path, _info in raised.value.locks]
    assert approved == [str(child)]
    assert root.read_text(encoding="utf-8") == root_text
    assert child.read_text(encoding="utf-8") == child_text
    assert not list(tmp_path.rglob("*_old"))

    _load_schematic(
        tmp_path, monkeypatch, version, [root], parts, approved_locks=approved
    )

    assert _lcsc_values(root) == ["C200"]
    assert _lcsc_values(child) == ["C300"]
    written = root.read_text(encoding="utf-8")
    assert comment in written
    assert f'(property "Sheetfile" "{child.name}"' in written
    assert _backup(root, tmp_path).read_text(encoding="utf-8") == root_text
    assert _backup(child, tmp_path).read_text(encoding="utf-8") == child_text
    assert not (tmp_path / "missing.kicad_sch").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_finds_the_lock_beside_a_symlinked_schematic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """KiCad locks the path it opened, which may be a link to the file it writes."""
    target = tmp_path / "shared" / "real.kicad_sch"
    target.parent.mkdir()
    alias = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",))
    target.write_text(original, encoding="utf-8")
    alias.symlink_to(target)
    (tmp_path / "~board.kicad_sch.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [_part("RV2", "C101", False)]

    with pytest.raises(
        SchematicLockedError, match="'board.kicad_sch' is locked by alice@mac"
    ) as raised:
        _load_schematic(tmp_path, monkeypatch, version, [alias], parts)
    assert target.read_text(encoding="utf-8") == original

    approved = [locked for locked, _info in raised.value.locks]
    _load_schematic(
        tmp_path, monkeypatch, version, [alias], parts, approved_locks=approved
    )
    assert alias.is_symlink()
    result = target.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]
    backup = _backup(target, tmp_path)
    assert backup.read_text(encoding="utf-8") == original
    assert not _backup(tmp_path / "child.kicad_sch", tmp_path).exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_checks_every_name_of_a_shared_schematic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A lock beside any name of a schematic stops the export; it is written once."""
    target = tmp_path / "real.kicad_sch"
    alias = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",))
    target.write_text(original, encoding="utf-8")
    alias.symlink_to(target)
    (tmp_path / "~board.kicad_sch.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [_part("RV2", "C101", False)]

    with pytest.raises(SchematicLockedError, match="'board.kicad_sch'") as raised:
        _load_schematic(tmp_path, monkeypatch, version, [target, alias], parts)
    assert target.read_text(encoding="utf-8") == original

    approved = [locked for locked, _info in raised.value.locks]
    _load_schematic(
        tmp_path, monkeypatch, version, [target, alias], parts, approved_locks=approved
    )
    result = target.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]
    # Written once: the backup holds the original, not an already exported copy.
    backup = _backup(tmp_path / "real.kicad_sch", tmp_path)
    assert backup.read_text(encoding="utf-8") == original


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("first_beside", ["link", "target"])
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_reports_a_lock_that_appears_beside_the_other_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, first_beside: str
) -> None:
    """Approving the lock the user saw does not approve one taken since, elsewhere."""
    target = tmp_path / "shared" / "real.kicad_sch"
    target.parent.mkdir()
    alias = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("RV2",))
    target.write_text(original, encoding="utf-8")
    alias.symlink_to(target)
    first, second = (alias, target) if first_beside == "link" else (target, alias)
    parts = [_part("RV2", "C101", False)]

    (first.parent / f"~{first.name}.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    with pytest.raises(SchematicLockedError) as raised:
        _load_schematic(tmp_path, monkeypatch, version, [alias], parts)
    approved = [locked for locked, _info in raised.value.locks]

    (second.parent / f"~{second.name}.lck").write_text(
        '{"hostname":"mac","username":"bob"}', encoding="utf-8"
    )
    with pytest.raises(
        SchematicLockedError, match=f"'{second.name}' is locked by bob"
    ) as raised:
        _load_schematic(
            tmp_path, monkeypatch, version, [alias], parts, approved_locks=approved
        )
    assert target.read_text(encoding="utf-8") == original
    assert not list(tmp_path.rglob("*_old"))

    approved += [locked for locked, _info in raised.value.locks]
    _load_schematic(
        tmp_path, monkeypatch, version, [alias], parts, approved_locks=approved
    )
    result = target.read_text(encoding="utf-8")
    assert re.findall(r'\(property\s+"LCSC"\s+"([^"]*)"', result) == ["C101"]


def _two_named_child(
    tmp_path: Path, version: int, first: str, second: str
) -> tuple[Path, str]:
    """Write a root using a child sheet under two names; return the child and its text."""
    root = tmp_path / "board.kicad_sch"
    root.write_text(
        _schematic(version, "yes", ("RV2",)).replace(
            "\n)\n",
            "\n" + _sheet(version, first) + _sheet(version, second) + ")\n",
        ),
        encoding="utf-8",
    )
    child = tmp_path / first
    child_text = _schematic(version, "yes", ("RV3",), reference="RV3")
    child.write_text(child_text, encoding="utf-8")
    return child, child_text


def _lcsc_values(path: Path) -> list[str]:
    return re.findall(
        r'\(property\s+"LCSC"\s+"([^"]*)"', path.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_every_hard_linked_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Replacing one name of a hard-linked sheet leaves the other; both get the export."""
    child, child_text = _two_named_child(
        tmp_path, version, "child.kicad_sch", "twin.kicad_sch"
    )
    twin = tmp_path / "twin.kicad_sch"
    os.link(child, twin)
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    _load_schematic(
        tmp_path, monkeypatch, version, [tmp_path / "board.kicad_sch"], parts
    )

    assert _lcsc_values(child) == ["C110"]
    assert _lcsc_values(twin) == ["C110"]
    for backup in (
        _backup(tmp_path / "child.kicad_sch", tmp_path),
        _backup(tmp_path / "twin.kicad_sch", tmp_path),
    ):
        assert backup.read_text(encoding="utf-8") == child_text


def _case_insensitive(tmp_path: Path) -> bool:
    (tmp_path / "CaseProbe").touch()
    return (tmp_path / "caseprobe").exists()


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_a_case_aliased_sheet_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Two spellings of one directory entry are one write, so the backup is the original."""
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive filesystem")
    child, child_text = _two_named_child(
        tmp_path, version, "child.kicad_sch", "Child.kicad_sch"
    )
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    _load_schematic(
        tmp_path, monkeypatch, version, [tmp_path / "board.kicad_sch"], parts
    )

    assert _lcsc_values(child) == ["C110"]
    assert (
        _backup(tmp_path / "child.kicad_sch", tmp_path).read_text(encoding="utf-8")
        == child_text
    )


def _directory_aliases(tmp_path: Path, version: int) -> tuple[Path, Path, str]:
    """Reach shared/sub.kicad_sch as a/block/sub and b/block/sub; sub uses ../child."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "sub.kicad_sch").write_text(
        _schematic(version, "yes", ("RV3",), reference="RV3").replace(
            "\n)\n", "\n" + _sheet(version, "../child.kicad_sch") + ")\n"
        ),
        encoding="utf-8",
    )
    child_text = _schematic(version, "yes", ("RV4",), reference="RV4")
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "block").symlink_to(shared, target_is_directory=True)
        (tmp_path / name / "child.kicad_sch").write_text(child_text, encoding="utf-8")
    (tmp_path / "board.kicad_sch").write_text(
        _schematic(version, "yes", ("RV2",)).replace(
            "\n)\n",
            "\n"
            + _sheet(version, "a/block/sub.kicad_sch")
            + _sheet(version, "b/block/sub.kicad_sch")
            + ")\n",
        ),
        encoding="utf-8",
    )
    return (
        tmp_path / "a" / "child.kicad_sch",
        tmp_path / "b" / "child.kicad_sch",
        child_text,
    )


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("second_child", ["present", "missing", "locked"])
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_follows_each_directory_alias_to_its_own_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, second_child: str
) -> None:
    """One sheet under two directory links has two ../child files, each checked."""
    first, second, child_text = _directory_aliases(tmp_path, version)
    parts = [
        _part("RV2", "C101", False),
        _part("RV3", "C112", False),
        _part("RV4", "C110", False),
    ]
    root = tmp_path / "board.kicad_sch"

    if second_child == "present":
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)
        assert _lcsc_values(tmp_path / "shared" / "sub.kicad_sch") == ["C112"]
        assert _lcsc_values(first) == ["C110"]
        assert _lcsc_values(second) == ["C110"]
        return

    if second_child == "missing":
        second.unlink()
        expected: Any = pytest.raises(
            FileNotFoundError, match="Sheet file '../child.kicad_sch'"
        )
    else:
        (second.parent / "~child.kicad_sch.lck").write_text(
            '{"hostname":"mac","username":"alice"}', encoding="utf-8"
        )
        expected = pytest.raises(SchematicLockedError, match="locked by alice@mac")
    with expected:
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)
    assert _lcsc_values(root) == ["OLD"]
    assert _lcsc_values(first) == ["OLD"]
    assert not list(tmp_path.rglob("*_old"))


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_checks_the_lock_of_the_project_schematic_that_is_not_a_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """KiCad always opens and locks <project>.kicad_sch, even when it is no root."""
    from schematic_safety import resolve_project_schematics

    board = tmp_path / "board.kicad_sch"
    board_text = _schematic(version, "yes", ("RV2",))
    board.write_text(board_text, encoding="utf-8")
    power = tmp_path / "power.kicad_sch"
    power.write_text(
        _schematic(version, "yes", ("RV3",), reference="RV3"), encoding="utf-8"
    )
    (tmp_path / "board.kicad_pro").write_text(
        '{"schematic": {"top_level_sheets": [{"filename": "power.kicad_sch"}]}}',
        encoding="utf-8",
    )
    (tmp_path / "~board.kicad_sch.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [_part("RV3", "C113", False)]
    roots = resolve_project_schematics(str(tmp_path), "board.kicad_pcb")
    assert roots == [str(power)]

    with pytest.raises(
        SchematicLockedError, match="'board.kicad_sch' is locked by alice@mac"
    ) as raised:
        _load_schematic(tmp_path, monkeypatch, version, [power], parts)
    assert _lcsc_values(power) == ["OLD"]

    approved = [locked for locked, _info in raised.value.locks]
    _load_schematic(
        tmp_path, monkeypatch, version, [power], parts, approved_locks=approved
    )
    assert _lcsc_values(power) == ["C113"]
    assert board.read_text(encoding="utf-8") == board_text
    assert not _backup(tmp_path / "child.kicad_sch", tmp_path).exists()


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_nothing_when_a_sheet_is_not_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A sheet that cannot be read stops the export before any sheet is written."""
    child, _child_text = _two_named_child(
        tmp_path, version, "child.kicad_sch", "child.kicad_sch"
    )
    root = tmp_path / "board.kicad_sch"
    root_text = root.read_text(encoding="utf-8")
    child.write_bytes(b"(kicad_sch \xb5)\n")
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    with pytest.raises(ValueError, match="Sheet file 'child.kicad_sch' is not UTF-8"):
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)
    assert root.read_text(encoding="utf-8") == root_text
    assert not list(tmp_path.rglob("*_old"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_nothing_when_a_sheet_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A read-only sheet, which KiCad would refuse to save, stops the export first."""
    child, _child_text = _two_named_child(
        tmp_path, version, "child.kicad_sch", "child.kicad_sch"
    )
    root = tmp_path / "board.kicad_sch"
    root_text = root.read_text(encoding="utf-8")
    child.chmod(0o444)
    parts = [_part("RV2", "C101", False), _part("RV3", "C110", False)]

    with pytest.raises(PermissionError, match="'child.kicad_sch' is read-only"):
        _load_schematic(tmp_path, monkeypatch, version, [root], parts)
    assert root.read_text(encoding="utf-8") == root_text
    assert not list(tmp_path.rglob("*_old"))


def test_file_identity_is_unknown_without_an_inode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero inode, as some Windows filesystems report, identifies nothing."""
    monkeypatch.setattr(
        _module,
        "os",
        types.SimpleNamespace(
            stat=lambda _path: types.SimpleNamespace(st_dev=1, st_ino=0)
        ),
    )
    assert _module._file_identity("anything.kicad_sch") is None


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_writes_every_name_when_files_have_no_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Without file identity no name is skipped: a repeated write beats a lost one."""
    target = tmp_path / "real.kicad_sch"
    alias = tmp_path / "board.kicad_sch"
    target.write_text(_schematic(version, "yes", ("RV2",)), encoding="utf-8")
    alias.symlink_to(target)
    monkeypatch.setattr(_module, "_file_identity", lambda _path: None)
    parts = [_part("RV2", "C101", False)]

    _load_schematic(tmp_path, monkeypatch, version, [target, alias], parts)

    assert _lcsc_values(target) == ["C101"]
    assert _lcsc_values(_backup(tmp_path / "real.kicad_sch", tmp_path)) == ["C101"]


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_export_checks_the_loaded_projects_lock_for_a_renamed_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A board saved under another name is still locked through its project's schematic."""
    power = tmp_path / "power.kicad_sch"
    power.write_text(
        _schematic(version, "yes", ("RV3",), reference="RV3"), encoding="utf-8"
    )
    (tmp_path / "realproject.kicad_pro").write_text("{}", encoding="utf-8")
    project = object()
    pcbnew = _project_api(project, {"realproject.kicad_pro": project})
    (tmp_path / "~realproject.kicad_sch.lck").write_text(
        '{"hostname":"mac","username":"alice"}', encoding="utf-8"
    )
    parts = [_part("RV3", "C113", False)]

    with pytest.raises(SchematicLockedError, match="'realproject.kicad_sch' is locked"):
        _load_schematic(
            tmp_path,
            monkeypatch,
            version,
            [power],
            parts,
            board_name="renamed_board.kicad_pcb",
            pcbnew=pcbnew,
        )
    assert _lcsc_values(power) == ["OLD"]


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("status,expected", [("missing", "C900"), ("empty", "")])
def test_missing_assignment_preserves_and_explicit_empty_clears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    status: str,
    expected: str,
) -> None:
    """An absent footprint field must never be serialized as a user clear."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1").replace(
        '"LCSC" "OLD"', '"LCSC" "C900"'
    )
    path.write_text(original, encoding="utf-8")
    row = {
        **_part("R1", "", True),
        "component_id": "fp-one",
        "schematic_path": "/root-R1/symbol-R1",
        "assignment_status": status,
        "fields": {} if status == "missing" else {"LCSC": ""},
    }

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], [row])

    assert _lcsc_values(path) == [expected]
    assert "(in_bom no)" in path.read_text(encoding="utf-8")
    assert outcome.retirement_eligible
    assert not outcome.diagnostics
    if status == "missing":
        assert outcome.preserved == ("fp-one",)
        assert any("fp-one" in item for item in outcome.advisory)
    else:
        assert outcome.saved == ("fp-one",)
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_invalid_and_conflicting_assignments_report_each_footprint_and_save_safe_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Unsafe fields preserve their values while safe assignments and BOM states save."""
    path = tmp_path / "board.kicad_sch"
    statuses = ("missing", "invalid", "conflict", "valid")
    fields = (
        {},
        {"LCSC": "bad-value"},
        {"LCSC": "C100", "JLCPCB": "C200"},
        {"LCSC": "C300"},
    )
    symbols = "\n".join(
        _symbol(
            version,
            "yes",
            (f"R{index + 1}",),
            reference=f"R{index + 1}",
            symbol_uuid=f"symbol-{index}",
        )
        for index in range(4)
    )
    original = f'(kicad_sch\n  (uuid "root")\n{symbols}\n)\n'
    path.write_text(original, encoding="utf-8")
    rows = [
        {
            **_part(f"R{index + 1}", "C300" if status == "valid" else "", True),
            "component_id": f"fp-{index}",
            "schematic_path": f"/root/symbol-{index}",
            "assignment_status": status,
            "fields": fields[index],
        }
        for index, status in enumerate(statuses)
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], rows)

    assert _lcsc_values(path) == ["OLD", "OLD", "OLD", "C300"]
    assert (
        re.findall(
            r"^\s*\(in_bom\s+(yes|no)\)", path.read_text(encoding="utf-8"), re.MULTILINE
        )
        == ["no"] * 4
    )
    assert outcome.saved == ("fp-3",)
    assert outcome.preserved == ("fp-0",)
    assert set(outcome.skipped) == {"fp-1", "fp-2"}
    assert not outcome.retirement_eligible
    for index in range(3):
        assert any(f"fp-{index}" in item for item in outcome.diagnostics)
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_copied_sheets_with_same_symbol_uuid_receive_independent_assignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Copied sheet files share UUIDs and labels, but each actual sheet path is unique."""
    root = tmp_path / "board.kicad_sch"
    first, second = tmp_path / "first.kicad_sch", tmp_path / "second.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1")
    first.write_text(original, encoding="utf-8")
    second.write_text(original, encoding="utf-8")
    root.write_text(
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, first.name, "sheet-first")
        + _sheet(version, second.name, "sheet-second")
        + ")\n",
        encoding="utf-8",
    )
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/root/sheet-first/symbol-R1",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-second",
            "schematic_path": "/root/sheet-second/symbol-R1",
        },
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    assert _lcsc_values(first) == ["C100"]
    assert _lcsc_values(second) == ["C200"]
    assert "(in_bom no)" in first.read_text(encoding="utf-8")
    assert "(in_bom yes)" in second.read_text(encoding="utf-8")
    assert outcome.retirement_eligible
    for path in (first, second):
        assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_blocked_backup_folder_stops_the_export_before_any_sheet_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Every backup folder is made before the first sheet is written."""
    root = tmp_path / "board.kicad_sch"
    first = tmp_path / "first.kicad_sch"
    second = tmp_path / "sheets" / "second.kicad_sch"
    second.parent.mkdir()
    original = _schematic(version, "yes", ("R1",), reference="R1")
    first.write_text(original, encoding="utf-8")
    second.write_text(original, encoding="utf-8")
    root_text = (
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, first.name, "sheet-first")
        + _sheet(version, "sheets/second.kicad_sch", "sheet-second")
        + ")\n"
    )
    root.write_text(root_text, encoding="utf-8")
    blocker = _backup(second, tmp_path).parent
    blocker.parent.mkdir(parents=True)
    blocker.write_text("A file where a backup folder is required", encoding="utf-8")
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/root/sheet-first/symbol-R1",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-second",
            "schematic_path": "/root/sheet-second/symbol-R1",
        },
    ]

    with pytest.raises(OSError):
        _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    assert root.read_text(encoding="utf-8") == root_text
    for path in (first, second):
        assert path.read_text(encoding="utf-8") == original
    assert not _backup(first, tmp_path).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX absolute paths")
@pytest.mark.parametrize("version", [7, 8])
def test_backup_collision_with_an_unchanged_sheet_stops_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A changed sheet may not replace the backup an unchanged sheet relies on."""
    root = tmp_path / "board.kicad_sch"
    outside = tmp_path.parent / f"{tmp_path.name}-shared" / "power.kicad_sch"
    outside.parent.mkdir()
    mirror = tmp_path.joinpath("outside-project", *outside.parts[1:])
    mirror.parent.mkdir(parents=True)
    original = _schematic(version, "yes", ("R1",), reference="R1")
    outside.write_text(original, encoding="utf-8")
    mirror.write_text(original, encoding="utf-8")
    root_text = (
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, os.path.relpath(outside, tmp_path), "sheet-outside")
        + _sheet(version, os.path.relpath(mirror, tmp_path), "sheet-mirror")
        + ")\n"
    )
    root.write_text(root_text, encoding="utf-8")
    kept_backup = _backup(outside, tmp_path)
    kept_backup.parent.mkdir(parents=True)
    kept_backup.write_text("the outside sheet's recovery copy", encoding="utf-8")
    rows = [
        {
            **_part("R1", "", False),
            "component_id": "fp-outside",
            "schematic_path": "/root/sheet-outside/symbol-R1",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-mirror",
            "schematic_path": "/root/sheet-mirror/symbol-R1",
        },
    ]

    with pytest.raises(ValueError, match="same file"):
        _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    for path in (outside, mirror):
        assert path.read_text(encoding="utf-8") == original
    assert kept_backup.read_text(encoding="utf-8") == (
        "the outside sheet's recovery copy"
    )


@pytest.mark.skipif(os.name == "nt", reason="Backslashes in POSIX file names")
@pytest.mark.parametrize("version", [7, 8])
def test_too_long_backup_name_stops_the_export_before_any_sheet_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A backup name escaped past the name limit fails before the first write."""
    root = tmp_path / "board.kicad_sch"
    first = tmp_path / "first.kicad_sch"
    # Fits as a sheet and as its own temporary file, but each backslash is
    # stored as %5C, so its backup's temporary file is too long a name
    second = tmp_path / ("s" * 110 + "\\" * 45 + ".kicad_sch")
    original = _schematic(version, "yes", ("R1",), reference="R1")
    for path in (first, second):
        path.write_text(original, encoding="utf-8")
    root_text = (
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, first.name, "sheet-first")
        + _sheet(version, second.name.replace("\\", "\\\\"), "sheet-second")
        + ")\n"
    )
    root.write_text(root_text, encoding="utf-8")
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/root/sheet-first/symbol-R1",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-second",
            "schematic_path": "/root/sheet-second/symbol-R1",
        },
    ]

    with pytest.raises(OSError, match="cannot be written"):
        _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    for path in (first, second):
        assert path.read_text(encoding="utf-8") == original
    assert not _backup(first, tmp_path).exists()


# power.kicad_sch's backup name is the folder of child.kicad_sch's backup
_FOLDER_COLLISION_SHEETS = (
    "first.kicad_sch",
    "power.kicad_sch",
    "power.kicad_sch_old/child.kicad_sch",
)


def _three_sheet_project(
    tmp_path: Path, version: int, names: Sequence[str]
) -> tuple[Path, str, str, list[dict[str, object]]]:
    """Write a root over the named sheets, each with an R1 that gets a new LCSC."""
    root = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1")
    sheets = "".join(
        _sheet(version, name, f"sheet-{index}") for index, name in enumerate(names)
    )
    root_text = '(kicad_sch\n  (uuid "root")\n' + sheets + ")\n"
    root.write_text(root_text, encoding="utf-8")
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(original, encoding="utf-8")
    rows = [
        {
            **_part("R1", f"C{index + 100}", False),
            "component_id": f"fp-{index}",
            "schematic_path": f"/root/sheet-{index}/symbol-R1",
        }
        for index in range(len(names))
    ]
    return root, root_text, original, rows


@pytest.mark.parametrize("version", [7, 8])
def test_backup_that_would_replace_a_folder_stops_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A sheet's backup name that is another sheet's backup folder fails first."""
    names = _FOLDER_COLLISION_SHEETS
    root, root_text, original, rows = _three_sheet_project(tmp_path, version, names)

    with pytest.raises(OSError, match="would replace the folder"):
        _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    assert root.read_text(encoding="utf-8") == root_text
    for name in names:
        assert (tmp_path / name).read_text(encoding="utf-8") == original
        assert not _backup(tmp_path / name, tmp_path).is_file()


@pytest.mark.skipif(os.name == "nt", reason="Symlinks need privileges on Windows")
@pytest.mark.parametrize("version", [7, 8])
def test_backup_that_would_replace_a_linked_backup_folder_stops_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A link the write would replace may not carry another sheet's backup."""
    names = _FOLDER_COLLISION_SHEETS
    root, root_text, original, rows = _three_sheet_project(tmp_path, version, names)
    kept = tmp_path / "kept"
    kept.mkdir()
    link = _backup(tmp_path / "power.kicad_sch", tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(kept, target_is_directory=True)

    with pytest.raises(ValueError, match="holds the backup"):
        _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    assert root.read_text(encoding="utf-8") == root_text
    for name in names:
        assert (tmp_path / name).read_text(encoding="utf-8") == original
    assert link.is_symlink()


@pytest.mark.parametrize("version", [7, 8])
@pytest.mark.parametrize("locally_modified", [False, True])
@pytest.mark.parametrize("unit_two_placed", [False, True])
def test_multi_unit_component_and_safe_single_unit_sibling_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    locally_modified: bool,
    unit_two_placed: bool,
) -> None:
    """One UUID anchor expands all placed units, including edited and partial sets."""
    path = tmp_path / "board.kicad_sch"
    name = "Device:Dual_modified" if locally_modified else "Device:Dual"
    library = f"""  (lib_symbols
    (symbol "{name}"
      (symbol "Dual_1_1")
      (symbol "Dual_2_1")
    )
  )"""
    first = _symbol(
        version, "yes", ("U1",), reference="U1", symbol_uuid="unit-one"
    ).replace('"Device:R"', '"Device:Dual"')
    second = (
        _symbol(version, "yes", ("U1",), reference="U1", symbol_uuid="unit-two")
        .replace('"Device:R"', '"Device:Dual"')
        .replace("(unit 1)", "(unit 2)")
    )
    if locally_modified:
        first = first.replace(
            '(lib_id "Device:Dual")',
            '(lib_id "Device:Dual") (lib_name "Device:Dual_modified")',
        )
        second = second.replace(
            '(lib_id "Device:Dual")',
            '(lib_id "Device:Dual") (lib_name "Device:Dual_modified")',
        )
    if not unit_two_placed:
        second = ""
    resistor = _symbol(version, "yes", ("R1",), reference="R1")
    original = (
        f'(kicad_sch\n  (uuid "root")\n{library}\n{first}\n{second}\n{resistor}\n)\n'
    )
    path.write_text(original, encoding="utf-8")
    rows = [
        {
            **_part("U1", "C100", True),
            "component_id": "fp-dual",
            "schematic_path": "/root/unit-one",
        },
        {
            **_part("R1", "C200", True),
            "component_id": "fp-resistor",
            "schematic_path": "/root/symbol-R1",
        },
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], rows)

    written = path.read_text(encoding="utf-8")
    assert _lcsc_values(path) == ["C100"] * (1 + unit_two_placed) + ["C200"]
    assert re.findall(r"^\s*\(in_bom\s+(yes|no)\)", written, re.MULTILINE) == (
        ["no"] * (2 + unit_two_placed)
    )
    assert outcome.saved == ("fp-dual", "fp-resistor")
    assert outcome.retirement_eligible
    assert not outcome.diagnostics
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 8])
def test_case_aliased_shared_sheet_requires_consensus_before_either_field_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Case aliases of one file cannot commit contradictory physical symbol values."""
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive filesystem")
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "child.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1")
    child.write_text(original, encoding="utf-8")
    root.write_text(
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, "child.kicad_sch", "sheet-first")
        + _sheet(version, "Child.kicad_sch", "sheet-second")
        + ")\n",
        encoding="utf-8",
    )
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/root/sheet-first/symbol-R1",
        },
        {
            **_part("R2", "C200", False),
            "component_id": "fp-second",
            "schematic_path": "/root/sheet-second/symbol-R1",
        },
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    assert child.read_text(encoding="utf-8") == original
    assert not outcome.retirement_eligible
    assert not outcome.saved and not outcome.bom_saved
    for footprint in ("fp-first", "fp-second"):
        assert any(footprint in item for item in outcome.diagnostics)
    # Nothing in the sheet changes, so it is neither rewritten nor backed up
    assert not _backup(child, tmp_path).exists()


# KiCad 9.0 SCH_SHEET_PATH::PathAsString skips the real root UUID. KiCad 10's
# virtual nil root makes that same traversal retain the real root UUID instead.
# These literals model persisted PCB GetPath() links, including upgraded boards.
@pytest.mark.parametrize("version", [7, 8, 9])
def test_legacy_rootless_flat_path_updates_linked_symbol_despite_annotation_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A persisted pre-10 /symbol path is a valid link, independent of its label."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1")
    path.write_text(original, encoding="utf-8")
    row = {
        **_part("R77", "C100", True),
        "component_id": "fp-legacy",
        "schematic_path": "/symbol-R1",
    }

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], [row])

    assert _lcsc_values(path) == ["C100"]
    assert "(in_bom no)" in path.read_text(encoding="utf-8")
    assert outcome.saved == ("fp-legacy",)
    assert outcome.bom_saved == ("fp-legacy",)
    assert outcome.retirement_eligible
    assert _backup(path, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 9, 10])
@pytest.mark.parametrize("path_style", ["rootless", "mixed"])
@pytest.mark.parametrize(
    "state", ["agree", "assignment-disagrees", "bom-disagrees", "missing"]
)
def test_rootless_reused_sheet_links_require_independent_field_consensus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    path_style: str,
    state: str,
) -> None:
    """Rootless and rooted spellings still identify each real reused instance once."""
    root = tmp_path / "board.kicad_sch"
    child = tmp_path / "shared.kicad_sch"
    original = _schematic(version, "yes", ("R1", "R2"), reference="R1")
    child.write_text(original, encoding="utf-8")
    root.write_text(
        '(kicad_sch\n  (uuid "root")\n'
        + _sheet(version, child.name, "sheet-first")
        + _sheet(version, child.name, "sheet-second")
        + ")\n",
        encoding="utf-8",
    )
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/sheet-first/symbol-R1",
        }
    ]
    if state != "missing":
        second_path = "/sheet-second/symbol-R1"
        if path_style == "mixed":
            second_path = "/root" + second_path
        rows.append(
            {
                **_part(
                    "R2",
                    "C200" if state == "assignment-disagrees" else "C100",
                    state != "bom-disagrees",
                ),
                "component_id": "fp-second",
                "schematic_path": second_path,
            }
        )

    outcome = _load_schematic(tmp_path, monkeypatch, version, [root], rows)

    expected_assignment = (
        "OLD" if state in {"missing", "assignment-disagrees"} else "C100"
    )
    expected_bom = "yes" if state in {"missing", "bom-disagrees"} else "no"
    assert _lcsc_values(child) == [expected_assignment]
    assert f"(in_bom {expected_bom})" in child.read_text(encoding="utf-8")
    assert outcome.retirement_eligible == (state == "agree")
    if state == "agree":
        assert set(outcome.saved) == {"fp-first", "fp-second"}
        assert set(outcome.bom_saved) == {"fp-first", "fp-second"}
    else:
        assert outcome.diagnostics
    if state == "missing":
        # Nothing in the sheet changes, so it is neither rewritten nor backed up
        assert child.read_text(encoding="utf-8") == original
        assert not _backup(child, tmp_path).exists()
    else:
        assert _backup(child, tmp_path).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("version", [7, 9, 10])
def test_rooted_and_rootless_spellings_of_one_instance_do_not_count_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Two footprints claiming one instance are ambiguous even when values agree."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(version, "yes", ("R1",), reference="R1")
    path.write_text(original, encoding="utf-8")
    rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-rootless",
            "schematic_path": "/symbol-R1",
        },
        {
            **_part("R2", "C100", True),
            "component_id": "fp-rooted",
            "schematic_path": "/root-R1/symbol-R1",
        },
    ]

    outcome = _load_schematic(tmp_path, monkeypatch, version, [path], rows)

    assert path.read_text(encoding="utf-8") == original
    assert not outcome.saved and not outcome.bom_saved
    assert not outcome.retirement_eligible
    for footprint in ("fp-rootless", "fp-rooted"):
        assert any(footprint in item for item in outcome.diagnostics)


@pytest.mark.parametrize("version", [7, 9, 10])
def test_ambiguous_rootless_link_across_roots_preserves_but_rooted_links_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """The legacy spelling must resolve uniquely across the complete selected roots."""
    paths = [tmp_path / "first.kicad_sch", tmp_path / "second.kicad_sch"]
    originals = [
        _schematic(version, "yes", ("R1",), reference="R1").replace(
            '"root-R1"', f'"{root}"'
        )
        for root in ("root-first", "root-second")
    ]
    for path, original in zip(paths, originals):
        path.write_text(original, encoding="utf-8")
    ambiguous = {
        **_part("R1", "C100", True),
        "component_id": "fp-ambiguous",
        "schematic_path": "/symbol-R1",
    }

    outcome = _load_schematic(tmp_path, monkeypatch, version, paths, [ambiguous])

    assert outcome.unresolved == ("fp-ambiguous",)
    assert not outcome.retirement_eligible
    for path, original in zip(paths, originals):
        assert path.read_text(encoding="utf-8") == original

    rooted_rows = [
        {
            **_part("R1", "C100", True),
            "component_id": "fp-first",
            "schematic_path": "/root-first/symbol-R1",
        },
        {
            **_part("R1", "C200", False),
            "component_id": "fp-second",
            "schematic_path": "/root-second/symbol-R1",
        },
    ]
    resolved = _load_schematic(tmp_path, monkeypatch, version, paths, rooted_rows)

    assert _lcsc_values(paths[0]) == ["C100"]
    assert _lcsc_values(paths[1]) == ["C200"]
    assert "(in_bom no)" in paths[0].read_text(encoding="utf-8")
    assert "(in_bom yes)" in paths[1].read_text(encoding="utf-8")
    assert resolved.retirement_eligible
    for path, original in zip(paths, originals):
        assert _backup(path, tmp_path).read_text(encoding="utf-8") == original
