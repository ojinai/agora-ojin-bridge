"""Pixel and image helpers (numpy only, no SDK): RGB <-> I420 and a minimal PNG writer.

Agora's YUV video sender takes I420 (planar Y, U, V; U and V at half resolution), so Ojin's RGB frames are converted
here (BT.601 limited range). The viewer converts received I420 back to RGB to save snapshots.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import numpy as np


def even_crop(rgb: np.ndarray) -> np.ndarray:
    h, w = rgb.shape[:2]
    return rgb[: h - h % 2, : w - w % 2]


def downscale(rgb: np.ndarray, k: int) -> np.ndarray:
    """Cheap nearest-neighbour decimation by an integer factor (CPU is tight under amd64 emulation)."""
    return rgb if k <= 1 else rgb[::k, ::k]


def prepare_rgb(rgb: bytes, width: int, height: int, k: int = 1) -> tuple[np.ndarray, int, int]:
    """Raw RGB24 bytes -> (array, w, h) decimated by `k` and cropped to even dimensions."""
    arr = np.frombuffer(rgb, dtype=np.uint8, count=width * height * 3).reshape(height, width, 3)
    arr = even_crop(downscale(arr, k))
    return arr, arr.shape[1], arr.shape[0]


def rgb_to_i420(arr: np.ndarray) -> bytearray:
    """(h, w, 3) uint8 RGB with even h, w -> I420 bytes of length w*h*3/2 (Y plane, then U, then V)."""
    h, w = arr.shape[:2]
    if h % 2 or w % 2:
        raise ValueError("I420 needs even dimensions")
    f = arr.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = 16 + 0.257 * r + 0.504 * g + 0.098 * b
    u = 128 - 0.148 * r - 0.291 * g + 0.439 * b
    v = 128 + 0.439 * r - 0.368 * g - 0.071 * b

    def sub(p: np.ndarray) -> np.ndarray:
        return (p[0::2, 0::2] + p[1::2, 0::2] + p[0::2, 1::2] + p[1::2, 1::2]) / 4

    out = np.concatenate([y.ravel(), sub(u).ravel(), sub(v).ravel()])
    return bytearray(np.clip(out + 0.5, 0, 255).astype(np.uint8).tobytes())


def _plane(buf: bytes, stride: int, rows: int, width: int) -> np.ndarray:
    return np.frombuffer(buf, dtype=np.uint8, count=stride * rows).reshape(rows, stride)[:, :width]


def i420_to_rgb(
    y: bytes, u: bytes, v: bytes, width: int, height: int, y_stride: int = 0, u_stride: int = 0, v_stride: int = 0
) -> np.ndarray:
    """Planar I420 (with optional row strides) -> (h, w, 3) uint8 RGB."""
    y_stride, u_stride, v_stride = y_stride or width, u_stride or width // 2, v_stride or width // 2
    yp = _plane(y, y_stride, height, width).astype(np.float32) - 16
    cw, ch = (width + 1) // 2, (height + 1) // 2
    up = (
        np.repeat(np.repeat(_plane(u, u_stride, ch, cw), 2, axis=0), 2, axis=1)[:height, :width].astype(np.float32)
        - 128
    )
    vp = (
        np.repeat(np.repeat(_plane(v, v_stride, ch, cw), 2, axis=0), 2, axis=1)[:height, :width].astype(np.float32)
        - 128
    )
    r = 1.164 * yp + 1.596 * vp
    g = 1.164 * yp - 0.392 * up - 0.813 * vp
    b = 1.164 * yp + 2.017 * up
    return np.clip(np.stack([r, g, b], axis=-1) + 0.5, 0, 255).astype(np.uint8)


def write_png(path: Path, rgb: np.ndarray) -> None:
    h, w = rgb.shape[:2]
    raw = b"".join(b"\x00" + rgb[row].tobytes() for row in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    Path(path).write_bytes(png)
