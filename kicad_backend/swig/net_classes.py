"""Read net classes and differential pairs from a live board into records.

KiCad resolves each net's classes, from its labels, patterns and the inherited
Default, and says which nets are a differential pair, so neither rule is
repeated here. Asking may fill KiCad's own cache of resolved classes; nothing
else on the board changes, and no record holds a SWIG object.

The two reads fail apart: matching single-ended tracks needs no pairs. A read
that fails returns a record that says why.
"""

from typing import Any, Optional

from ..guards import Check, each, unguarded
from ..records import CoupledNets, NetClassFacts, NetClassMembership, NetClassSettings

_PCB_PARAMETERS = (
    "Clearance",
    "TrackWidth",
    "ViaDiameter",
    "ViaDrill",
    "uViaDiameter",
    "uViaDrill",
    "DiffPairWidth",
    "DiffPairGap",
    "DiffPairViaGap",
)
_MAX_NAME_CANDIDATES = 4096


class _UnreadableNets(RuntimeError):
    """KiCad gave nothing, or something inconsistent, for a net class or pair."""


def _call(value: Any, name: str, *arguments: Any) -> Any:
    """Require a documented native getter rather than inventing a fallback."""
    getter = getattr(value, name, None)
    if not callable(getter):
        raise _UnreadableNets(f"KiCad does not expose {name} for net classes.")
    return getter(*arguments)


def _nets_by_name(board: Any, check: Check) -> Any:
    """Return a board's nets by name, in the two steps GetNetsByName takes at once."""
    return check(_call(check(_call(board, "GetNetInfo")), "NetsByName"))


def _name(value: Any, label: str, allow_empty: bool = False) -> str:
    """Reject opaque pointer strings and malformed names; preserve exact spelling."""
    if not isinstance(value, str) or "\x00" in value or (not value and not allow_empty):
        raise _UnreadableNets(f"KiCad returned an invalid {label}.")
    return value


def _integer(value: Any, label: str) -> int:
    """Native integer quantities must not become strings or truncated floats."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _UnreadableNets(f"KiCad returned an invalid {label}.")
    return value


def _settings(native: Any) -> NetClassSettings:
    """Read what a class sets on the board, and what it leaves unset."""
    values = []
    for parameter in _PCB_PARAMETERS:
        present = _call(native, "Has" + parameter)
        # KiCad 10's header declares HasViaDrill as int, unlike the other
        # optional-presence predicates. SWIG faithfully exposes its 0/1 result.
        if parameter == "ViaDrill" and type(present) is int and present in (0, 1):
            present = bool(present)
        if not isinstance(present, bool):
            raise _UnreadableNets(f"KiCad returned invalid {parameter} presence.")
        value = (
            _integer(_call(native, "Get" + parameter), parameter) if present else None
        )
        values.append((parameter, value))
    profile_getter = getattr(native, "GetTuningProfile", None)
    profile = (
        _name(profile_getter(), "tuning-profile name", allow_empty=True)
        if callable(profile_getter)
        else None
    )
    return NetClassSettings(
        _integer(_call(native, "GetPriority"), "net-class priority"),
        tuple(values),
        profile,
    )


def _map_values(value: Any, label: str) -> tuple[Any, ...]:
    """Read typed values, avoiding SWIG's opaque nested wxString map keys.

    Installed KiCad 10's ``map.items()`` creates owned opaque wxString key
    wrappers. Its value iterator returns typed NETCLASS/NETINFO_ITEM objects;
    their direct name getters have the correct Unicode typemap.
    """
    values = getattr(value, "values", None)
    if not callable(values):
        raise _UnreadableNets(f"KiCad cannot enumerate {label}.")
    return tuple(values())


def _opaque_constituent_names(native: Any) -> tuple[str, ...]:
    """Verify exact names natively when SWIG exposes an opaque vector.

    KiCad 10.0.6 NETCLASS::GetName joins constituent names with commas, while
    ContainsNetclassWithName checks each constituent with wxString::Matches.
    Generate every contiguous comma-delimited span, then ask the native
    predicate whether that exact span is a constituent. Merely appearing in
    the composite string never establishes membership. This also distinguishes
    a literal class named ``USB,RF`` from separate USB and RF classes.

    wxString's predicate gives '*' and '?' wildcard semantics, so those names
    cannot safely use this fallback. No pointer casts or ownership changes are
    made to access an unwrapped std::vector.
    """
    combined = _name(_call(native, "GetName"), "effective net-class name")
    if "*" in combined or "?" in combined:
        raise _UnreadableNets(
            "This KiCad Python API cannot resolve literal '*' or '?' in an "
            "assigned net-class name safely. Use manual layer/width matching "
            "or rename that net class."
        )
    pieces = combined.split(",")
    if len(pieces) * (len(pieces) + 1) // 2 > _MAX_NAME_CANDIDATES:
        raise _UnreadableNets(
            "The effective net-class name is too complex for this KiCad Python API."
        )
    candidates = {
        ",".join(pieces[start:end])
        for start in range(len(pieces))
        for end in range(start + 1, len(pieces) + 1)
        if ",".join(pieces[start:end])
    }
    names = []
    for candidate in sorted(candidates):
        accepted = _call(native, "ContainsNetclassWithName", candidate)
        if not isinstance(accepted, bool):
            raise _UnreadableNets("KiCad returned an invalid class membership.")
        if accepted:
            names.append(candidate)
    if not names:
        raise _UnreadableNets("KiCad returned no effective net-class constituents.")
    return tuple(names)


def _constituents(native: Any) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Prefer exact typed constituents, falling back only for opaque vectors."""
    result = _call(native, "GetConstituentNetclasses")
    try:
        values = tuple(result)
    except TypeError:
        return _opaque_constituent_names(native), ()
    names = tuple(_name(_call(value, "GetName"), "net-class name") for value in values)
    if not names or len(names) != len(set(names)):
        raise _UnreadableNets("KiCad returned invalid net-class constituents.")
    return tuple(sorted(names)), values


def _read_net_classes(board: Any, check: Check) -> NetClassFacts:
    """Resolve every named board net, retaining configured unrouted classes."""
    check()
    design_settings = check(_call(board, "GetDesignSettings"))
    # These are a shared pointer, as is each net class they give, so they are
    # still there once the board is gone.
    settings = getattr(design_settings, "m_NetSettings", None)
    configured_classes = _map_values(
        _call(settings, "GetNetclasses"), "configured net classes"
    )
    default = _call(settings, "GetDefaultNetclass")
    default_name = _name(_call(default, "GetName"), "default net-class name")
    if default_name != "Default":
        raise _UnreadableNets("KiCad returned an invalid Default net class.")
    definitions = {default_name: _settings(default)}
    for native in configured_classes:
        name = _name(_call(native, "GetName"), "configured net-class name")
        definition = _settings(native)
        if name in definitions:
            raise _UnreadableNets("KiCad returned duplicate configured net classes.")
        definitions[name] = definition

    memberships: dict[str, NetClassMembership] = {}
    net_codes: set[int] = set()
    check()
    native_nets = _nets_by_name(board, check)
    for net in each(_map_values(native_nets, "board nets"), check):
        name = _name(check(_call(net, "GetNetname")), "net name", allow_empty=True)
        code = _integer(check(_call(net, "GetNetCode")), "net code")
        if not name or code == 0:
            continue
        if name in memberships or code in net_codes or code < 0:
            raise _UnreadableNets("KiCad returned duplicate or invalid board nets.")
        net_codes.add(code)
        native = _call(settings, "GetEffectiveNetClass", name)
        names, constituents = _constituents(native)
        memberships[name] = NetClassMembership(name, names, _settings(native))
        for constituent in constituents:
            class_name = _name(_call(constituent, "GetName"), "net-class name")
            definition = _settings(constituent)
            if definitions.setdefault(class_name, definition) != definition:
                raise _UnreadableNets("KiCad returned conflicting net-class settings.")
    return NetClassFacts(tuple(definitions.items()), tuple(memberships.values()))


def read_net_classes(board: Any, check: Check = unguarded) -> NetClassFacts:
    """Read the board's net classes and which of them each named net has."""
    try:
        return _read_net_classes(board, check)
    except Exception as error:
        check()  # A board that is gone can answer with an error too.
        return NetClassFacts(error=str(error) or repr(error))


def _pair_getter(value: Any, method: str) -> Any:
    """Require a typed native accessor; never reinterpret an opaque pointer."""
    getter = getattr(value, method, None)
    if not callable(getter):
        raise _UnreadableNets(f"KiCad cannot expose {method} for differential pairs.")
    return getter


def _pair_identity(native: Any, check: Check) -> tuple[str, int]:
    """Copy the native net identity and reject malformed or unassigned partners."""
    name = _name(
        check(_pair_getter(native, "GetNetname")()),
        "differential-pair net name",
        allow_empty=True,
    )
    code = check(_pair_getter(native, "GetNetCode")())
    if isinstance(code, bool) or not isinstance(code, int) or code < 0:
        raise _UnreadableNets("KiCad returned an invalid differential-pair net code.")
    if bool(name) != (code > 0):
        raise _UnreadableNets(
            "KiCad returned inconsistent differential-pair net identity."
        )
    return name, code


def _read_coupled_nets(board: Any, check: Check) -> CoupledNets:
    """Resolve known nets once each, then verify that pairing is reciprocal."""
    coupled_net = getattr(board, "DpCoupledNet", None)
    if not callable(coupled_net):
        raise _UnreadableNets(
            "KiCad does not expose native differential-pair recognition (DpCoupledNet)."
        )
    check()
    native_map = _nets_by_name(board, check)
    # Installed SWIG map.items() produces opaque owned wxString keys; values()
    # exposes typed NETINFO_ITEM wrappers whose direct getters return strings.
    native_values = tuple(_pair_getter(native_map, "values")())
    nets = {}
    codes = {}
    seen_names: set[str] = set()
    seen_codes: set[int] = set()
    for native in each(native_values, check):
        name, code = _pair_identity(native, check)
        if name in seen_names or code in seen_codes:
            raise _UnreadableNets(
                "KiCad returned duplicate differential-pair net identities."
            )
        seen_names.add(name)
        seen_codes.add(code)
        if not name:
            continue
        nets[name] = native
        codes[name] = code
    partners: dict[str, Optional[str]] = {}
    for name, native in each(nets.items(), check):
        # The installed borrowed NETINFO_ITEM result is Python None for null.
        # No ownership promotion, mutation or secondary local suffix rule.
        mate = check(coupled_net(native))
        if mate is None:
            partners[name] = None
            continue
        mate_name, mate_code = _pair_identity(mate, check)
        if not mate_name or mate_name not in codes or codes[mate_name] != mate_code:
            raise _UnreadableNets(
                f"KiCad returned an unknown partner for net '{name}'."
            )
        if mate_name == name:
            raise _UnreadableNets(f"KiCad paired net '{name}' with itself.")
        partners[name] = mate_name

    pairs = set()
    for name, mate_name in partners.items():
        if mate_name is None:
            continue
        if partners.get(mate_name) != name:
            raise _UnreadableNets(
                f"KiCad's differential-pair mapping for '{name}' and '{mate_name}' is not reciprocal."
            )
        pairs.add((min(name, mate_name), max(name, mate_name)))
    return CoupledNets(tuple(nets), tuple(sorted(pairs)))


def read_coupled_nets(board: Any, check: Check = unguarded) -> CoupledNets:
    """Read which named nets KiCad pairs as differential."""
    try:
        return _read_coupled_nets(board, check)
    except Exception as error:
        check()
        return CoupledNets(error=str(error) or repr(error))
