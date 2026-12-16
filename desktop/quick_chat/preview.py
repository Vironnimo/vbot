"""Local screenshot previews, outside the server's WebView until Send."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any


def _preview_bitmap(png: bytes) -> Any:
    """Keep only a bounded display copy in GDI+, independent of the PNG stream."""
    system = importlib.import_module("System")
    drawing = importlib.import_module("System.Drawing")
    # pythonnet converts Python bytes one element at a time by default. Copy
    # directly into the managed buffer to avoid blocking the window on large PNGs.
    data = system.Array.CreateInstance(system.Byte, len(png))
    with memoryview(data) as buffer:
        buffer[:] = png
    stream = importlib.import_module("System.IO").MemoryStream(data)
    try:
        source = drawing.Image.FromStream(stream)
        try:
            scale = min(1.0, 1000 / source.Width, 720 / source.Height)
            return drawing.Bitmap(
                source, max(1, round(source.Width * scale)), max(1, round(source.Height * scale))
            )
        finally:
            source.Dispose()
    finally:
        stream.Dispose()


class PreviewStrip:
    """Own the popup's bottom row and optional enlarged preview on the WinForms thread."""

    def __init__(self, form: Any, on_remove: Callable[[str], None]) -> None:
        self._forms = importlib.import_module("System.Windows.Forms")
        self._color = importlib.import_module("System.Drawing").ColorTranslator.FromHtml
        self._on_remove = on_remove
        self._items: dict[str, tuple[Any, Any]] = {}
        self._tips = self._forms.ToolTip()
        self._large = self._button("Collapse preview")
        self._large.Visible = False
        self._large.Dock = self._forms.DockStyle.Bottom
        self._large.Click += self._collapse

        self._row = self._forms.FlowLayoutPanel()
        self._row.Visible = False
        self._row.AccessibleName = "Screenshots"
        self._row.Dock = self._forms.DockStyle.Bottom
        self._row.BackColor = self._color("#191713")
        self._row.WrapContents = False
        self._row.AutoScroll = True
        # Docking runs in reverse order. Add both after the fill-docked WebView2
        # to reserve space without covering the composer or opening a new form.
        form.Controls.Add(self._large)
        form.Controls.Add(self._row)
        form.ClientSizeChanged += self._layout
        self._row.DpiChangedAfterParent += self._layout
        form.Disposed += self._dispose

    def _button(self, label: str) -> Any:
        button = self._forms.Button()
        button.FlatStyle = self._forms.FlatStyle.Flat
        button.FlatAppearance.BorderSize = 0
        button.FlatAppearance.MouseOverBackColor = self._color("#423C35")
        button.BackColor = self._color("#26231E")
        button.ForeColor = self._color("#F1EDE6")
        button.BackgroundImageLayout = self._forms.ImageLayout.Zoom
        button.AccessibleName = label
        button.Cursor = self._forms.Cursors.Hand
        self._tips.SetToolTip(button, label)
        return button

    def add(self, image_id: str, png: bytes) -> None:
        image = _preview_bitmap(png)
        thumbnail = self._button("Preview screenshot")
        thumbnail.Tag = image_id
        thumbnail.BackgroundImage = image
        thumbnail.Click += self._preview
        remove = self._button("Remove screenshot")
        remove.Tag = image_id
        remove.Text = "×"
        remove.Click += self._request_removal
        self._items[image_id] = (thumbnail, remove)
        self._collapse()
        self._row.Controls.Add(thumbnail)
        self._row.Controls.Add(remove)
        self._layout()
        self._row.Visible = True
        self._row.ScrollControlIntoView(remove)

    def remove(self, image_id: str) -> None:
        controls = self._items.pop(image_id, None)
        if not controls:
            return
        if self._large.Tag == image_id:
            self._collapse()
        thumbnail, remove = controls
        thumbnail.Click -= self._preview
        remove.Click -= self._request_removal
        thumbnail.BackgroundImage.Dispose()
        for control in (thumbnail, remove):
            self._tips.SetToolTip(control, "")
            control.Dispose()
        self._row.Visible = bool(self._items)
        self._layout()

    def _layout(self, *_: Any) -> None:
        if not self._items:
            return
        size = self._row.Parent.ClientSize
        px = self._row.LogicalToDeviceUnits
        padding = self._forms.Padding
        gap = px(8)
        height = px(44)
        self._row.SuspendLayout()
        try:
            for number, (thumbnail, remove) in enumerate(self._items.values(), 1):
                thumbnail.AccessibleName = f"Preview screenshot {number}"
                thumbnail.Margin = padding(gap, gap, 0, gap)
                thumbnail.Width = px(76)
                thumbnail.Height = height
                remove.AccessibleName = f"Remove screenshot {number}"
                remove.Margin = padding(0, gap, 0, gap)
                remove.Width = px(24)
                remove.Height = height
            width = (gap + px(76) + px(24)) * len(self._items)
            bar = self._forms.SystemInformation.GetHorizontalScrollBarHeightForDpi
            extra = bar(self._row.DeviceDpi) if width > size.Width else 0
            self._row.Height = height + 2 * gap + extra
            self._large.Height = min(px(300), size.Height * 2 // 5)
        finally:
            self._row.ResumeLayout()

    def _request_removal(self, sender: Any, _: Any) -> None:
        self._on_remove(sender.Tag)

    def _preview(self, sender: Any, _: Any) -> None:
        current = self._large.Tag
        self._collapse()
        if current == sender.Tag:
            return
        self._large.Tag = sender.Tag
        sender.FlatAppearance.BorderColor = self._color("#E8870A")
        sender.FlatAppearance.BorderSize = self._row.LogicalToDeviceUnits(2)
        self._large.BackgroundImage = sender.BackgroundImage
        self._large.Visible = True

    def _collapse(self, *_: Any) -> None:
        if self._large.Tag in self._items:
            self._items[self._large.Tag][0].FlatAppearance.BorderSize = 0
        self._large.Visible = False
        self._large.Tag = None
        self._large.BackgroundImage = None

    def _dispose(self, form: Any, _: Any) -> None:
        # pythonnet delegates hold strong references even on disposed controls.
        form.ClientSizeChanged -= self._layout
        form.Disposed -= self._dispose
        self._row.DpiChangedAfterParent -= self._layout
        self._large.Click -= self._collapse
        self._tips.Dispose()
        for thumbnail, remove in self._items.values():
            thumbnail.Click -= self._preview
            remove.Click -= self._request_removal
            thumbnail.BackgroundImage.Dispose()
        self._items.clear()
