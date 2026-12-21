"""Turn the board's net classes and coupled nets into matching metadata.

The backend reads both from KiCad. This checks that every routed net was read
and digests the classes, so that an approval notices when a class changes.
Class and pairing diagnostics remain independent so single-ended matching can
ignore unavailable differential-pair metadata.
"""

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..kicad_backend.records import CoupledNets, NetClassFacts, NetClassSettings


@dataclass(frozen=True)
class NetClassContext:
    """The classes to choose from, each net's own, and a digest of their settings."""

    classes: tuple[str, ...] = ()
    memberships: tuple[tuple[str, tuple[str, ...]], ...] = ()
    digest: str = ""
    error: str = ""


@dataclass(frozen=True)
class PairingContext:
    """Contain canonical unordered pairs."""

    pairs: tuple[tuple[str, str], ...] = ()
    error: str = ""


def _record(settings: "NetClassSettings") -> tuple[Any, ...]:
    """Return a class's settings as the digest has always listed them."""
    return settings.priority, settings.constraints, settings.tuning_profile


def netclass_context(
    facts: "NetClassFacts", routed_nets: Iterable[str] = ()
) -> NetClassContext:
    """Return complete class metadata or a diagnostic, preserving legacy mode."""
    error = facts.error
    memberships = {item.net: item.classes for item in facts.memberships}
    if not error:
        unknown = next(
            (net for net in routed_nets if net and net not in memberships), ""
        )
        if unknown:
            error = f"KiCad cannot resolve the routed net '{unknown}'."
    if error:
        return NetClassContext(
            error=f"Cannot read native net-class matching metadata: {error}"
        )
    definitions = {name: _record(settings) for name, settings in facts.definitions}
    classes = tuple(
        sorted({*definitions, *(n for m in memberships.values() for n in m)})
    )
    records = tuple(sorted(memberships.items()))
    payload = {
        "version": 1,
        "classes": classes,
        "memberships": records,
        "definitions": definitions,
        "effective_definitions": {
            item.net: _record(item.settings) for item in facts.memberships
        },
    }
    digest = hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
    ).hexdigest()
    return NetClassContext(classes, records, digest)


def pairing_context(
    facts: "CoupledNets", routed_nets: Iterable[str] = ()
) -> PairingContext:
    """Return complete native pairs or an error that single-ended mode can ignore."""
    error = facts.error
    if not error:
        nets = set(facts.nets)
        unknown = next((net for net in routed_nets if net and net not in nets), "")
        if unknown:
            error = f"KiCad cannot identify the routed net '{unknown}' for pairing."
    if error:
        return PairingContext(
            error=f"Cannot read KiCad differential-pair metadata: {error}"
        )
    return PairingContext(facts.pairs)
