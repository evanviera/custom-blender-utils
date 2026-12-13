"""A layered Photoshop (PSD) writer in numpy, for Export Matte Painting.

Writes RGB documents, 8 or 16 bits per channel, with any number of RGBA layers
(straight alpha, bottom layer first). Layer channels are compressed the way
Photoshop compresses 16-bit layers, ZIP with prediction (zlib over each row's
differences); the flattened composite, which apps such as Finder and Preview read
instead of the layers, is stored raw, the form every PSD reader understands.

Layers are added one at a time and compressed straight away, so only one layer's
pixels are in memory at once (plus the composite being built).

The document carries an ICC profile, sRGB unless another is given: without one,
readers guess, and Krita takes untagged 16-bit color as linear.
"""

import struct
import zlib
from typing import List, NamedTuple, Optional

import numpy as np

MAX_SIZE = 30000  # PSD's limit on each side (larger needs PSB)
ZIP_LEVEL = 4


def _s15f16(*values) -> bytes:
    return b"".join(struct.pack(">i", int(round(v * 65536))) for v in values)


def srgb_icc() -> bytes:
    """A minimal ICC v2 display profile for sRGB (IEC 61966-2.1): its primaries, adapted to D50 as
    ICC requires, and its tone curve as a 1024-entry table."""
    x = np.linspace(0.0, 1.0, 1024)
    curve = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
    curv = b"curv\0\0\0\0" + struct.pack(">I", 1024) + np.rint(curve * 65535).astype(">u2").tobytes()
    text = b"sRGB IEC61966-2.1"
    desc = (b"desc\0\0\0\0" + struct.pack(">I", len(text) + 1) + text + b"\0"
            + struct.pack(">II", 0, 0) + struct.pack(">HB", 0, 0) + b"\0" * 67)
    cprt = b"text\0\0\0\0" + b"No copyright, use freely\0"

    def xyz(*v):
        return b"XYZ \0\0\0\0" + _s15f16(*v)

    tags = [
        (b"desc", desc), (b"cprt", cprt),
        (b"wtpt", xyz(0.9505, 1.0, 1.0890)),
        (b"rXYZ", xyz(0.4360747, 0.2225045, 0.0139322)),
        (b"gXYZ", xyz(0.3850649, 0.7168786, 0.0971045)),
        (b"bXYZ", xyz(0.1430804, 0.0606169, 0.7141733)),
        (b"rTRC", curv), (b"gTRC", curv), (b"bTRC", curv),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table, data, placed = [], b"", {}
    for sig, body in tags:
        if body not in placed:  # the three curves share one copy
            placed[body] = offset + len(data)
            data += body + b"\0" * (-len(body) % 4)
        table.append(struct.pack(">4sII", sig, placed[body], len(body)))
    size = offset + len(data)
    header = (struct.pack(">I4sI4s4s4s", size, b"\0" * 4, 0x02100000, b"mntr", b"RGB ", b"XYZ ")
              + struct.pack(">6H", 2026, 1, 1, 0, 0, 0) + b"acsp"
              + b"\0" * 28  # platform, flags, manufacturer, model, attributes, rendering intent
              + _s15f16(0.9642, 1.0, 0.8249)  # the PCS illuminant, D50
              + b"\0" * 48)  # creator, profile ID, reserved
    assert len(header) == 128
    return header + struct.pack(">I", len(tags)) + b"".join(table) + data


class _Layer(NamedTuple):
    name: str
    bounds: tuple       # top, left, bottom, right
    channels: list      # (channel id, compressed bytes with their compression field)
    visible: bool
    opacity: int


def _pascal_name(name: str) -> bytes:
    """A layer's legacy name: a Pascal string padded to a multiple of 4 bytes, length byte included."""
    raw = name.encode("mac_roman", "replace")[:255]
    data = bytes([len(raw)]) + raw
    return data + b"\0" * (-len(data) % 4)


def _unicode_name(name: str) -> bytes:
    """The 'luni' block: the layer's full name in UTF-16 (the legacy one can't hold every character)."""
    utf16 = name.encode("utf-16-be")
    body = struct.pack(">I", len(utf16) // 2) + utf16
    body += b"\0" * (len(body) % 2)
    return b"8BIMluni" + struct.pack(">I", len(body)) + body


def _zip_predicted(plane: np.ndarray) -> bytes:
    """Compression 3: each row as differences from the pixel to its left, big-endian, then zlib."""
    diff = np.empty_like(plane)
    diff[:, 0] = plane[:, 0]
    np.subtract(plane[:, 1:], plane[:, :-1], out=diff[:, 1:])  # wraps around, as the format expects
    data = diff.astype(">u2" if plane.dtype == np.uint16 else np.uint8, copy=False).tobytes()
    return struct.pack(">H", 3) + zlib.compress(data, ZIP_LEVEL)


class PSDWriter:
    """Build a PSD layer by layer, then write it.

    pixels passed to add_layer are float arrays (height, width, 4) in 0-1, top row first,
    straight (not premultiplied) alpha, already in the colors to show (display-referred)."""

    def __init__(self, width: int, height: int, depth: int = 16):
        if not (0 < width <= MAX_SIZE and 0 < height <= MAX_SIZE):
            raise ValueError(f"{width}x{height} px is over Photoshop's {MAX_SIZE} px limit for a PSD")
        if depth not in (8, 16):
            raise ValueError("depth must be 8 or 16")
        self.width, self.height, self.depth = width, height, depth
        self.max_value = 65535 if depth == 16 else 255
        self.dtype = np.uint16 if depth == 16 else np.uint8
        self.layers: List[_Layer] = []
        # The flattened image: visible layers composited over white, as Photoshop shows them.
        self.composite = np.ones((height, width, 3), np.float32)

    def _quantize(self, plane: np.ndarray) -> np.ndarray:
        return np.rint(np.clip(plane, 0.0, 1.0) * self.max_value).astype(self.dtype)

    def add_layer(self, name: str, pixels: np.ndarray, visible: bool = True, opacity: float = 1.0) -> None:
        """Add a layer on top of those added so far."""
        if pixels.shape != (self.height, self.width, 4):
            raise ValueError(f"layer {name!r} is {pixels.shape[1]}x{pixels.shape[0]} px, "
                             f"the document {self.width}x{self.height}")
        alpha = pixels[..., 3]
        if visible:
            a = (alpha * opacity)[..., None]
            self.composite *= 1.0 - a
            self.composite += pixels[..., :3] * a

        # Store only the pixels the layer covers.
        rows = np.flatnonzero(alpha.max(axis=1) > 0)
        cols = np.flatnonzero(alpha.max(axis=0) > 0)
        channels = []
        if len(rows) == 0:
            bounds = (0, 0, 0, 0)
            for cid in (-1, 0, 1, 2):
                channels.append((cid, struct.pack(">H", 0)))  # raw, no pixels
        else:
            top, bottom, left, right = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
            bounds = (int(top), int(left), int(bottom), int(right))
            crop = pixels[top:bottom, left:right]
            for cid, index in ((-1, 3), (0, 0), (1, 1), (2, 2)):
                channels.append((cid, _zip_predicted(self._quantize(crop[..., index]))))
        self.layers.append(_Layer(name, bounds, channels, visible, int(round(np.clip(opacity, 0, 1) * 255))))

    def _layer_info(self) -> bytes:
        records, data = [], []
        for layer in self.layers:
            extra = struct.pack(">I", 0)        # no layer mask
            extra += struct.pack(">I", 0)       # no blending ranges
            extra += _pascal_name(layer.name)
            extra += _unicode_name(layer.name)
            flags = 0 if layer.visible else 2
            record = struct.pack(">4i", *layer.bounds)
            record += struct.pack(">H", len(layer.channels))
            for cid, payload in layer.channels:
                record += struct.pack(">hI", cid, len(payload))
            record += b"8BIMnorm" + struct.pack(">BBBB", layer.opacity, 0, flags, 0)
            record += struct.pack(">I", len(extra)) + extra
            records.append(record)
            data.extend(payload for _cid, payload in layer.channels)
        body = struct.pack(">h", len(self.layers)) + b"".join(records) + b"".join(data)
        body += b"\0" * (-len(body) % 4)
        return struct.pack(">I", len(body)) + body

    def write(self, path: str, resolution_dpi: Optional[float] = None, icc: Optional[bytes] = None) -> None:
        """Write the document; icc is the profile its colors are in (sRGB if not given)."""
        def resource(rid: int, data: bytes) -> bytes:
            return (b"8BIM" + struct.pack(">H", rid) + b"\0\0" + struct.pack(">I", len(data))
                    + data + b"\0" * (len(data) % 2))

        resources = resource(1039, icc or srgb_icc())  # ICC profile
        if resolution_dpi:
            # ResolutionInfo: pixels per inch as 16.16 fixed point, horizontal and vertical.
            fixed = int(round(resolution_dpi * 65536))
            resources += resource(1005, struct.pack(">IHHIHH", fixed, 1, 1, fixed, 1, 1))

        layer_section = self._layer_info() + struct.pack(">I", 0)  # (no global layer mask)
        with open(path, "wb") as f:
            f.write(b"8BPS" + struct.pack(">H6xHIIHH", 1, 3, self.height, self.width, self.depth, 3))
            f.write(struct.pack(">I", 0))                       # no color mode data
            f.write(struct.pack(">I", len(resources)) + resources)
            f.write(struct.pack(">I", len(layer_section)) + layer_section)
            f.write(struct.pack(">H", 0))                       # composite, raw
            big_endian = ">u2" if self.depth == 16 else np.uint8
            for c in range(3):
                f.write(self._quantize(self.composite[..., c]).astype(big_endian, copy=False).tobytes())
