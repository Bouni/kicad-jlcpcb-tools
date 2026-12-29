"""Update placed-symbol assignment fields without rewriting other schematic data."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
import re
from typing import Optional

from .part_assignments import is_assignment_alias

_QUOTED = r'"(?:\\[^\r\n]|[^"\\\r\n])*"'
_SPACE = " \t\r\n\0"
_TOKEN = re.compile(
    rf'(?P<comment>(?:^|(?<=\r))[ \t\0]*\#[^\r\n]*)|{_QUOTED}|[()]|[^ \t\r\n\0()"]+',
    re.MULTILINE,
)
_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    '"': '"',
    "\\": "\\",
}
_ESCAPED = re.compile(rb'\\([abfnrtv"\\]|x[0-9a-fA-F]{0,2}|[0-7]{1,3})')


def _unquote(quoted: str) -> str:
    """Decode KiCad's byte escapes, retaining unknown escapes like DSNLEXER.

    Hex and octal escapes can encode individual bytes of one UTF-8 character.
    KiCad also permits literal tabs and does not interpret JSON's Unicode escapes.
    """

    def decode(match: re.Match[bytes]) -> bytes:
        value = match.group(1)
        if value.startswith(b"x"):
            return bytes([int(value[1:], 16)]) if len(value) > 1 else b"x"
        if value[:1] in b"01234567":
            return bytes([int(value, 8) % 256])
        return _ESCAPES[value.decode("ascii")].encode("utf-8")

    return _ESCAPED.sub(decode, quoted[1:-1].encode("utf-8")).decode("utf-8")


def _quote(value: str) -> str:
    """Escape the same four characters as KiCad's OUTPUTFORMATTER::Quotes."""
    return (
        '"'
        + value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        + '"'
    )


@dataclass(frozen=True)
class _Form:
    """A balanced S-expression's name and original character bounds."""

    name: str
    start: int
    end: int


@dataclass(frozen=True)
class _Atom:
    """A decoded argument together with its original token bounds."""

    text: str
    start: int
    end: int


@dataclass(frozen=True)
class _Property:
    """A schematic field with the source bounds needed for in-place edits."""

    form: _Form
    value: _Atom
    private: bool


def _forms(text: str, start: int, end: int) -> Iterator[_Form]:
    """Yield direct forms, ignoring parentheses inside escaped quoted strings."""
    depth = 0
    name = ""
    form_start = start
    position = start
    for token in _TOKEN.finditer(text, start, end):
        if text[position : token.start()].strip(_SPACE):
            raise ValueError("Unterminated quoted string in schematic")
        position = token.end()
        if token.group("comment") is not None:
            continue
        value = token.group()
        if value == "(":
            if depth == 0:
                form_start, name = token.start(), ""
            depth += 1
        elif value == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("Unbalanced schematic S-expression")
            if depth == 0:
                yield _Form(name, form_start, token.end())
        elif depth == 1 and not name:
            name = value
    if text[position:end].strip(_SPACE):
        raise ValueError("Unterminated quoted string in schematic")
    if depth:
        raise ValueError("Unbalanced schematic S-expression")


def _children(text: str, form: _Form) -> Iterator[_Form]:
    """Read only immediate child forms, keeping nested variant data separate."""
    return _forms(text, form.start + 1, form.end - 1)


def _arguments(text: str, form: _Form) -> list[_Atom]:
    """Read leading arguments through the same comment-aware token grammar."""
    arguments = []
    head = True
    for token in _TOKEN.finditer(text, form.start + 1, form.end - 1):
        if token.group("comment") is not None:
            continue
        if head:
            head = False
            continue
        value = token.group()
        if value in {"(", ")"}:
            break
        arguments.append(
            _Atom(
                _unquote(value) if value.startswith('"') else value,
                token.start(),
                token.end(),
            )
        )
    return arguments


def _properties(text: str, forms: Iterable[_Form]) -> dict[str, _Property]:
    """Decode direct schematic properties as KiCad's parseSchField does."""
    properties: dict[str, _Property] = {}
    for form in forms:
        if form.name != "property":
            continue
        args = _arguments(text, form)
        # Only the bare keyword is a modifier. A quoted "private" is a name.
        private = bool(args) and text[args[0].start : args[0].end] == "private"
        if private:
            args = args[1:]
        if len(args) != 2 or not args[0].text:
            raise ValueError("Expected a schematic property name and value")
        name, value = args
        if name.text in properties:
            raise ValueError(f"Duplicate schematic property '{name.text}'")
        properties[name.text] = _Property(form, value, private)
    return properties


def _insertion_layout(text: str, position: int) -> tuple[str, str]:
    """Use the anchor's line ending and indentation without normalizing source text."""
    previous = max(text.rfind("\n", 0, position), text.rfind("\r", 0, position))
    if previous >= 0:
        start = previous
        if text[previous] == "\n" and previous and text[previous - 1] == "\r":
            start -= 1
        newline = text[start : previous + 1]
    else:
        following = re.search(r"\r\n|\r|\n", text[position:])
        newline = following.group() if following else "\n"
    prefix = text[previous + 1 : position]
    indent = prefix if not prefix.strip() else "    "
    return newline, indent


def _new_field(text: str, reference: _Form, value: str, version7: bool) -> str:
    """Place a hidden canonical field beside the Reference when no alias exists."""
    newline, indent = _insertion_layout(text, reference.start)
    location = next(
        (
            text[form.start : form.end]
            for form in _children(text, reference)
            if form.name == "at"
        ),
        "(at 0 0 0)",
    )
    encoded = _quote(value)
    if version7:
        return (
            f'{newline}{indent}(property "LCSC" {encoded} {location}{newline}'
            f"{indent}  (effects (font (size 1.27 1.27)) hide){newline}{indent})"
        )
    return (
        f'{newline}{indent}(property "LCSC" {encoded}{newline}{indent}  {location}{newline}'
        f"{indent}  (effects (font (size 1.27 1.27)) (hide yes)){newline}{indent})"
    )


def update_symbol_fields(
    text: str,
    assignments: Mapping[str, str],
    bom_states: Mapping[str, bool],
    *,
    version7: bool,
    pos_states: Optional[Mapping[str, bool]] = None,  # noqa: UP045
) -> str:
    """Apply prevalidated UUID-targeted base fields, retaining all other bytes.

    The hierarchy index authenticates UUIDs and instance consensus before this
    renderer receives a decision. Neither references nor stale instance tables
    participate in selecting the placed symbol.
    """
    edits: list[tuple[int, int, str]] = []
    roots = tuple(_forms(text, 0, len(text)))
    if len(roots) != 1 or roots[0].name != "kicad_sch":
        raise ValueError("Expected one complete kicad_sch document")
    for symbol in _children(text, roots[0]):
        if symbol.name != "symbol":
            continue
        children = list(_children(text, symbol))
        if not any(form.name in {"lib_id", "lib_name"} for form in children):
            continue
        uuids = [
            args[0].text
            for form in children
            if form.name == "uuid" and (args := _arguments(text, form))
        ]
        if len(uuids) != 1:
            continue
        symbol_uuid = uuids[0]
        if symbol_uuid in assignments:
            properties = _properties(text, children)
            value = assignments[symbol_uuid]
            aliases = [
                prop.value
                for name, prop in properties.items()
                if not prop.private and is_assignment_alias(name)
            ]
            if aliases:
                encoded = _quote(value)
                edits.extend((alias.start, alias.end, encoded) for alias in aliases)
            elif value:
                if "LCSC" in properties:
                    raise ValueError(
                        f"Symbol {symbol_uuid} has a private LCSC property"
                    )
                if "Reference" not in properties:
                    raise ValueError(f"Symbol {symbol_uuid} has no Reference property")
                reference = properties["Reference"].form
                edits.append(
                    (
                        reference.end,
                        reference.end,
                        _new_field(text, reference, value, version7),
                    )
                )
        for name, label, exclusions in (
            ("in_bom", "BOM", bom_states),
            ("in_pos_files", "POS", pos_states),
        ):
            if exclusions is None or symbol_uuid not in exclusions:
                continue
            desired = "no" if exclusions[symbol_uuid] else "yes"
            states = [form for form in children if form.name == name]
            if len(states) > 1:
                raise ValueError(f"Duplicate {label} state on symbol {symbol_uuid}")
            if states:
                # Read every raw token. _arguments decodes quoted values and
                # stops at a child, neither of which a KiCad flag permits.
                form = states[0]
                tokens = [
                    token
                    for token in _TOKEN.finditer(text, form.start + 1, form.end - 1)
                    if token.group("comment") is None
                ]
                if len(tokens) != 2 or tokens[1].group() not in {"yes", "no"}:
                    raise ValueError(f"Invalid {label} state on symbol {symbol_uuid}")
                edits.append((tokens[1].start(), tokens[1].end(), desired))
            else:
                newline, indent = _insertion_layout(text, children[0].start)
                edits.append(
                    (
                        children[0].end,
                        children[0].end,
                        f"{newline}{indent}({name} {desired})",
                    )
                )
    pieces = []
    offset = 0
    for start, end, replacement in sorted(edits):
        pieces.extend((text[offset:start], replacement))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces)
