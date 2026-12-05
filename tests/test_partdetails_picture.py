"""Part Details falls back across picture sources and guards wx.Image decoding."""

import io
from typing import Any, Optional
from unittest.mock import Mock

import pytest

from .wx_harness import load, mainwindow_stubs, wx_stubs

_PACKAGE = "partdetails_picture_tests"
_stubs = mainwindow_stubs(
    _PACKAGE,
    wx=wx_stubs(
        Dialog=type("Dialog", (), {"__init__": lambda self, *args, **kwargs: None}),
        CallAfter=lambda func, *args, **kwargs: func(*args, **kwargs),
    ),
)
partdetails = load(_PACKAGE, "partdetails", _stubs)
PartDetailsDialog = partdetails.PartDetailsDialog

THUMB = "https://assets.lcsc.com/images/lcsc/96x96/2023/part.jpg"
FULL = "https://assets.lcsc.com/images/lcsc/900x900/2023/part.jpg"
PLAIN = "https://assets.lcsc.com/images/lcsc/full/2023/part.jpg"
JLC_IMAGE = (
    "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/8579706381320323072"
)
PAGE = "https://www.lcsc.com/product-detail/C25804.html"


def _record(**data: Any) -> dict[str, Any]:
    """Return a successful part fetch carrying ``data``."""
    return {"success": True, "data": {"data": data}}


def _dialog() -> Any:
    """Return a Part Details dialog double with recording controls."""
    dialog = object.__new__(PartDetailsDialog)
    dialog.part = "C25804"
    dialog.scale_factor = 1.5
    dialog.logger = Mock()
    dialog.data_list = Mock()
    dialog.image = Mock()
    dialog.openpdf_button = Mock()
    dialog.openpage_button = Mock()
    dialog.savepdf_button = Mock()
    dialog.lcsc_api = Mock()
    return dialog


class _LogNull:
    """Stand in for wx.LogNull, recording whether wx's log is silenced."""

    active = False

    def __enter__(self) -> "_LogNull":
        type(self).active = True
        return self

    def __exit__(self, *_exc: object) -> bool:
        type(self).active = False
        return False


def test_fetch_tries_900x900_first_and_stops_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A working 900x900 URL returns immediately without trying fallbacks."""
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\nok")
    dialog = _dialog()
    dialog.lcsc_api.get_part_data.return_value = _record(
        minImage=THUMB, productBigImageAccessId="8579706381320323072"
    )
    dialog.lcsc_api.download_bitmap.return_value = stream
    applied: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda _fn, result, image_bytes: applied.append((result, image_bytes)),
        raising=False,
    )

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(FULL)
    assert applied[0][1] is stream
    dialog.logger.warning.assert_not_called()


def test_fetch_falls_back_to_jlc_file_service_then_thumbnail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed 900x900 tries JLCPCB's big image, then falls back to the 96x96 URL."""
    jlc_stream = io.BytesIO(b"\x89PNG\r\n\x1a\njlc")
    thumb_stream = io.BytesIO(b"\x89PNG\r\n\x1a\nthumb")
    applied: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda _fn, result, image_bytes: applied.append((result, image_bytes)),
        raising=False,
    )

    dialog = _dialog()
    dialog.lcsc_api.get_part_data.return_value = _record(
        minImage=THUMB, productBigImageAccessId="8579706381320323072"
    )
    dialog.lcsc_api.download_bitmap.side_effect = [None, jlc_stream]
    dialog._fetch_part_data()

    assert [
        call.args[0] for call in dialog.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE]
    assert applied[-1][1] is jlc_stream

    dialog2 = _dialog()
    dialog2.lcsc_api.get_part_data.return_value = _record(
        minImage=THUMB, productBigImageAccessId="8579706381320323072"
    )
    dialog2.lcsc_api.download_bitmap.side_effect = [None, None, thumb_stream]
    dialog2._fetch_part_data()

    assert [
        call.args[0] for call in dialog2.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE, THUMB]
    assert applied[-1][1] is thumb_stream


@pytest.mark.parametrize(
    "placeholder",
    ["/", "1", "--", "N/A", "file:///tmp/part.png", "https://[broken/part.jpg"],
)
def test_fetch_ignores_placeholder_min_image_and_uses_jlc_file_id(
    monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    """Non-HTTP minImage placeholders do not block productBigImageAccessId."""
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\njlc")
    dialog = _dialog()
    dialog.lcsc_api.get_part_data.return_value = _record(
        minImage=placeholder, productBigImageAccessId="8579706381320323072"
    )
    dialog.lcsc_api.download_bitmap.return_value = stream
    applied: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda _fn, result, image_bytes: applied.append((result, image_bytes)),
        raising=False,
    )

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(JLC_IMAGE)
    assert applied[0][1] is stream


def test_fetch_deduplicates_plain_min_image_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A minImage without 96x96 is only requested once even when it returns None."""
    dialog = _dialog()
    dialog.lcsc_api.get_part_data.return_value = _record(minImage=PLAIN)
    dialog.lcsc_api.download_bitmap.return_value = None
    applied: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda _fn, result, image_bytes: applied.append((result, image_bytes)),
        raising=False,
    )

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(PLAIN)
    assert applied[0][1] is None
    dialog.logger.warning.assert_called_once()


def test_fetch_continues_after_candidate_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception from the first image source is logged and falls back cleanly."""
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\nfallback")
    dialog = _dialog()
    dialog.lcsc_api.get_part_data.return_value = _record(
        minImage=THUMB, productBigImageAccessId="8579706381320323072"
    )
    dialog.lcsc_api.download_bitmap.side_effect = [RuntimeError("reset"), stream]
    applied: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda _fn, result, image_bytes: applied.append((result, image_bytes)),
        raising=False,
    )

    dialog._fetch_part_data()

    assert [
        call.args[0] for call in dialog.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE]
    assert applied[0][1] is stream
    dialog.logger.warning.assert_called_once()


@pytest.mark.parametrize(
    ("is_ok", "width", "height"),
    [(False, -1, -1), (True, 0, 100), (True, 100, 0)],
    ids=["not-ok", "zero-width", "zero-height"],
)
def test_apply_part_data_silences_wx_log_and_skips_invalid_image(
    monkeypatch: pytest.MonkeyPatch, is_ok: bool, width: int, height: int
) -> None:
    """Unreadable images silence wx's log, skip Scale/SetBitmap and keep data."""
    silenced: list[bool] = []
    fake_image = Mock()
    fake_image.IsOk.return_value = is_ok
    fake_image.GetWidth.return_value = width
    fake_image.GetHeight.return_value = height

    def build_image(_stream: Any) -> Mock:
        silenced.append(_LogNull.active)
        return fake_image

    monkeypatch.setattr(partdetails.wx, "LogNull", _LogNull, raising=False)
    monkeypatch.setattr(partdetails.wx, "Image", build_image, raising=False)
    bitmap_ctor = Mock()
    monkeypatch.setattr(partdetails.wx, "Bitmap", bitmap_ctor, raising=False)

    dialog = _dialog()
    dialog._apply_part_data(
        _record(componentCode="C25804", lcscGoodsUrl=PAGE),
        io.BytesIO(b"\x89PNG\r\n\x1a\ntruncated"),
    )

    assert silenced == [True]
    assert not _LogNull.active
    fake_image.Scale.assert_not_called()
    bitmap_ctor.assert_not_called()
    dialog.image.SetBitmap.assert_not_called()
    dialog.logger.warning.assert_called_once()
    assert dialog.pageurl == PAGE
    dialog.data_list.AppendItem.assert_any_call(["Component Code", "C25804"])


def test_apply_part_data_scales_and_sets_valid_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid image is decoded under wx.LogNull, scaled, and set on the dialog."""
    silenced: list[bool] = []
    scaled_image = Mock()
    fake_image = Mock()
    fake_image.IsOk.return_value = True
    fake_image.GetWidth.return_value = 900
    fake_image.GetHeight.return_value = 900
    fake_image.Scale.return_value = scaled_image
    expected_bitmap = object()
    captured_stream: Optional[io.BytesIO] = None

    def build_image(stream: io.BytesIO) -> Mock:
        nonlocal captured_stream
        silenced.append(_LogNull.active)
        captured_stream = stream
        return fake_image

    bitmap_ctor = Mock(return_value=expected_bitmap)
    monkeypatch.setattr(partdetails.wx, "LogNull", _LogNull, raising=False)
    monkeypatch.setattr(partdetails.wx, "Image", build_image, raising=False)
    monkeypatch.setattr(partdetails.wx, "Bitmap", bitmap_ctor, raising=False)

    dialog = _dialog()
    payload = io.BytesIO(b"\x89PNG\r\n\x1a\nvalid")
    dialog._apply_part_data(_record(componentCode="C25804"), payload)

    assert silenced == [True]
    assert not _LogNull.active
    assert captured_stream is payload
    fake_image.Scale.assert_called_once_with(
        300, 300, partdetails.wx.IMAGE_QUALITY_HIGH
    )
    bitmap_ctor.assert_called_once_with(scaled_image)
    dialog.image.SetBitmap.assert_called_once_with(expected_bitmap)
    dialog.logger.warning.assert_not_called()
