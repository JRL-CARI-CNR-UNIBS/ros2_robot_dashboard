"""Convert ``sensor_msgs/Image`` data to displayable 8-bit arrays (numpy, no cv_bridge).

The result keeps the original values too (``raw``), so a viewer can show the value
of the pixel under the cursor (a depth in mm or m, for example).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

# encoding -> (dtype, channels)
_ENCODINGS = {
    'rgb8': ('u1', 3), 'bgr8': ('u1', 3), 'rgba8': ('u1', 4), 'bgra8': ('u1', 4),
    'mono8': ('u1', 1), '8uc1': ('u1', 1), '8uc3': ('u1', 3), '8uc4': ('u1', 4),
    '8sc1': ('i1', 1),
    'rgb16': ('u2', 3), 'bgr16': ('u2', 3), 'rgba16': ('u2', 4), 'bgra16': ('u2', 4),
    'mono16': ('u2', 1), '16uc1': ('u2', 1), '16sc1': ('i2', 1),
    '32sc1': ('i4', 1), '32fc1': ('f4', 1), '64fc1': ('f8', 1),
}
_BAYER = ('bayer_rggb8', 'bayer_bggr8', 'bayer_gbrg8', 'bayer_grbg8',
          'bayer_rggb16', 'bayer_bggr16', 'bayer_gbrg16', 'bayer_grbg16')
_YUV = ('yuv422', 'uyvy', 'yuv422_yuy2', 'yuyv')

COLORMAPS = ('gray', 'jet', 'turbo')


class UnsupportedEncoding(ValueError):
    pass


@dataclass
class ImageFrame:
    """``display``: HxW (gray) or HxWx3 / HxWx4 (RGB / RGBA) uint8, C-contiguous."""

    display: np.ndarray
    raw: np.ndarray                  # original values, HxW or HxWxC
    encoding: str
    value_range: Optional[tuple[float, float]] = None   # used to scale non-8-bit images

    @property
    def width(self) -> int:
        return int(self.display.shape[1])

    @property
    def height(self) -> int:
        return int(self.display.shape[0])

    def value_at(self, x: int, y: int) -> Optional[tuple]:
        if 0 <= y < self.raw.shape[0] and 0 <= x < self.raw.shape[1]:
            v = self.raw[y, x]
            return tuple(np.atleast_1d(v).tolist())
        return None


def _plane(data, height: int, width: int, step: int, dtype: str, channels: int,
           bigendian: bool) -> np.ndarray:
    dt = np.dtype(dtype).newbyteorder('>' if bigendian else '<')
    buf = _bytes(data)
    row_bytes = width * channels * dt.itemsize
    step = step or row_bytes
    if buf.size < step * (height - 1) + row_bytes:
        raise ValueError(f'image data too short: {buf.size} bytes for {height} rows of {step}')
    rows = np.lib.stride_tricks.as_strided(buf, shape=(height, row_bytes), strides=(step, 1))
    arr = np.ascontiguousarray(rows).view(dt).reshape(height, width, channels)
    if dt.itemsize > 1:
        arr = arr.astype(np.dtype(dtype).newbyteorder('='))      # native byte order
    return arr if channels > 1 else arr[:, :, 0]


def _bytes(data) -> np.ndarray:
    try:
        return np.frombuffer(data, dtype=np.uint8)       # bytes, array.array, memoryview
    except TypeError:
        return np.asarray(data, dtype=np.uint8)          # list of ints


def scale_to_u8(values: np.ndarray, value_range: Optional[tuple[float, float]] = None,
                ignore_zero: bool = True) -> tuple[np.ndarray, tuple[float, float]]:
    """Linear scaling to 0..255. Without a range, the finite min/max (zeros ignored)."""
    v = values.astype(np.float32, copy=False)
    if value_range is None:
        finite = v[np.isfinite(v)]
        if ignore_zero:
            finite = finite[finite != 0]
        if finite.size == 0:
            lo, hi = 0.0, 1.0
        else:
            lo, hi = float(finite.min()), float(finite.max())
    else:
        lo, hi = value_range
    if hi <= lo:
        hi = lo + 1.0
    out = (np.nan_to_num(v, nan=lo, posinf=hi, neginf=lo) - lo) * (255.0 / (hi - lo))
    return np.clip(out, 0, 255).astype(np.uint8), (lo, hi)


def apply_colormap(gray: np.ndarray, name: str) -> np.ndarray:
    """uint8 HxW -> RGB HxWx3 (``gray`` returns the input)."""
    if name == 'gray':
        return gray
    x = np.linspace(0.0, 1.0, 256)
    if name == 'jet':
        r = np.clip(1.5 - np.abs(4 * x - 3), 0, 1)
        g = np.clip(1.5 - np.abs(4 * x - 2), 0, 1)
        b = np.clip(1.5 - np.abs(4 * x - 1), 0, 1)
    else:   # turbo, polynomial approximation (Google, Apache 2.0)
        r = np.clip(0.13572138 + x * (4.61539260 + x * (-42.66032258 + x * (
            132.13108234 + x * (-152.94239396 + x * 59.28637943)))), 0, 1)
        g = np.clip(0.09140261 + x * (2.19418839 + x * (4.84296658 + x * (
            -14.18503333 + x * (4.27729857 + x * 2.82956604)))), 0, 1)
        b = np.clip(0.10667330 + x * (12.64194608 + x * (-60.58204836 + x * (
            110.36276771 + x * (-89.90310912 + x * 27.34824973)))), 0, 1)
    lut = (np.stack([r, g, b], axis=1) * 255).astype(np.uint8)
    return np.ascontiguousarray(lut[gray])


def _debayer(raw: np.ndarray, pattern: str) -> np.ndarray:
    """Half-resolution demosaicing: each 2x2 cell gives one RGB pixel."""
    h, w = raw.shape[0] // 2 * 2, raw.shape[1] // 2 * 2
    a = raw[:h, :w]
    cells = {'tl': a[0::2, 0::2], 'tr': a[0::2, 1::2], 'bl': a[1::2, 0::2], 'br': a[1::2, 1::2]}
    order = {'rggb': ('tl', ('tr', 'bl'), 'br'), 'bggr': ('br', ('tr', 'bl'), 'tl'),
             'gbrg': ('bl', ('tl', 'br'), 'tr'), 'grbg': ('tr', ('tl', 'br'), 'bl')}[pattern]
    r = cells[order[0]].astype(np.float32)
    g = (cells[order[1][0]].astype(np.float32) + cells[order[1][1]]) / 2
    b = cells[order[2]].astype(np.float32)
    return np.stack([r, g, b], axis=2)


def _yuv422(buf: np.ndarray, height: int, width: int, step: int, uyvy: bool) -> np.ndarray:
    rows = np.lib.stride_tricks.as_strided(buf, shape=(height, width * 2), strides=(step, 1))
    px = np.ascontiguousarray(rows).reshape(height, width // 2, 4).astype(np.float32)
    if uyvy:
        u, y0, v, y1 = px[..., 0], px[..., 1], px[..., 2], px[..., 3]
    else:
        y0, u, y1, v = px[..., 0], px[..., 1], px[..., 2], px[..., 3]
    y = np.stack([y0, y1], axis=2).reshape(height, width)
    u = np.repeat(u, 2, axis=1) - 128.0
    v = np.repeat(v, 2, axis=1) - 128.0
    rgb = np.stack([y + 1.402 * v, y - 0.344136 * u - 0.714136 * v, y + 1.772 * u], axis=2)
    return np.clip(rgb, 0, 255).astype(np.uint8)


def convert_image(msg, value_range: Optional[tuple[float, float]] = None,
                  colormap: str = 'gray') -> ImageFrame:
    """``sensor_msgs/Image`` (or any object with the same fields) -> :class:`ImageFrame`.

    Non-8-bit images (depth, 16-bit mono, float) are scaled to ``value_range`` or to
    their own min/max, then optionally coloured with ``colormap``.
    """
    enc = (msg.encoding or '').lower()
    h, w, step = int(msg.height), int(msg.width), int(msg.step)
    big = bool(msg.is_bigendian)
    if h == 0 or w == 0:
        raise ValueError('empty image')
    if enc in _YUV:
        buf = _bytes(msg.data)
        rgb = _yuv422(buf, h, w, step or w * 2, enc in ('yuv422', 'uyvy'))
        return ImageFrame(rgb, rgb, enc)
    if enc in _BAYER:
        dtype = 'u1' if enc.endswith('8') else 'u2'
        raw = _plane(msg.data, h, w, step, dtype, 1, big)
        rgb = _debayer(raw, enc[6:10])
        if dtype == 'u1':
            out = rgb.astype(np.uint8)
            rng = None
        else:
            out, rng = scale_to_u8(rgb, value_range or (0.0, 65535.0), ignore_zero=False)
        return ImageFrame(np.ascontiguousarray(out), raw, enc, rng)
    if enc not in _ENCODINGS:
        raise UnsupportedEncoding(f"encoding '{msg.encoding}' is not supported")
    dtype, ch = _ENCODINGS[enc]
    raw = _plane(msg.data, h, w, step, dtype, ch, big)
    rng = None
    if dtype == 'u1':
        disp = raw
    else:
        is_depth = ch == 1
        rng_in = value_range
        if rng_in is None and not is_depth and dtype == 'u2':
            rng_in = (0.0, 65535.0)
        disp, rng = scale_to_u8(raw, rng_in, ignore_zero=is_depth)
    if enc.startswith('bgr') or enc in ('8uc3', '8uc4'):
        disp = disp[:, :, [2, 1, 0] + ([3] if disp.shape[2] == 4 else [])]
    if disp.ndim == 2 and colormap != 'gray':
        disp = apply_colormap(disp, colormap)
    return ImageFrame(np.ascontiguousarray(disp), raw, enc, rng)


def compressed_kind(fmt: str) -> str:
    """``image`` (jpeg/png...) or ``depth`` (compressedDepth: 12-byte header + PNG)."""
    return 'depth' if 'compresseddepth' in (fmt or '').lower() else 'image'


def depth_png_payload(data: bytes) -> bytes:
    """Strip the ``compressedDepth`` header (format enum + 2 float quantisation params)."""
    return bytes(data[12:]) if len(data) > 12 and bytes(data[12:16]) == b'\x89PNG' else \
        bytes(data)
