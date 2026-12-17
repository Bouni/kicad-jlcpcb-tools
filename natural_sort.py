"""Order text the way the views and the parts store sort it, without wx.

The application layer orders parts by reference with it too.
"""

import re


def natural_sort_key(value: str) -> list:
    """Return case-insensitive text and numeric chunks for natural sorting."""
    return [
        int(text) if text.isdigit() else text.lower()
        for text in re.split("([0-9]+)", value)
    ]


def natural_sort_collation(a, b):
    """Natural sort collation for use in sqlite.

    It orders text as the views' natural sort does, so text that differs only
    in case compares equal.  SQLite needs a consistent comparison: when a
    sorts before b, b must sort after a.
    """
    key_a, key_b = natural_sort_key(a), natural_sort_key(b)
    return (key_a > key_b) - (key_a < key_b)
