"""Persist window sizes and data-view column widths in the existing window settings."""

from __future__ import annotations

from typing import TypeVar

import wx
import wx.dataview as dv

from .helpers import HighResWxSize

Size = TypeVar("Size", int, "wx.Size")


def to_dip(window: wx.Window, size: Size) -> Size:
    """Convert a size to logical pixels when supported by this wx version."""
    return window.ToDIP(size) if hasattr(window, "ToDIP") else size


def restore_size(
    window: wx.TopLevelWindow,
    size: object,
    default: tuple[int, int],
    smallest: tuple[int, int],
) -> list[int]:
    """Give a window its saved logical size within its parent's screen, and return it.

    A size that is not one, or that no screen bounds, does not reach wx: the window
    gets ``default`` then.
    """
    available = HighResWxSize(window, wx.Size(*default))
    display = wx.Display.GetFromWindow(window.GetParent())
    if display == wx.NOT_FOUND and wx.Display.GetCount():
        display = 0
    work_area = (
        wx.Size(0, 0)
        if display == wx.NOT_FOUND
        else wx.Display(display).GetClientArea().GetSize()
    )
    if all(value > 0 for value in work_area):
        available = work_area
    else:
        size = None
    if not (
        isinstance(size, list)
        and len(size) == 2
        and all(type(value) is int and value > 0 for value in size)
    ):
        size = default
    maximum = [max(1, value) for value in to_dip(window, available)]
    minimum = [min(value, limit) for value, limit in zip(smallest, maximum)]
    size = [
        min(max(value, floor), limit)
        for value, floor, limit in zip(size, minimum, maximum)
    ]
    pixel_sizes = []
    for logical_size in (minimum, size):
        pixels = HighResWxSize(window, wx.Size(*logical_size))
        # Fractional DPI conversion can round past the available work area.
        pixel_sizes.append(
            wx.Size(min(pixels[0], available[0]), min(pixels[1], available[1]))
        )
    window.SetSizeHints(pixel_sizes[0], wx.DefaultSize)
    window.SetSize(pixel_sizes[1])
    return size


def get_column_widths(
    control: dv.DataViewCtrl, column_keys: dict[int, str]
) -> dict[str, int]:
    """Return logical widths by stable key for explicitly persisted columns.

    The last column must be an unpersisted spacer to absorb automatic stretching.
    """
    return {
        column_keys[column.GetModelColumn()]: to_dip(control, column.GetWidth())
        for column in control.GetColumns()
        if column.GetModelColumn() in column_keys
    }


def restore_column_widths(
    control: dv.DataViewCtrl, widths: object, column_keys: dict[int, str]
) -> None:
    """Restore widths after layout, bounded by the control's usable width."""
    if not isinstance(widths, dict):
        return
    client_width = control.GetClientSize().GetWidth()
    if client_width <= 0:
        return
    maximum = max(1, to_dip(control, client_width))
    for column in control.GetColumns():
        if column.GetModelColumn() not in column_keys:
            continue
        width = widths.get(column_keys[column.GetModelColumn()])
        if type(width) is int and width > 0:
            # Bound Python integers before converting them through native wx APIs.
            width = HighResWxSize(control, min(width, maximum))
            column.SetWidth(min(width, client_width))
