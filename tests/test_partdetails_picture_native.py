"""Real Part Details skips corrupt image streams and scales valid ones."""

import base64
import io
from typing import Any
from unittest.mock import patch

import pytest

from .native_window_support import window_ui

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx

# Minimal valid 1x1 RGBA PNG.
_VALID_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
)


def test_corrupt_image_keeps_placeholder_and_valid_image_scales(
    window_ui: Any,
) -> None:
    """Truncated PNG bytes do not fail wx.Image.Scale; valid PNG bytes render."""

    def check(ui: Any) -> None:
        dialog_class = ui.selector_module.PartDetailsDialog
        with patch.object(dialog_class, "_fetch_part_data", lambda _self: None):
            dialog = dialog_class(ui.dialog, "C25804")
        try:
            dialog._apply_part_data(
                {"success": True, "data": {"data": {"componentCode": "C25804"}}},
                io.BytesIO(b"\x89PNG\r\n\x1a\ntruncated"),
            )
            assert dialog.image.GetBitmap().IsOk()

            dialog._apply_part_data(
                {"success": True, "data": {"data": {"componentCode": "C25804"}}},
                io.BytesIO(_VALID_PNG),
            )
            bitmap = dialog.image.GetBitmap()
            expected = max(1, int(200 * dialog.scale_factor))
            assert bitmap.IsOk()
            assert (bitmap.GetWidth(), bitmap.GetHeight()) == (expected, expected)
        finally:
            dialog.Destroy()

    window_ui.run(check)
