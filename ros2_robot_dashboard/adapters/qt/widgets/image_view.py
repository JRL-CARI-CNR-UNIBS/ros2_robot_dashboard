"""Image canvas with fit/zoom/pan and the pixel under the cursor."""

from __future__ import annotations

from typing import Optional

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from ....core.msgs.image import ImageFrame


def frame_to_qimage(frame: ImageFrame) -> QImage:
    a = frame.display
    h, w = a.shape[:2]
    if a.ndim == 2:
        fmt = QImage.Format_Grayscale8
    elif a.shape[2] == 4:
        fmt = QImage.Format_RGBA8888
    else:
        fmt = QImage.Format_RGB888
    return QImage(a.data, w, h, a.strides[0], fmt).copy()     # copy: owns its pixels


def qimage_to_array(img: QImage) -> np.ndarray:
    """8-bit RGB / RGBA / gray QImage or 16-bit gray -> numpy (copy)."""
    if img.format() == QImage.Format_Grayscale16:
        dtype, ch = np.uint16, 1
    elif img.format() == QImage.Format_Grayscale8:
        dtype, ch = np.uint8, 1
    else:
        img = img.convertToFormat(QImage.Format_RGBA8888 if img.hasAlphaChannel()
                                  else QImage.Format_RGB888)
        dtype, ch = np.uint8, (4 if img.hasAlphaChannel() else 3)
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    buf = np.frombuffer(img.constBits(), dtype=np.uint8, count=bpl * h).reshape(h, bpl)
    row = w * ch * np.dtype(dtype).itemsize
    arr = buf[:, :row].copy().view(dtype)
    return arr.reshape(h, w, ch) if ch > 1 else arr.reshape(h, w)


class ImageCanvas(QWidget):
    """Paints a QImage. Fit by default; wheel zooms at the cursor, drag pans,
    double-click returns to fit. ``hovered`` gives the image pixel under the cursor."""

    hovered = Signal(int, int)             # -1, -1 when outside

    def __init__(self, parent=None):
        super().__init__(parent)
        self.image: Optional[QImage] = None
        self.message = 'No image'
        self.fit_mode = True
        self.scale = 1.0
        self.offset = QPointF(0, 0)          # top-left of the image in widget coordinates
        self._drag: Optional[QPointF] = None
        self.setMouseTracking(True)
        self.setMinimumSize(160, 120)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_image(self, img: Optional[QImage], message: str = '') -> None:
        size_changed = (img is None or self.image is None or img.size() != self.image.size())
        self.image = img
        self.message = message
        if size_changed and self.fit_mode is False and img is None:
            self.fit_mode = True
        self.update()

    def set_message(self, text: str) -> None:
        self.message = text
        self.update()

    def reset_fit(self) -> None:
        self.fit_mode = True
        self.update()

    def one_to_one(self) -> None:
        if self.image is None:
            return
        self.fit_mode = False
        self.scale = 1.0
        self.offset = QPointF((self.width() - self.image.width()) / 2,
                              (self.height() - self.image.height()) / 2)
        self.update()

    def _target(self) -> QRectF:
        img = self.image
        if img is None:
            return QRectF()
        if self.fit_mode:
            s = min(self.width() / img.width(), self.height() / img.height())
            w, h = img.width() * s, img.height() * s
            self.scale = s
            self.offset = QPointF((self.width() - w) / 2, (self.height() - h) / 2)
        return QRectF(self.offset, QPointF(self.offset.x() + img.width() * self.scale,
                                           self.offset.y() + img.height() * self.scale))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(24, 24, 26))
        if self.image is not None and not self.image.isNull():
            p.setRenderHint(QPainter.SmoothPixmapTransform, self.scale < 2.0)
            p.drawImage(self._target(), self.image)
        if self.message:
            p.setPen(QColor(230, 230, 230))
            r = self.rect().adjusted(8, 8, -8, -8)
            p.drawText(r, Qt.AlignCenter | Qt.TextWordWrap if self.image is None
                       else Qt.AlignLeft | Qt.AlignTop, self.message)
        p.end()

    def image_pos(self, pos: QPointF) -> tuple[int, int]:
        if self.image is None:
            return -1, -1
        t = self._target()
        x = int((pos.x() - t.left()) / self.scale)
        y = int((pos.y() - t.top()) / self.scale)
        if 0 <= x < self.image.width() and 0 <= y < self.image.height():
            return x, y
        return -1, -1

    def wheelEvent(self, event) -> None:
        if self.image is None:
            return
        self._target()
        factor = 1.25 if event.angleDelta().y() > 0 else 1 / 1.25
        pos = event.position()
        new_scale = max(0.02, min(64.0, self.scale * factor))
        f = new_scale / self.scale
        self.offset = pos - (pos - self.offset) * f
        self.scale = new_scale
        self.fit_mode = False
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() in (Qt.LeftButton, Qt.MiddleButton):
            self._target()
            self.fit_mode = False
            self._drag = event.position()

    def mouseMoveEvent(self, event) -> None:
        if self._drag is not None:
            self.offset += event.position() - self._drag
            self._drag = event.position()
            self.update()
        self.hovered.emit(*self.image_pos(event.position()))

    def mouseReleaseEvent(self, event) -> None:
        self._drag = None

    def mouseDoubleClickEvent(self, event) -> None:
        self.reset_fit()

    def leaveEvent(self, event) -> None:
        self.hovered.emit(-1, -1)
