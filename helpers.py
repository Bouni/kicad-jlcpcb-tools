"""Contains helper function used all over the plugin."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Optional

import wx  # pylint: disable=import-error
import wx.dataview  # pylint: disable=import-error

PLUGIN_PATH = Path(__file__).resolve().parent


def getWxWidgetsVersion():
    """Get wx widgets version."""
    v = re.search(r"wxWidgets\s([\d\.]+)", wx.version())
    v = int(v.group(1).replace(".", ""))
    return v


def getVersion():
    """READ Version from file."""
    if not os.path.isfile(os.path.join(PLUGIN_PATH, "VERSION")):
        return "unknown"
    with open(os.path.join(PLUGIN_PATH, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def GetOS():
    """Get String with OS type."""
    return wx.PlatformInformation.Get().GetOperatingSystemIdName()


def GetScaleFactor(window):
    """Workaround if wxWidgets Version does not support GetDPIScaleFactor, for Mac OS always return 1.0."""
    if "Apple Mac OS" in GetOS():
        return 1.0
    if hasattr(window, "GetDPIScaleFactor"):
        return window.GetDPIScaleFactor()
    return 1.0


def HighResWxSize(window, size):
    """Workaround if wxWidgets Version does not support FromDIP."""
    if hasattr(window, "FromDIP"):
        return window.FromDIP(size)
    return size


def apply_side_cell_style(side: str, attr: wx.dataview.DataViewItemAttr) -> bool:
    """Apply the shared TOP/BOT text color and weight to a Side cell."""
    side_colours = {
        "TOP": wx.Colour(200, 52, 52),
        "BOT": wx.Colour(77, 127, 196),
    }
    colour = side_colours.get(side)
    if colour is None:
        return False
    attr.SetColour(colour)
    if hasattr(attr, "SetBold"):
        attr.SetBold(True)
    return True


def warning_colour() -> wx.Colour:
    """Return the amber that marks a warning in text, chosen for the theme.

    A light amber reads on a dark window background and a dark one on a
    light background.
    """
    if _on_dark():
        return wx.Colour(255, 211, 102)
    return wx.Colour(128, 52, 0)


def _on_dark() -> bool:
    """Return whether text is shown on a dark window background."""
    background = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
    return background.GetLuminance() < 0.5


# The colours of the footprint check's signs, on a dark and on a light background.
_SIGN_COLOURS = {
    "bad": ((255, 128, 128), (176, 0, 0)),
    "muted": ((176, 176, 176), (102, 102, 102)),
    "good": ((96, 200, 120), (0, 112, 48)),
    "chosen": ((124, 176, 255), (0, 82, 204)),
}


def sign_colour(tone: str) -> Optional[wx.Colour]:  # noqa: UP045
    """Return the colour of a footprint check's sign, None for one without."""
    if tone == "warning":
        return warning_colour()
    if tone not in _SIGN_COLOURS:
        return None
    dark, light = _SIGN_COLOURS[tone]
    return wx.Colour(*(dark if _on_dark() else light))


def apply_sign_style(tone: str, attr: wx.dataview.DataViewItemAttr) -> bool:
    """Colour the sign the footprint check gives a part; return whether it has a colour."""
    colour = sign_colour(tone)
    if colour is None:
        return False
    attr.SetColour(colour)
    attr.SetBold(True)
    return True


def loadBitmapScaled(filename, scale=1.0, static=False):
    """Load a scaled bitmap, handle differences between Kicad versions."""
    if filename:
        path = os.path.join(PLUGIN_PATH, "icons", filename)
        bmp = wx.Bitmap(path)
        w, h = bmp.GetSize()
        img = bmp.ConvertToImage()
        if hasattr(wx.SystemSettings, "GetAppearance") and hasattr(
            wx.SystemSettings.GetAppearance, "IsUsingDarkBackground"
        ):
            if wx.SystemSettings.GetAppearance().IsUsingDarkBackground():
                img.Replace(0, 0, 0, 255, 255, 255)
            bmp = wx.Bitmap(img.Scale(int(w * scale), int(h * scale)))
    else:
        bmp = wx.Bitmap()
    if getWxWidgetsVersion() > 315 and not static:
        return wx.BitmapBundle(bmp)
    return bmp


def loadIconScaled(filename, scale=1.0):
    """Load a scaled icon, handle differences between Kicad versions."""
    bmp = loadBitmapScaled(filename, scale=scale, static=False)
    if getWxWidgetsVersion() > 315:
        return bmp
    return wx.Icon(bmp)
