"""Preserve native field spelling and unrelated bytes through UUID-linked saves."""

from pathlib import Path
from typing import Any

import pytest

from .test_schematicexport import _backup, _load_schematic, _module, _schematic


def _row(value: str, *, excluded: bool = False) -> dict[str, object]:
    """Supply native Default provenance and an explicit fixture identity link."""
    return {
        "component_id": "footprint-R1",
        "schematic_path": "/root-R1/symbol-R1",
        "reference": "R1",
        "lcsc": value,
        "assignment_status": "valid" if value else "empty",
        "fields": {"LCSC": value},
        "exclude_from_bom": excluded,
    }


def _save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    original: str,
    expected: str,
    value: str = "C200",
    *,
    excluded: bool = False,
) -> Any:
    """Exercise parsing, decisions and atomic writing, then check exact file bytes."""
    path = tmp_path / "board.kicad_sch"
    path.write_bytes(original.encode("utf-8"))
    outcome = _load_schematic(
        tmp_path,
        monkeypatch,
        version,
        [path],
        [_row(value, excluded=excluded)],
    )
    assert outcome.saved == ("footprint-R1",)
    assert not outcome.diagnostics
    assert path.read_bytes() == expected.encode("utf-8")
    assert _backup(path, tmp_path).read_bytes() == original.encode("utf-8")
    target = _module.SchematicIndex.from_paths([str(path)]).resolve(
        "/root-R1/symbol-R1"
    )
    assert target is not None and target.lcsc == value
    assert target.in_bom is (not excluded)
    return target


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize("value", ["C200", ""], ids=["assignment", "clear"])
@pytest.mark.parametrize(
    "encoded_name,decoded_name",
    [
        ("JLCPCB\tPart Number", "JLCPCB\tPart Number"),
        (r"\x4cCSC", "LCSC"),
        (r"\114CSC", "LCSC"),
    ],
    ids=["literal-tab", "hex-escape", "octal-escape"],
)
def test_native_alias_names_are_reused_without_normalizing_their_spelling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    value: str,
    encoded_name: str,
    decoded_name: str,
) -> None:
    """A native escaped alias updates in place for assignments and proven clears."""
    original = _schematic(version, "yes", ("R1",), reference="R1").replace(
        '"LCSC" "OLD"', f'"{encoded_name}" "C100"'
    )
    expected = original.replace(
        f'"{encoded_name}" "C100"', f'"{encoded_name}" "{value}"'
    )

    target = _save(tmp_path, monkeypatch, version, original, expected, value)

    assert target.fields[decoded_name] == value
    assert sum(alias.name == decoded_name for alias in target.assignment.aliases) == 1
    path = tmp_path / "board.kicad_sch"
    _load_schematic(tmp_path, monkeypatch, version, [path], [_row(value)])
    assert path.read_bytes() == expected.encode("utf-8")
    # The repeat save changes nothing, so the first save's backup stays
    assert _backup(path, tmp_path).read_bytes() == original.encode("utf-8")


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_native_escaped_metadata_names_and_values_keep_their_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Byte escapes in metadata cannot abort export or become assignment aliases."""
    metadata = (
        '    (property "Manufacturer\\x20Notes" "C100")\n'
        '    (property "JLCPCB\\040Rotation" "90")\n'
        '    (property "Notes\\x20\\xc3\\xa9" "hex-encoded UTF-8")\n'
        '    (property "Notes\\040\\303\\251 Details" "octal-encoded UTF-8")\n'
        '    (property "Notes\tInternal" "keep # literal (parentheses)")\n'
    )
    original = _schematic(version, "yes", ("R1",), reference="R1").replace(
        '    (property "LCSC"', metadata + '    (property "LCSC"', 1
    )
    expected = original.replace('"LCSC" "OLD"', '"LCSC" "C200"')

    target = _save(tmp_path, monkeypatch, version, original, expected)

    assert dict(target.fields) == {
        "Reference": "R1",
        "Manufacturer Notes": "C100",
        "JLCPCB Rotation": "90",
        "Notes é": "hex-encoded UTF-8",
        "Notes é Details": "octal-encoded UTF-8",
        "Notes\tInternal": "keep # literal (parentheses)",
        "LCSC": "C200",
    }


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_comments_between_native_property_arguments_do_not_hide_existing_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Comment quotes and parentheses cannot split the alias from its value."""
    original = _schematic(version, "yes", ("R1",), reference="R1").replace(
        '"LCSC" "OLD"',
        '\n      # before the field name: "unclosed (\n'
        '      "JLCPCB Part Number"\n'
        '      # preserve "C100" here, with unmatched )))\n'
        '      "C100"',
    )
    expected = original.replace('      "C100"', '      "C200"')

    target = _save(tmp_path, monkeypatch, version, original, expected)

    assert target.fields["JLCPCB Part Number"] == "C200"
    assert "LCSC" not in target.fields


@pytest.mark.parametrize("excluded", [False, True], ids=["in-bom", "excluded"])
def test_private_metadata_survives_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, excluded: bool
) -> None:
    """Two library notes on one placed symbol must not block its public edits."""
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '    (property "LCSC"',
        '    (property private "KLC_S3.3" "Body outline")\n'
        '    (property private "KLC_S4.1" "Pin grid")\n'
        '    (property "LCSC"',
    )
    expected = original.replace('"LCSC" "OLD"', '"LCSC" "C200"')
    if excluded:
        expected = expected.replace("(in_bom yes)", "(in_bom no)")

    target = _save(tmp_path, monkeypatch, 10, original, expected, excluded=excluded)

    assert dict(target.fields) == {
        "Reference": "R1",
        "KLC_S3.3": "Body outline",
        "KLC_S4.1": "Pin grid",
        "LCSC": "C200",
    }
    assert target.private_fields == {"KLC_S3.3", "KLC_S4.1"}


def test_quoted_private_is_a_public_property_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The value of a public field named private can itself look like an alias."""
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '    (property "LCSC"',
        '    (property "private" "LCSC")\n    (property "LCSC"',
    )
    expected = original.replace('"LCSC" "OLD"', '"LCSC" "C200"')

    target = _save(tmp_path, monkeypatch, 10, original, expected)

    assert target.fields["private"] == "LCSC"
    assert not target.private_fields


@pytest.mark.parametrize("value", ["C200", ""], ids=["assign", "clear"])
def test_private_lcsc_does_not_interfere_with_a_public_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Only the public alias is eligible for PCB synchronization."""
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '(property "LCSC" "OLD"',
        '(property private "LCSC" "C300")\n    (property "JLCPCB Part Number" "C100"',
    )
    expected = original.replace('"C100"', f'"{value}"')

    target = _save(tmp_path, monkeypatch, 10, original, expected, value)

    assert [alias.name for alias in target.assignment.aliases] == ["JLCPCB Part Number"]
    assert target.private_fields == {"LCSC"}


@pytest.mark.parametrize("name", ["JLCPCB", "lcsc"])
def test_private_alias_with_a_different_name_allows_public_lcsc_insertion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Only an exact field name collision prevents adding the public field."""
    private = f'    (property private "{name}" "C100"'
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '    (property "LCSC" "OLD"', private
    )
    expected = original.replace(
        private,
        '    (property "LCSC" "C200"\n'
        "      (at 0 0 0)\n"
        "      (effects (font (size 1.27 1.27)) (hide yes))\n"
        "    )\n" + private,
    )

    target = _save(tmp_path, monkeypatch, 10, original, expected)

    assert target.private_fields == {name}
    assert target.fields[name] == "C100"
    assert [alias.name for alias in target.assignment.aliases] == ["LCSC"]


@pytest.mark.parametrize("status", ["valid", "empty", "missing"])
def test_private_lcsc_alone_only_blocks_insertion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """A private number cannot sync to the PCB or be cleared by a PCB edit."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '(property "LCSC" "OLD"', '(property private "LCSC" "C100"'
    )
    path.write_text(original, encoding="utf-8")
    row = _row("C200" if status == "valid" else "")
    if status == "missing":
        row.update(assignment_status="missing", fields={})

    outcome = _load_schematic(tmp_path, monkeypatch, 10, [path], [row])

    assert path.read_bytes() == original.encode("utf-8")
    assert not _backup(path, tmp_path).exists()
    assert not outcome.advisory
    if status == "valid":
        assert not outcome.saved
        assert outcome.skipped == ("footprint-R1",)
        assert not outcome.retirement_eligible
        assert any(
            "private LCSC" in line and "R1" in line for line in outcome.diagnostics
        )
    else:
        assert not outcome.diagnostics
        assert outcome.retirement_eligible
    target = _module.SchematicIndex.from_paths([str(path)]).resolve(
        "/root-R1/symbol-R1"
    )
    assert target.assignment.status == "missing"
    assert target.fields["LCSC"] == "C100"


def test_private_lcsc_conflict_can_be_resolved_with_an_unused_public_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopening after adding a public alias lets the pending assignment save."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '(property "LCSC" "OLD"',
        '(property private "LCSC" "C100")\n    (property private "JLCPCB" "C300"',
    )
    path.write_text(original, encoding="utf-8")
    blocked = _load_schematic(tmp_path, monkeypatch, 10, [path], [_row("C200")])
    assert blocked.skipped == ("footprint-R1",)
    assert path.read_text(encoding="utf-8") == original

    corrected = original.replace(
        '    (property private "LCSC"',
        '    (property "JLC" "")\n    (property private "LCSC"',
    )
    expected = corrected.replace('"JLC" ""', '"JLC" "C200"')
    target = _save(tmp_path, monkeypatch, 10, corrected, expected)
    assert target.private_fields == {"LCSC", "JLCPCB"}


@pytest.mark.parametrize(
    "property_text",
    [
        '(property private "LCSC")',
        '(property private "LCSC" "C100")',
        '(property private "Notes" "a") (property private "Notes" "b")',
    ],
    ids=["missing-value", "same-name-as-public", "duplicate-private"],
)
def test_ambiguous_private_properties_leave_sheet_and_backup_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, property_text: str
) -> None:
    """Invalid fields must still stop preparation before any replacement."""
    path = tmp_path / "board.kicad_sch"
    original = _schematic(10, "yes", ("R1",), reference="R1").replace(
        '    (property "LCSC"', f'    {property_text}\n    (property "LCSC"'
    )
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="property"):
        _load_schematic(tmp_path, monkeypatch, 10, [path], [_row("C200")])

    assert path.read_bytes() == original.encode("utf-8")
    assert not _backup(path, tmp_path).exists()


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize("separator", ["\u2028", "\x85", "\v"])
def test_unicode_separator_stays_inside_comment_while_real_bom_flag_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    separator: str,
) -> None:
    """Only physical line endings terminate native comments containing BOM text."""
    comment = f'    # retain {separator}(in_bom yes) and an "unclosed quote (((\n'
    original = _schematic(version, "yes", ("R1",), reference="R1").replace(
        "    (in_bom yes)", comment + "    (in_bom yes)", 1
    )
    expected = original.replace('"LCSC" "OLD"', '"LCSC" "C200"').replace(
        "    (in_bom yes)", "    (in_bom no)", 1
    )

    _save(tmp_path, monkeypatch, version, original, expected, excluded=True)


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
def test_escaped_placed_alias_does_not_change_library_or_named_variant_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """The same name and value in nested records cannot join a base-field update."""
    library = r"""  (lib_symbols
    (symbol "Device:R"
      (property "\x4cCSC" "C100")
      (symbol "R_1_1")
    )
  )"""
    instances = r"""    (instances
      (project "board"
        (path "/root-R1"
          (reference "R1")
          (unit 1)
          (variant (name "Alternate")
            (in_bom no)
            (field (name "\x4cCSC") (value "C100"))
          )
          (variant (name "Cleared")
            (field (name "\x4cCSC") (value ""))
          )
        )
      )
    )
"""
    original = (
        _schematic(version, "yes", ("R1",), reference="R1", instance_text=instances)
        .replace("  (lib_symbols)", library)
        .replace('"LCSC" "OLD"', r'"\x4cCSC" "C100"')
    )
    expected = original.replace(
        "\n" + r'    (property "\x4cCSC" "C100"',
        "\n" + r'    (property "\x4cCSC" "C200"',
    ).replace("    (in_bom yes)", "    (in_bom no)", 1)

    target = _save(tmp_path, monkeypatch, version, original, expected, excluded=True)

    assert target.fields["LCSC"] == "C200"
    assert library in expected and instances in expected


@pytest.mark.parametrize("version", [7, 8], ids=["kicad7", "kicad8+"])
@pytest.mark.parametrize(
    "damage", ["missing-close", "extra-close", "unterminated-quote"]
)
def test_malformed_schematic_preserves_original_and_existing_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    damage: str,
) -> None:
    """A malformed document fails preparation before replacing files or backups."""
    original = _schematic(version, "yes", ("R1",), reference="R1")
    if damage == "missing-close":
        original = original[:-2]
    elif damage == "extra-close":
        original += ")\n"
    else:
        original = original[:-2] + '  (text "unterminated)\n)\n'
    path = tmp_path / "board.kicad_sch"
    backup = _backup(path, tmp_path)
    backup.parent.mkdir(parents=True)
    original_bytes = original.encode("utf-8")
    previous_backup = b"previous schematic backup\r\n\x00\xff"
    path.write_bytes(original_bytes)
    backup.write_bytes(previous_backup)

    with pytest.raises(ValueError):
        _load_schematic(
            tmp_path,
            monkeypatch,
            version,
            [path],
            [_row("C200", excluded=True)],
        )

    assert path.read_bytes() == original_bytes
    assert backup.read_bytes() == previous_backup
    assert {item for item in tmp_path.rglob("*") if item.is_file()} == {path, backup}
