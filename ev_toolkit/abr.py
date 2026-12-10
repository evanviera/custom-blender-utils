"""Reader for Photoshop brush files (.abr), version 6+ (Photoshop 7 through current).

Pure Python, no bpy: it can be tested outside Blender.

An .abr file is a list of tagged sections:
- samp: the sampled brush tips, grayscale images keyed by a UUID.
- patt: patterns, used by brushes with the Texture option (not read here).
- desc: an action descriptor holding every preset: name, tip settings, dynamics.
- phry: the folder hierarchy of the presets (not read here).

`read_abr(path)` returns an AbrFile with the tips and the presets.
"""

import struct
from typing import Any, Dict, List, NamedTuple, Optional


class AbrError(Exception):
    pass


class Tip(NamedTuple):
    uuid: str
    width: int
    height: int
    pixels: bytes  # 8-bit, row-major, top row first; 255 = full paint


class Preset(NamedTuple):
    name: str
    descriptor: Dict[str, Any]  # the preset's raw descriptor, keys as in the file


class AbrFile(NamedTuple):
    version: int
    tips: Dict[str, Tip]
    presets: List[Preset]


# --- Binary helpers ---

class _Reader:
    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise AbrError("unexpected end of file")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack(">H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def i32(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def i64(self) -> int:
        return struct.unpack(">q", self.take(8))[0]

    def f64(self) -> float:
        return struct.unpack(">d", self.take(8))[0]

    def key(self) -> str:
        """A descriptor key: a length, or 0 then a four-character code."""
        n = self.u32()
        return self.take(n or 4).decode("latin-1").rstrip("\0")

    def unicode(self) -> str:
        n = self.u32()
        return self.take(n * 2).decode("utf-16-be", "replace").rstrip("\0")

    def pascal(self) -> str:
        n = self.u8()
        return self.take(n).decode("latin-1")


# --- Action descriptors ---

class Unit(NamedTuple):
    unit: str  # '#Prc' percent, '#Pxl' pixels, '#Ang' degrees, ...
    value: float


class Enum(NamedTuple):
    type: str
    value: str


def _read_descriptor(r: _Reader) -> Dict[str, Any]:
    r.unicode()  # class display name
    out = {"_class": r.key()}
    for _ in range(r.u32()):
        key = r.key()
        out[key] = _read_value(r, r.take(4).decode("latin-1"))
    return out


def _read_value(r: _Reader, kind: str) -> Any:
    if kind in ("Objc", "GlbO"):
        return _read_descriptor(r)
    if kind == "VlLs":
        return [_read_value(r, r.take(4).decode("latin-1")) for _ in range(r.u32())]
    if kind == "doub":
        return r.f64()
    if kind == "UntF":
        unit = r.take(4).decode("latin-1")
        return Unit(unit, r.f64())
    if kind == "UnFl":
        unit = r.take(4).decode("latin-1")
        return [Unit(unit, r.f64()) for _ in range(r.u32())]
    if kind == "TEXT":
        return r.unicode()
    if kind == "enum":
        return Enum(r.key(), r.key())
    if kind == "long":
        return r.i32()
    if kind == "comp":
        return r.i64()
    if kind == "bool":
        return bool(r.u8())
    if kind in ("type", "GlbC"):
        r.unicode()
        return r.key()
    if kind in ("alis", "tdta", "Pth "):
        return r.take(r.u32())
    if kind == "obj ":
        return _read_reference(r)
    if kind == "ObAr":
        return _read_object_array(r)
    raise AbrError(f"unknown descriptor value type {kind!r}")


def _read_reference(r: _Reader) -> list:
    items = []
    for _ in range(r.u32()):
        form = r.take(4).decode("latin-1")
        if form == "prop":
            r.unicode(); items.append((form, r.key(), r.key()))
        elif form == "Clss":
            r.unicode(); items.append((form, r.key()))
        elif form == "Enmr":
            r.unicode(); items.append((form, r.key(), r.key(), r.key()))
        elif form == "rele":
            r.unicode(); items.append((form, r.key(), r.u32()))
        elif form in ("Idnt", "indx"):
            items.append((form, r.u32()))
        elif form == "name":
            r.unicode(); items.append((form, r.key(), r.unicode()))
        else:
            raise AbrError(f"unknown reference form {form!r}")
    return items


def _read_object_array(r: _Reader) -> Dict[str, Any]:
    count = r.u32()
    r.unicode()
    out = {"_class": r.key(), "_count": count}
    for _ in range(r.u32()):
        key = r.key()
        kind = r.take(4).decode("latin-1")
        if kind == "UnFl":
            unit = r.take(4).decode("latin-1")
            out[key] = [Unit(unit, r.f64()) for _ in range(r.u32())]
        else:
            out[key] = _read_value(r, kind)
    return out


# --- Sampled tips ---

def _unpack_bits(r: _Reader, size: int) -> bytes:
    """PackBits decompression of one scanline into `size` bytes."""
    out = bytearray()
    while len(out) < size:
        n = r.u8()
        if n < 128:
            out += r.take(n + 1)
        elif n > 128:
            out += r.take(1) * (257 - n)
        # 128 is a no-op
    return bytes(out[:size])


def _read_tip(r: _Reader, end: int) -> Optional[Tip]:
    uuid = r.pascal()
    # 264 bytes of header we don't need (a bounding box Photoshop doesn't use, padding).
    r.pos += 264
    top, left, bottom, right = r.i32(), r.i32(), r.i32(), r.i32()
    depth = r.u16()
    compression = r.u8()
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0 or depth not in (8, 16):
        return None
    bpp = depth // 8
    row = width * bpp
    if compression == 0:
        raw = r.take(row * height)
    else:
        if depth != 8:
            return None  # RLE is only used for 8-bit tips
        counts = [r.u16() for _ in range(height)]
        raw = bytearray()
        for count in counts:
            line_end = r.pos + count
            raw += _unpack_bits(r, row)
            r.pos = line_end
        raw = bytes(raw)
    if bpp == 2:
        raw = bytes(raw[i] for i in range(0, len(raw), 2))  # keep the high byte
    if r.pos > end:
        raise AbrError(f"tip {uuid} overruns its block")
    return Tip(uuid, width, height, raw)


def _read_samples(data: bytes, start: int, end: int) -> Dict[str, Tip]:
    tips = {}
    pos = start
    while pos + 4 <= end:
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        block_end = pos + 4 + size
        try:
            tip = _read_tip(_Reader(data, pos + 4), block_end)
        except AbrError:
            tip = None
        if tip:
            tips[tip.uuid] = tip
        pos = block_end
        while pos % 4:
            pos += 1
    return tips


# --- File ---

def read_abr(path: str) -> AbrFile:
    with open(path, "rb") as f:
        data = f.read()
    r = _Reader(data)
    version = r.u16()
    if version < 6:
        raise AbrError(
            f"This is an old-format brush file (version {version}). Open it in Photoshop and "
            "export the brushes again to get a current .abr file."
        )
    r.u16()  # subversion

    tips: Dict[str, Tip] = {}
    presets: List[Preset] = []
    while r.pos + 12 <= len(data):
        if r.take(4) != b"8BIM":
            break
        tag = r.take(4)
        length = r.u32()
        start, end = r.pos, r.pos + length
        if tag == b"samp":
            tips.update(_read_samples(data, start, end))
        elif tag == b"desc":
            dr = _Reader(data, start + 4)  # skip the descriptor version
            desc = _read_descriptor(dr)
            for item in desc.get("Brsh", []):
                if isinstance(item, dict):
                    presets.append(Preset(item.get("Nm  ", "Brush"), item))
        r.pos = end
        while r.pos % 4:
            r.pos += 1
    return AbrFile(version, tips, presets)
