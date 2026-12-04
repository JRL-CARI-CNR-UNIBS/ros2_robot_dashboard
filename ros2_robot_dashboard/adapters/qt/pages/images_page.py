"""Images page: live view of sensor_msgs/Image and CompressedImage topics (1, 2 or 4 views)."""

from __future__ import annotations

import collections
import os
import time
from typing import Optional

from PySide6.QtCore import QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QGridLayout,
                               QHBoxLayout, QLabel, QSpinBox, QVBoxLayout, QWidget)

from ....core.domain.events import GraphChanged
from ....core.msgs.image import (COLORMAPS, ImageFrame, apply_colormap, compressed_kind,
                                 convert_image, depth_png_payload, scale_to_u8)
from ....core.services.topic_service import QosChoice
from ..widgets.common import tool_button
from ..widgets.image_view import ImageCanvas, frame_to_qimage, qimage_to_array
from .base_page import BasePage

IMAGE_TYPES = ('sensor_msgs/msg/Image', 'sensor_msgs/msg/CompressedImage')
LAYOUTS = {'1 view': (1, 1), '2 views': (1, 2), '4 views': (2, 2)}


def decode_compressed(msg, value_range=None, colormap: str = 'gray') -> ImageFrame:
    """``sensor_msgs/CompressedImage`` (jpeg, png, compressedDepth png) -> ImageFrame."""
    fmt = msg.format or ''
    data = bytes(msg.data)
    if compressed_kind(fmt) == 'depth':
        img = QImage.fromData(depth_png_payload(data))
        if img.isNull():
            raise ValueError(f"cannot decode compressedDepth image ('{fmt}')")
        raw = qimage_to_array(img)
        disp, rng = scale_to_u8(raw, value_range, ignore_zero=True)
        if colormap != 'gray':
            disp = apply_colormap(disp, colormap)
        return ImageFrame(disp, raw, fmt, rng)
    img = QImage.fromData(data)
    if img.isNull():
        raise ValueError(f"cannot decode compressed image ('{fmt or 'unknown format'}')")
    arr = qimage_to_array(img)
    if arr.ndim == 2 and arr.dtype != 'uint8':
        disp, rng = scale_to_u8(arr, value_range, ignore_zero=False)
        return ImageFrame(disp, arr, fmt, rng)
    if arr.ndim == 2 and colormap != 'gray':
        return ImageFrame(apply_colormap(arr, colormap), arr, fmt)
    return ImageFrame(arr, arr, fmt)


class ImagePanel(QWidget):
    """One image view with its own topic and display options."""

    def __init__(self, page: 'ImagesPage', index: int):
        super().__init__()
        self.page = page
        self.index = index
        self.consumer = f'images_page:{index}'
        self.topic = ''
        self.type_name = ''
        self._latest = None                      # RawSample from the executor thread
        self._shown = None
        self._shown_at = 0.0
        self._times: collections.deque = collections.deque(maxlen=60)
        self.frame: Optional[ImageFrame] = None
        self.paused = False

        self.topic_combo = QComboBox()
        self.topic_combo.setMinimumWidth(220)
        self.topic_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.topic_combo.currentIndexChanged.connect(self._topic_changed)
        self.pause_btn = tool_button('Pause', self._set_paused, 'Freeze the view', checkable=True)
        fit = tool_button('Fit', lambda: self.canvas.reset_fit(), 'Fit the image to the view '
                          '(also: double-click)')
        one = tool_button('1:1', lambda: self.canvas.one_to_one(), 'One image pixel per screen '
                          'pixel')
        save = tool_button('Save…', self._save, 'Save the displayed image as PNG')
        self.colormap = QComboBox()
        self.colormap.addItems(COLORMAPS)
        self.colormap.setToolTip('Colour map for single-channel images (depth, mono)')
        self.colormap.currentTextChanged.connect(lambda _t: self._rerender())
        self.auto_range = QCheckBox('Auto range')
        self.auto_range.setChecked(True)
        self.auto_range.setToolTip('Scale 16-bit and float images to their own min/max '
                                   '(zeros ignored). Untick to set the range.')
        self.range_min = QDoubleSpinBox()
        self.range_max = QDoubleSpinBox()
        for s, v in ((self.range_min, 0.0), (self.range_max, 5000.0)):
            s.setRange(-1e9, 1e9)
            s.setDecimals(3)
            s.setValue(v)
            s.setEnabled(False)
            s.valueChanged.connect(lambda _v: self._rerender())
        self.auto_range.toggled.connect(self._auto_toggled)
        self.canvas = ImageCanvas()
        self.canvas.hovered.connect(self._hovered)
        self.info = QLabel('')
        self.info.setStyleSheet('color: gray;')
        self.pixel = QLabel('')
        self.pixel.setStyleSheet('color: gray;')

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.topic_combo, 1)
        for w in (self.pause_btn, fit, one, save):
            top.addWidget(w)
        opts = QHBoxLayout()
        opts.setContentsMargins(0, 0, 0, 0)
        opts.addWidget(QLabel('Colour map'))
        opts.addWidget(self.colormap)
        opts.addWidget(self.auto_range)
        opts.addWidget(self.range_min)
        opts.addWidget(QLabel('–'))
        opts.addWidget(self.range_max)
        opts.addStretch(1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.addWidget(self.info, 1)
        bottom.addWidget(self.pixel)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.addLayout(top)
        lay.addLayout(opts)
        lay.addWidget(self.canvas, 1)
        lay.addLayout(bottom)

    # ----------------------------------------------------------------- topics

    def set_topics(self, topics: list[tuple[str, str]]) -> None:
        current = self.topic or self.page.setting(f'topic{self.index}', '')
        items = [('', '')] + topics
        if [(self.topic_combo.itemData(i) or ('', ''))
                for i in range(self.topic_combo.count())] == items:
            return
        self.topic_combo.blockSignals(True)
        self.topic_combo.clear()
        self.topic_combo.addItem('(select an image topic)', ('', ''))
        for name, t in topics:
            short = 'compressed' if t.endswith('CompressedImage') else 'raw'
            self.topic_combo.addItem(f'{name}   [{short}]', (name, t))
        idx = next((i for i in range(self.topic_combo.count())
                    if (self.topic_combo.itemData(i) or ('', ''))[0] == current), 0)
        self.topic_combo.setCurrentIndex(idx)
        self.topic_combo.blockSignals(False)
        if (self.topic_combo.itemData(idx) or ('', ''))[0] != self.topic:
            self._topic_changed(idx)

    def select_topic(self, name: str) -> bool:
        for i in range(self.topic_combo.count()):
            if (self.topic_combo.itemData(i) or ('', ''))[0] == name:
                self.topic_combo.setCurrentIndex(i)
                return True
        return False

    def _topic_changed(self, idx: int) -> None:
        name, t = self.topic_combo.itemData(idx) or ('', '')
        self.stop()
        self.topic, self.type_name = name, t
        self.frame = None
        self._latest = self._shown = None
        self._times.clear()
        self.canvas.set_image(None, 'Waiting for images…' if name else 'No topic selected')
        self.info.setText('')
        if name:
            self.page.set_setting(f'topic{self.index}', name)
        if self.page.active:
            self.start()

    def start(self) -> None:
        if not self.topic:
            return
        try:
            self.page.rt.topics.acquire(self.topic, self.consumer, self._on_sample,
                                        qos=QosChoice(depth=2), type_name=self.type_name)
        except Exception as exc:  # noqa: BLE001
            self.canvas.set_image(None, f'Cannot subscribe: {exc}')

    def stop(self) -> None:
        self.page.rt.topics.release(self.consumer)

    def _on_sample(self, sample) -> None:          # executor thread: keep it cheap
        self._latest = sample
        self._times.append(sample.receive_time)

    # ----------------------------------------------------------------- rendering

    def tick(self, min_period: float) -> None:
        sample = self._latest
        if self.paused or sample is None or sample is self._shown:
            self._update_info()
            return
        now = time.monotonic()
        if now - self._shown_at < min_period:
            return
        self._shown = sample
        self._shown_at = now
        self._render(sample)

    def _value_range(self):
        if self.auto_range.isChecked():
            return None
        return (self.range_min.value(), self.range_max.value())

    def _render(self, sample) -> None:
        try:
            msg = sample.msg
            if self.type_name.endswith('CompressedImage'):
                frame = decode_compressed(msg, self._value_range(), self.colormap.currentText())
            else:
                frame = convert_image(msg, self._value_range(), self.colormap.currentText())
        except Exception as exc:  # noqa: BLE001
            self.frame = None
            self.canvas.set_image(None, f'{type(exc).__name__}: {exc}')
            return
        self.frame = frame
        self.canvas.set_image(frame_to_qimage(frame))
        if frame.value_range is not None and self.auto_range.isChecked():
            for s, v in ((self.range_min, frame.value_range[0]),
                         (self.range_max, frame.value_range[1])):
                s.blockSignals(True)
                s.setValue(v)
                s.blockSignals(False)
        self._update_info()

    def _rerender(self) -> None:
        if self._shown is not None:
            self._render(self._shown)

    def _update_info(self) -> None:
        f = self.frame
        if f is None:
            return
        times = list(self._times)
        now = time.time()
        recent = [t for t in times if now - t < 2.0]
        fps = (len(recent) - 1) / (recent[-1] - recent[0]) if len(recent) > 2 and \
            recent[-1] > recent[0] else 0.0
        age = now - times[-1] if times else 0.0
        text = f'{f.width}×{f.height}  {f.encoding}  {fps:.1f} Hz'
        if f.value_range is not None:
            text += f'  range {f.value_range[0]:g}…{f.value_range[1]:g}'
        if age > 2.0:
            text += f'  (last image {age:.0f} s ago)'
        if self.paused:
            text += '  — paused'
        self.info.setText(text)

    def _hovered(self, x: int, y: int) -> None:
        if x < 0 or self.frame is None:
            self.pixel.setText('')
            return
        v = self.frame.value_at(x, y)
        if v is None:
            self.pixel.setText('')
            return
        val = ', '.join(f'{c:g}' if isinstance(c, float) else str(c) for c in v)
        self.pixel.setText(f'({x}, {y}) = {val}')

    def _set_paused(self, value: bool) -> None:
        self.paused = value
        self._update_info()

    def _auto_toggled(self, auto: bool) -> None:
        self.range_min.setEnabled(not auto)
        self.range_max.setEnabled(not auto)
        self._rerender()

    def _save(self) -> None:
        img = self.canvas.image
        if img is None:
            self.page.message('No image to save')
            return
        default = (self.topic.strip('/').replace('/', '_') or 'image') + \
            time.strftime('_%Y%m%d_%H%M%S.png')
        path, _ = QFileDialog.getSaveFileName(self, 'Save image',
                                              os.path.join(os.path.expanduser('~'), default),
                                              'PNG (*.png);;JPEG (*.jpg)')
        if not path:
            return
        if img.save(path):
            self.page.message(f'Image saved to {path}')
        else:
            self.page.error('Save image', f'cannot write {path}')


class ImagesPage(BasePage):
    page_id = 'images'
    title = 'Images'

    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        self.panels: list[ImagePanel] = [ImagePanel(self, i) for i in range(4)]
        self.layout_combo = QComboBox()
        self.layout_combo.addItems(list(LAYOUTS))
        self.fps = QSpinBox()
        self.fps.setRange(1, 60)
        self.fps.setValue(int(self.setting('max_fps',
                                           int(self.rt.config.get('images.max_fps', 15)))))
        self.fps.setSuffix(' fps')
        self.fps.setToolTip('Maximum display rate of each view (images in between are skipped)')
        self.fps.valueChanged.connect(lambda v: self.set_setting('max_fps', v))
        self.count_label = QLabel('')
        self.count_label.setStyleSheet('color: gray;')
        top = QHBoxLayout()
        top.addWidget(QLabel('Layout'))
        top.addWidget(self.layout_combo)
        top.addWidget(QLabel('Max display rate'))
        top.addWidget(self.fps)
        top.addStretch(1)
        top.addWidget(self.count_label)
        self.grid = QGridLayout()
        self.grid.setSpacing(6)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addLayout(self.grid, 1)
        self.layout_combo.currentTextChanged.connect(self._set_layout)
        saved = self.setting('layout', '1 view')
        self.layout_combo.setCurrentText(saved if saved in LAYOUTS else '1 view')
        self._set_layout(self.layout_combo.currentText())
        self.timer = QTimer(self)
        self.timer.setInterval(15)
        self.timer.timeout.connect(self._tick)
        self.on_event(GraphChanged, self._on_graph)

    def _visible_panels(self) -> list[ImagePanel]:
        rows, cols = LAYOUTS.get(self.layout_combo.currentText(), (1, 1))
        return self.panels[:rows * cols]

    def _set_layout(self, name: str) -> None:
        rows, cols = LAYOUTS.get(name, (1, 1))
        for p in self.panels:
            self.grid.removeWidget(p)
            p.setVisible(False)
        for i, p in enumerate(self.panels[:rows * cols]):
            self.grid.addWidget(p, i // cols, i % cols)
            p.setVisible(True)
        if self.active:
            for p in self.panels[rows * cols:]:
                p.stop()
            for p in self.panels[:rows * cols]:
                p.start()
        self.set_setting('layout', name)

    # ----------------------------------------------------------------- lifecycle

    def on_enter(self) -> None:
        self._set_topics(self.rt.graph.snapshot().topics)
        for p in self._visible_panels():
            p.start()
        self.timer.start()

    def on_leave(self) -> None:
        self.timer.stop()
        for p in self.panels:
            p.stop()

    def _on_graph(self, ev: GraphChanged) -> None:
        if self.active:
            self._set_topics(ev.graph.topics)

    def _set_topics(self, topics) -> None:
        found = sorted((t.name, next(x for x in t.types if x in IMAGE_TYPES))
                       for t in topics if any(x in IMAGE_TYPES for x in t.types))
        self.count_label.setText(f'{len(found)} image topic(s)')
        for p in self.panels:
            p.set_topics(found)

    def _tick(self) -> None:
        period = 1.0 / max(1, self.fps.value())
        for p in self._visible_panels():
            p.tick(period)

    def focus_item(self, kind: str, name: str) -> None:
        if kind == 'topic':
            self._set_topics(self.rt.graph.snapshot().topics)
            self.panels[0].select_topic(name)
