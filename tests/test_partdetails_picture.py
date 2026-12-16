"""Part Details shows its record immediately, then falls back and decodes pictures."""

import io
import threading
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
    dialog.parent = None
    dialog.scale_factor = 1.5
    dialog._closed = threading.Event()
    dialog.Destroy = Mock()
    dialog.logger = Mock()
    dialog.data_list = Mock()
    dialog.image = Mock()
    dialog.openpdf_button = Mock()
    dialog.openpage_button = Mock()
    dialog.savepdf_button = Mock()
    dialog.lcsc_api = Mock()
    return dialog


def _capture_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[Any, tuple[Any, ...]]]:
    """Capture ``wx.CallAfter`` callbacks as ``(fn, args)`` pairs."""
    calls: list[tuple[Any, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda fn, *args: calls.append((fn, args)),
        raising=False,
    )
    return calls


class _LogNull:
    """Stand in for wx.LogNull, recording whether wx's log is silenced."""

    active = False

    def __enter__(self) -> "_LogNull":
        type(self).active = True
        return self

    def __exit__(self, *_exc: object) -> bool:
        type(self).active = False
        return False


def test_fetch_applies_record_before_downloading_picture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The part record is posted via CallAfter before any bitmap download starts."""
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\nok")
    record = _record(
        componentCode="C25804",
        minImage=THUMB,
        productBigImageAccessId="8579706381320323072",
    )
    dialog = _dialog()
    trace: list[tuple[Any, ...]] = []
    dialog.lcsc_api.get_part_data.return_value = record

    def fake_download(url: str) -> io.BytesIO:
        trace.append(("download_bitmap", url))
        return stream

    dialog.lcsc_api.download_bitmap.side_effect = fake_download
    monkeypatch.setattr(
        partdetails.wx,
        "CallAfter",
        lambda fn, *args: trace.append(("CallAfter", fn, *args)),
        raising=False,
    )

    dialog._fetch_part_data()

    assert trace == [
        ("CallAfter", dialog._apply_part_data, record),
        ("download_bitmap", FULL),
        ("CallAfter", dialog._apply_part_image, stream),
    ]
    dialog.logger.warning.assert_not_called()


def test_fetch_skips_picture_when_record_fetch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed or raised get_part_data posts only the error record without images."""
    dialog = _dialog()
    calls = _capture_calls(monkeypatch)
    failure = {"success": False, "msg": "not found"}
    dialog.lcsc_api.get_part_data.return_value = failure

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_not_called()
    assert calls == [(dialog._apply_part_data, (failure,))]

    dialog2 = _dialog()
    calls2 = _capture_calls(monkeypatch)
    dialog2.lcsc_api.get_part_data.side_effect = RuntimeError("timeout")

    dialog2._fetch_part_data()

    dialog2.lcsc_api.download_bitmap.assert_not_called()
    assert calls2 == [
        (dialog2._apply_part_data, ({"success": False, "msg": "timeout"},))
    ]


def test_fetch_falls_back_to_jlc_file_service_then_thumbnail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed 900x900 tries JLCPCB's big image, then falls back to the 96x96 URL."""
    jlc_stream = io.BytesIO(b"\x89PNG\r\n\x1a\njlc")
    thumb_stream = io.BytesIO(b"\x89PNG\r\n\x1a\nthumb")
    calls = _capture_calls(monkeypatch)

    dialog = _dialog()
    record = _record(minImage=THUMB, productBigImageAccessId="8579706381320323072")
    dialog.lcsc_api.get_part_data.return_value = record
    dialog.lcsc_api.download_bitmap.side_effect = [None, jlc_stream]
    dialog._fetch_part_data()

    assert [
        call.args[0] for call in dialog.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE]
    assert calls == [
        (dialog._apply_part_data, (record,)),
        (dialog._apply_part_image, (jlc_stream,)),
    ]

    calls.clear()
    dialog2 = _dialog()
    record2 = _record(minImage=THUMB, productBigImageAccessId="8579706381320323072")
    dialog2.lcsc_api.get_part_data.return_value = record2
    dialog2.lcsc_api.download_bitmap.side_effect = [None, None, thumb_stream]
    dialog2._fetch_part_data()

    assert [
        call.args[0] for call in dialog2.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE, THUMB]
    assert calls == [
        (dialog2._apply_part_data, (record2,)),
        (dialog2._apply_part_image, (thumb_stream,)),
    ]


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
    record = _record(
        minImage=placeholder, productBigImageAccessId="8579706381320323072"
    )
    dialog.lcsc_api.get_part_data.return_value = record
    dialog.lcsc_api.download_bitmap.return_value = stream
    calls = _capture_calls(monkeypatch)

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(JLC_IMAGE)
    assert calls == [
        (dialog._apply_part_data, (record,)),
        (dialog._apply_part_image, (stream,)),
    ]


def test_fetch_deduplicates_plain_min_image_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A minImage without 96x96 is only requested once and skips image callback on miss."""
    dialog = _dialog()
    record = _record(minImage=PLAIN)
    dialog.lcsc_api.get_part_data.return_value = record
    dialog.lcsc_api.download_bitmap.return_value = None
    calls = _capture_calls(monkeypatch)

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(PLAIN)
    assert calls == [(dialog._apply_part_data, (record,))]
    dialog.logger.warning.assert_called_once()


def test_fetch_continues_after_candidate_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception from the first image source is logged and falls back cleanly."""
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\nfallback")
    dialog = _dialog()
    record = _record(minImage=THUMB, productBigImageAccessId="8579706381320323072")
    dialog.lcsc_api.get_part_data.return_value = record
    dialog.lcsc_api.download_bitmap.side_effect = [RuntimeError("reset"), stream]
    calls = _capture_calls(monkeypatch)

    dialog._fetch_part_data()

    assert [
        call.args[0] for call in dialog.lcsc_api.download_bitmap.call_args_list
    ] == [FULL, JLC_IMAGE]
    assert calls == [
        (dialog._apply_part_data, (record,)),
        (dialog._apply_part_image, (stream,)),
    ]
    dialog.logger.warning.assert_called_once()


def test_fetch_stops_picture_fallbacks_after_dialog_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing during the first candidate fetch stops fallback image requests."""
    dialog = _dialog()
    record = _record(minImage=THUMB, productBigImageAccessId="8579706381320323072")
    dialog.lcsc_api.get_part_data.return_value = record

    def close_on_first(_url: str) -> None:
        dialog._on_close(None)

    dialog.lcsc_api.download_bitmap.side_effect = close_on_first
    calls = _capture_calls(monkeypatch)

    dialog._fetch_part_data()

    dialog.lcsc_api.download_bitmap.assert_called_once_with(FULL)
    assert calls == [(dialog._apply_part_data, (record,))]
    dialog.logger.warning.assert_not_called()


def test_fetch_skips_callbacks_if_closed_during_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing while get_part_data or download_bitmap is in flight skips stale CallAfters."""
    dialog = _dialog()
    calls = _capture_calls(monkeypatch)

    def close_during_record(_part: str) -> dict[str, Any]:
        dialog._on_close(None)
        return _record(minImage=THUMB)

    dialog.lcsc_api.get_part_data.side_effect = close_during_record
    dialog._fetch_part_data()

    assert calls == []
    dialog.lcsc_api.download_bitmap.assert_not_called()

    dialog2 = _dialog()
    calls2 = _capture_calls(monkeypatch)
    record2 = _record(minImage=THUMB)
    dialog2.lcsc_api.get_part_data.return_value = record2
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\nok")

    def close_during_image(_url: str) -> io.BytesIO:
        dialog2._on_close(None)
        return stream

    dialog2.lcsc_api.download_bitmap.side_effect = close_during_image
    dialog2._fetch_part_data()

    assert calls2 == [(dialog2._apply_part_data, (record2,))]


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
    """A valid image is decoded under wx.LogNull, scaled, and set via _apply_part_image."""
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
    dialog._apply_part_data(_record(componentCode="C25804"))
    dialog.image.SetBitmap.assert_not_called()

    dialog._apply_part_image(payload)

    assert silenced == [True]
    assert not _LogNull.active
    assert captured_stream is payload
    fake_image.Scale.assert_called_once_with(
        300, 300, partdetails.wx.IMAGE_QUALITY_HIGH
    )
    bitmap_ctor.assert_called_once_with(scaled_image)
    dialog.image.SetBitmap.assert_called_once_with(expected_bitmap)
    dialog.logger.warning.assert_not_called()


def test_apply_part_image_ignores_closed_or_destroyed_dialog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued UI callbacks do nothing once the dialog is closed or being deleted."""
    image_ctor = Mock()
    monkeypatch.setattr(partdetails.wx, "Image", image_ctor, raising=False)

    closed_dialog = _dialog()
    closed_dialog._on_close(None)
    closed_dialog._apply_part_data(_record(componentCode="C25804"))
    closed_dialog._apply_part_image(io.BytesIO(b"\x89PNG\r\n\x1a\nvalid"))

    deleting_dialog = _dialog()
    deleting_dialog.IsBeingDeleted = Mock(return_value=True)
    deleting_dialog._apply_part_data(_record(componentCode="C25804"))
    deleting_dialog._apply_part_image(io.BytesIO(b"\x89PNG\r\n\x1a\nvalid"))

    image_ctor.assert_not_called()
    closed_dialog.data_list.DeleteAllItems.assert_not_called()
    closed_dialog.image.SetBitmap.assert_not_called()
    deleting_dialog.data_list.DeleteAllItems.assert_not_called()
    deleting_dialog.image.SetBitmap.assert_not_called()
