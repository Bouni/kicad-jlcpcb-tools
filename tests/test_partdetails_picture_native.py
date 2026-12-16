"""Real Part Details shows records immediately and guards image decoding."""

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


def test_record_renders_before_picture_and_guards_corrupt_streams(
    window_ui: Any,
) -> None:
    """Record fields appear before image arrival; corrupt images leave placeholder intact."""

    def check(ui: Any) -> None:
        dialog_class = ui.selector_module.PartDetailsDialog
        with patch.object(dialog_class, "_fetch_part_data", lambda _self: None):
            dialog = dialog_class(ui.dialog, "C25804")
        try:
            dialog._apply_part_data(
                {"success": True, "data": {"data": {"componentCode": "C25804"}}}
            )
            assert dialog.data_list.GetItemCount() == 1
            assert dialog.data_list.GetTextValue(0, 1) == "C25804"
            assert dialog.image.GetBitmap().IsOk()

            dialog._apply_part_image(io.BytesIO(b"\x89PNG\r\n\x1a\ntruncated"))
            assert dialog.image.GetBitmap().IsOk()

            dialog._apply_part_image(io.BytesIO(_VALID_PNG))
            bitmap = dialog.image.GetBitmap()
            expected = max(1, int(200 * dialog.scale_factor))
            assert bitmap.IsOk()
            assert (bitmap.GetWidth(), bitmap.GetHeight()) == (expected, expected)
        finally:
            dialog.Destroy()

        # Queued image updates after destruction must be ignored safely.
        dialog._apply_part_image(io.BytesIO(_VALID_PNG))

    window_ui.run(check)
