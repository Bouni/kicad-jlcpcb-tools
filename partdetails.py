"""Contains the part details dialog."""

from __future__ import annotations

from contextlib import suppress
import logging
from pathlib import Path
import re
import threading
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import wx  # pylint: disable=import-error
import wx.dataview  # pylint: disable=import-error

from .events import MessageEvent
from .helpers import HighResWxSize, loadBitmapScaled
from .lcsc_api import JLC_FILE_URL, LCSC_API

# A datasheet keeps the file name from LCSC's link only when it is a plain PDF
# file name. Others end in "/", carry a query string or hold characters some
# systems refuse in file names.
_PDF_NAME = re.compile(r"[\w.\-]+\.pdf", re.IGNORECASE)

# Characters a URL may carry as they are. CoreFoundation, which wx hands the
# link to on macOS, rejects the others, and part records' datasheet links
# contain some ("|" and "\"), so those are percent-encoded. "%" is kept so
# links that are already encoded are not encoded twice.
_URL_SAFE = ":/?#[]@!$&'()*+,;=%~"


def _web_link(value: Any) -> Optional[str]:  # noqa: UP045
    """Return a part record's link if it is a web address, else None.

    Some records hold a placeholder instead ("1", "/", "N/A") or a path on
    the uploader's own disk. wx would open those as a local folder or a
    made-up host, so they count as no link, as does a value urlsplit cannot
    parse (an unbalanced "[" in the host).
    """
    if not isinstance(value, str):
        return None
    try:
        scheme = urlsplit(value).scheme
    except ValueError:
        return None
    return value if scheme in ("http", "https") else None


class PartDetailsDialog(wx.Dialog):
    """The part details dialog class."""

    def __init__(self, parent: Any, part: str) -> None:
        self.logger = logging.getLogger(__name__)
        self.parent = parent
        self.part = part
        self._init_context(parent)
        wx.Dialog.__init__(
            self,
            parent,
            id=wx.ID_ANY,
            title="JLCPCB Part Details",
            pos=wx.DefaultPosition,
            size=HighResWxSize(self.window, wx.Size(1000, 800)),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )

        self.lcsc_api = LCSC_API()
        self.pdfurl = ""
        self.datasheet_file_id = ""
        self.pageurl = ""
        self.picture = None
        self._closed = threading.Event()

        # The default EVT_CLOSE handler for a modeless wx.Dialog hides the
        # window instead of destroying it. Override so the X-button actually
        # destroys, otherwise hidden dialogs accumulate every time the user
        # closes one via the title bar.
        self.Bind(wx.EVT_CLOSE, self._on_close)

        # ---------------------------------------------------------------------
        # ---------------------------- Hotkeys --------------------------------
        # ---------------------------------------------------------------------
        quitid = wx.NewId()
        self.Bind(wx.EVT_MENU, self.quit_dialog, id=quitid)

        entries = [wx.AcceleratorEntry(), wx.AcceleratorEntry(), wx.AcceleratorEntry()]
        entries[0].Set(wx.ACCEL_CTRL, ord("W"), quitid)
        entries[1].Set(wx.ACCEL_CTRL, ord("Q"), quitid)
        entries[2].Set(wx.ACCEL_SHIFT, wx.WXK_ESCAPE, quitid)
        accel = wx.AcceleratorTable(entries)
        self.SetAcceleratorTable(accel)

        # ---------------------------------------------------------------------
        # ----------------------- Properties List -----------------------------
        # ---------------------------------------------------------------------
        self.data_list = wx.dataview.DataViewListCtrl(
            self,
            wx.ID_ANY,
            wx.DefaultPosition,
            wx.DefaultSize,
            style=wx.dataview.DV_SINGLE,
        )
        self.property = self.data_list.AppendTextColumn(
            "Property",
            mode=wx.dataview.DATAVIEW_CELL_INERT,
            width=int(self.scale_factor * 200),
            align=wx.ALIGN_LEFT,
        )
        self.value = self.data_list.AppendTextColumn(
            "Value",
            mode=wx.dataview.DATAVIEW_CELL_INERT,
            width=int(self.scale_factor * 300),
            align=wx.ALIGN_LEFT,
        )

        # ---------------------------------------------------------------------
        # ------------------------- Right side ------------------------------
        # ---------------------------------------------------------------------
        self.image = wx.StaticBitmap(
            self,
            wx.ID_ANY,
            loadBitmapScaled("placeholder.png", self.scale_factor, static=True),
            wx.DefaultPosition,
            HighResWxSize(self.window, wx.Size(200, 200)),
            0,
        )
        self.savepdf_button = wx.Button(
            self,
            wx.ID_ANY,
            "Download Datasheet",
            wx.DefaultPosition,
            wx.DefaultSize,
            0,
        )

        self.openpdf_button = wx.Button(
            self,
            wx.ID_ANY,
            "Open Datasheet",
            wx.DefaultPosition,
            wx.DefaultSize,
            0,
        )

        self.openpage_button = wx.Button(
            self,
            wx.ID_ANY,
            "Open LCSC page",
            wx.DefaultPosition,
            wx.DefaultSize,
            0,
        )

        self.savepdf_button.Bind(wx.EVT_BUTTON, self.savepdf)
        self.openpdf_button.Bind(wx.EVT_BUTTON, self.openpdf)
        self.openpage_button.Bind(wx.EVT_BUTTON, self.openpage)
        # The links come with the part record, so there is nothing to open
        # until the fetch below has returned it.
        self.openpdf_button.Disable()
        self.openpage_button.Disable()
        # The datasheet is named in the part record, so there is nothing to
        # download until the fetch below has returned it.
        self.savepdf_button.Disable()

        self.savepdf_button.SetBitmap(
            loadBitmapScaled(
                "mdi-cloud-download-outline.png",
                self.scale_factor,
            )
        )
        self.savepdf_button.SetBitmapMargins((2, 0))

        self.openpdf_button.SetBitmap(
            loadBitmapScaled(
                "mdi-file-document-outline.png",
                self.scale_factor,
            )
        )
        self.openpdf_button.SetBitmapMargins((2, 0))

        self.openpage_button.SetBitmap(
            loadBitmapScaled(
                "mdi-earth.png",
                self.scale_factor,
            )
        )
        self.openpage_button.SetBitmapMargins((2, 0))

        # ---------------------------------------------------------------------
        # ------------------------ Layout and Sizers --------------------------
        # ---------------------------------------------------------------------

        right_side_layout = wx.BoxSizer(wx.VERTICAL)
        right_side_layout.Add(self.image, 10, wx.ALL | wx.EXPAND, 5)
        right_side_layout.AddStretchSpacer(50)
        right_side_layout.Add(self.savepdf_button, 5, wx.LEFT | wx.RIGHT | wx.EXPAND, 5)
        right_side_layout.Add(self.openpdf_button, 5, wx.LEFT | wx.RIGHT | wx.EXPAND, 5)
        right_side_layout.Add(
            self.openpage_button, 5, wx.LEFT | wx.RIGHT | wx.EXPAND, 5
        )
        self.close_button = wx.Button(self, wx.ID_CLOSE, "Close")
        self.Bind(wx.EVT_BUTTON, self.quit_dialog, id=wx.ID_CLOSE)
        self.SetEscapeId(wx.ID_CLOSE)
        right_side_layout.Add(self.close_button, 0, wx.ALL | wx.EXPAND, 5)
        layout = wx.BoxSizer(wx.HORIZONTAL)
        layout.Add(self.data_list, 30, wx.ALL | wx.EXPAND, 5)
        layout.Add(right_side_layout, 10, wx.ALL | wx.EXPAND, 5)

        self.SetSizer(layout)
        self.Layout()
        self.Centre(wx.BOTH)

        # Show a loading placeholder row; the fetch runs on a background
        # thread and replaces this once the API responds. Keeps the dialog
        # paintable and closeable while the network call is in flight.
        self.data_list.AppendItem(["Status", "Loading part details…"])
        threading.Thread(
            target=self._fetch_part_data,
            name="PartDetailsFetch",
            daemon=True,
        ).start()

    def _init_context(self, parent: Any) -> None:
        """Initialize display and context attributes from parent or ancestors."""
        self.window = getattr(parent, "window", parent)
        self.scale_factor = getattr(parent, "scale_factor", 1.0)
        project_path = getattr(parent, "project_path", None)
        if not project_path and hasattr(parent, "parent"):
            project_path = getattr(parent.parent, "project_path", "")
        self.project_path = project_path or ""
        self.datasheet_path = Path(self.project_path) / "datasheets"

    def quit_dialog(self, *_: object) -> None:
        """Close the dialog (via EVT_CLOSE → _on_close → Destroy)."""
        self.Close()

    def _on_close(self, _event: wx.CloseEvent) -> None:
        """Destroy on close so a modeless wx.Dialog doesn't merely hide."""
        if closed := getattr(self, "_closed", None):
            closed.set()
        if self.parent and hasattr(self.parent, "Raise"):
            with suppress(Exception):
                self.parent.Raise()
        self.Destroy()

    def _is_closed(self) -> bool:
        """Report whether the dialog has already begun closing."""
        closed = getattr(self, "_closed", None)
        return closed is not None and closed.is_set()

    def _is_alive(self) -> bool:
        """Report whether the dialog is still open and safe to update on the UI thread."""
        if not self or self._is_closed():
            return False
        is_being_deleted = getattr(self, "IsBeingDeleted", None)
        return not (callable(is_being_deleted) and is_being_deleted())

    def savepdf(self, *_):
        """Save the part's datasheet PDF in the project's datasheets folder.

        The PDF comes from JLCPCB's file service, by the datasheet's file id.
        LCSC's datasheet link is tried after it, and is saved only if it gives
        a PDF rather than its viewer page. When neither does, the first
        failure is the one reported: LCSC's link is expected to fail.
        """
        urls = []
        if self.datasheet_file_id:
            urls.append(JLC_FILE_URL.format(self.datasheet_file_id))
        if self.pdfurl:
            urls.append(self.pdfurl)
        result = {"success": False, "msg": "Undefined URL for datasheet download"}
        if urls:
            name = self.pdfurl.rsplit("/", maxsplit=1)[-1] if self.pdfurl else ""
            filename = name if _PDF_NAME.fullmatch(name) else f"{self.part}.pdf"
            self.logger.info("Save datasheet %s to %s", filename, self.datasheet_path)
            failures = []
            for url in urls:
                result = self.lcsc_api.download_datasheet(
                    url, self.datasheet_path / filename
                )
                if result["success"]:
                    break
                self.logger.warning("Datasheet from %s: %s", url, result["msg"])
                failures.append(result)
            else:
                result = failures[0]
        title = "Success" if result["success"] else "Error"
        style = "info" if result["success"] else "error"
        resultMsg = result["msg"]
        target = self.parent
        candidate = self.parent
        depth = 0
        while candidate and depth < 20:
            if hasattr(candidate, "display_message"):
                target = candidate
                break
            candidate = getattr(candidate, "parent", None)
            depth += 1
        wx.PostEvent(
            target,
            MessageEvent(
                title=title,
                text=resultMsg,
                style=style,
            ),
        )

    def openpdf(self, *_):
        """Open the linked datasheet PDF on button click."""
        self._open_link(self.pdfurl, "datasheet")

    def openpage(self, *_):
        """Open the linked LCSC page for the part on button click."""
        self._open_link(self.pageurl, "LCSC page")

    def _open_link(self, url: Optional[str], name: str) -> None:  # noqa: UP045
        """Open a link in the default browser, and say so when it cannot.

        wx hands the link to the system from this process (Launch Services on
        macOS, not a helper program) and reports whether it was opened. Its
        own error log is silenced so a failure is reported once, here.
        """
        self.logger.info("opening %s for %s: %s", name, self.part, url)
        if not url:
            return
        with wx.LogNull():
            opened = wx.LaunchDefaultBrowser(quote(url, safe=_URL_SAFE))
        if not opened:
            wx.MessageBox(
                f"Could not open the {name} for {self.part}:\n{url}",
                "Error",
                style=wx.ICON_ERROR,
                parent=self,
            )

    def _fetch_part_data(self):
        """Fetch part data and image bytes on a background thread.

        Network work happens off the UI thread so the dialog can paint and
        stay responsive while the API call is in flight. The part record is
        handed to the UI thread as soon as it arrives; the picture follows in
        a second callback so a slow or hanging image host does not hold the
        dialog on the loading placeholder.
        """
        try:
            result = self.lcsc_api.get_part_data(self.part)
        except Exception as exc:
            self.logger.exception("Part data fetch failed")
            result = {"success": False, "msg": str(exc)}
        if self._is_closed():
            return
        wx.CallAfter(self._apply_part_data, result)
        if not result.get("success"):
            return
        image_bytes = None
        urls = self._picture_urls(result)
        for url in urls:
            if self._is_closed():
                return
            try:
                image_bytes = self.lcsc_api.download_bitmap(url)
            except Exception as exc:
                self.logger.warning("Part image fetch failed: %s", exc)
                continue
            if image_bytes is not None:
                break
        if self._is_closed():
            return
        if image_bytes is not None:
            wx.CallAfter(self._apply_part_image, image_bytes)
        elif urls:
            self.logger.warning("No usable part image returned for %s", self.part)

    @staticmethod
    def _picture_urls(result: dict[str, Any]) -> list[str]:
        """Return candidate part picture URLs in priority order."""
        data = result["data"].get("data") or {}
        urls: list[str] = []
        picture = _web_link(data.get("minImage"))
        if picture:
            # Substitute the full-resolution image for the thumbnail first.
            urls.append(picture.replace("96x96", "900x900"))
        image_id = data.get("productBigImageAccessId")
        if isinstance(image_id, str):
            image_id = image_id.strip()
        if image_id:
            urls.append(JLC_FILE_URL.format(image_id))
        if picture:
            urls.append(picture)
        return list(dict.fromkeys(urls))

    def _apply_part_data(self, result, image_bytes=None):
        """Populate the dialog from fetched data. Runs on the UI thread.

        Scheduled via wx.CallAfter from the background thread, so by the time
        this runs the user may have already closed the dialog.
        """
        if not self._is_alive():
            # The underlying wx.Dialog has been closed or destroyed (user closed
            # before the fetch returned). wxPython's bool override on the Python
            # proxy returns False once the C++ window is gone.
            return

        # Drop the "Loading…" placeholder row.
        self.data_list.DeleteAllItems()

        if not result.get("success"):
            self.report_part_data_fetch_error(result.get("msg", "unknown error"))
            return

        data = result["data"].get("data", {})
        # The links and the datasheet are taken before the rows and the
        # picture, so a value that fails to display cannot leave the buttons
        # without them.
        self.pdfurl = _web_link(data.get("dataManualUrl"))
        self.datasheet_file_id = data.get("dataManualFileAccessId")
        self.pageurl = _web_link(data.get("lcscGoodsUrl"))
        self.savepdf_button.Enable(bool(self.datasheet_file_id or self.pdfurl))
        self.openpdf_button.Enable(bool(self.pdfurl))
        self.openpage_button.Enable(bool(self.pageurl))

        parameters = {
            "componentCode": "Component Code",
            "firstTypeNameEn": "Primary Category",
            "secondTypeNameEn": "Secondary Category",
            "componentBrandEn": "Brand",
            "componentName": "Full Name",
            "componentDesignator": "Designator",
            "componentModelEn": "Model",
            "componentSpecificationEn": "Specification",
            "assemblyProcess": "Assembly Process",
            "describe": "Description",
            "matchedPartDetail": "Details",
            "stockCount": "Stock",
            "leastNumber": "Minimal Quantity",
            "leastNumberPrice": "Minimum price",
        }
        parttype = data.get("componentLibraryType")
        if parttype == "base":
            self.data_list.AppendItem(["Type", "Basic"])
        elif parttype == "expand":
            self.data_list.AppendItem(["Type", "Extended"])
        for k, label in parameters.items():
            val = data.get(k)
            if val:
                self.data_list.AppendItem([label, str(val)])
        for price in data.get("jlcPrices", []) or []:
            start = price.get("startNumber")
            end = price.get("endNumber")
            label = (
                f"JLC Price for >{start}"
                if end == -1
                else f"JLC Price for {start}-{end}"
            )
            self.data_list.AppendItem([label, str(price.get("productPrice"))])
        for price in data.get("prices", []) or []:
            start = price.get("startNumber")
            end = price.get("endNumber")
            label = (
                f"LCSC Price for >{start}"
                if end == -1
                else f"LCSC Price for {start}-{end}"
            )
            self.data_list.AppendItem([label, str(price.get("productPrice"))])
        for attribute in data.get("attributes", []) or []:
            self.data_list.AppendItem(
                [
                    attribute.get("attribute_name_en"),
                    str(attribute.get("attribute_value_name")),
                ]
            )

        if image_bytes is not None:
            self._apply_part_image(image_bytes)

    def _apply_part_image(self, image_bytes) -> None:
        """Decode and display a fetched part image on the UI thread.

        Scheduled via wx.CallAfter after the part record has already been
        shown, so by the time this runs the user may have already closed the
        dialog.
        """
        if not self._is_alive() or image_bytes is None:
            return
        with wx.LogNull():
            image = wx.Image(image_bytes)
        if image.IsOk() and image.GetWidth() > 0 and image.GetHeight() > 0:
            size = max(1, int(200 * self.scale_factor))
            image = image.Scale(size, size, wx.IMAGE_QUALITY_HIGH)
            self.image.SetBitmap(wx.Bitmap(image))
        else:
            self.logger.warning("Part image for %s could not be decoded", self.part)

    def report_part_data_fetch_error(self, reason):
        """Spawn a message box with an error message if the fetch fails."""
        wx.MessageBox(
            f"Failed to download part detail from the JLCPCB API ({reason})\r\n"
            f"We looked for a part named:\r\n{self.part}\r\n[hint: did you fill in the LCSC field correctly?]",
            "Error",
            style=wx.ICON_ERROR,
        )
        self.Destroy()
