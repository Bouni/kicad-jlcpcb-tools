"""Footprint fields that name a part number, recognised by their names.

Symbol libraries, EasyEDA imports and company templates each name these fields
their own way; these are the names that count.
"""

import re

MPN_FIELD_NAMES = (
    "MPN",
    "Manufacturer Part",
    "Manufacturer_Part_Number",
    "Manufacturer Part Number",
    "MFR.Part",
    "MFR_Part_Number",
)
_MPN_KEYS = frozenset(name.casefold() for name in MPN_FIELD_NAMES)
_PART_NUMBER_KEYS = frozenset(("partnumber", "partno", "pn"))


def is_mpn_field(name: str) -> bool:
    """Whether a field holds a manufacturer part number, by its name.

    Only the listed spellings count, ignoring case: an MPN field is written
    by tools that use one of them exactly.
    """
    return name.casefold() in _MPN_KEYS


def is_part_number_field(name: str) -> bool:
    """Whether a field is a PART NUMBER field, by its name.

    ``PART NUMBER``, ``Part No.`` and ``P/N`` all count: case and everything
    but letters and digits are ignored. Such a field often holds a company's
    own number rather than a catalog one, so it is not an MPN field.
    """
    return re.sub(r"[^a-z0-9]", "", name.casefold()) in _PART_NUMBER_KEYS


def mentions_part_number(name: str) -> bool:
    """Whether a field's name mentions a part number, whoever's number it is.

    ``Mouser Part Number``, ``Mfr. Part #``, ``Digi-Key PN`` and ``MPN 1``
    all do. It is a guess, good enough to warn by and not to order by.
    """
    words = re.sub(r"[^a-z0-9#]+", " ", name.casefold())
    return bool(re.search(r"\bmpn|\bp ?n\b|part ?(#|n(o|r|um|umber)?\b)", words))
