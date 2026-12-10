"""Turn Photoshop brush presets (.abr) into Blender Texture Paint brushes.

Each preset becomes a brush asset in the current file. Its tip image is the brush's
mask texture (View Plane mapping, so every dab stamps the whole tip), with the
falloff curve flat so the tip alone shapes the dab. Round computed tips use the
falloff curve for hardness instead of an image.

What maps:
- Diameter, spacing, angle, roundness, flip X/Y, hardness (round tips)
- Opacity (strength), flow, paint blend mode
- Pen pressure on size (with Minimum Diameter), opacity and flow
- Angle jitter, angle following the stroke direction, scattering, color jitter

What doesn't (listed in each brush's asset description): size, roundness and count
jitter, dual brush, texture patterns, wet edges, noise, build-up, tilt and fade.
"""

import math
import os
import uuid as uuid_lib
from typing import Dict, List, NamedTuple, Tuple

import bpy
import numpy as np

from . import abr


TIP_PREFIX = "ABR Tip"
PREVIEW_SIZE = 128
LIBRARY_SUBFOLDER = "Photoshop Brushes"
CATALOG_ROOT = "Photoshop"

# Photoshop dynamics control types (brVr.bVTy).
CONTROL_OFF, CONTROL_FADE, CONTROL_PRESSURE, CONTROL_TILT = 0, 1, 2, 3
CONTROL_INITIAL_DIRECTION, CONTROL_DIRECTION = 6, 7

# Photoshop blend mode ids (new style, plus old four-letter codes) -> Brush.blend.
BLEND_MODES = {
    "normal": 'MIX', "nrml": 'MIX', "dissolve": 'MIX', "dslv": 'MIX',
    "clearenum": 'ERASE_ALPHA', "clar": 'ERASE_ALPHA',
    "darken": 'DARKEN', "drkn": 'DARKEN', "darkercolor": 'DARKEN',
    "multiply": 'MUL', "mltp": 'MUL',
    "colorburn": 'COLORBURN', "cbrn": 'COLORBURN',
    "linearburn": 'LINEARBURN',
    "lighten": 'LIGHTEN', "lghn": 'LIGHTEN', "lightercolor": 'LIGHTEN',
    "screen": 'SCREEN', "scrn": 'SCREEN',
    "colordodge": 'COLORDODGE', "cdge": 'COLORDODGE',
    "lineardodge": 'ADD',
    "overlay": 'OVERLAY', "ovrl": 'OVERLAY',
    "softlight": 'SOFTLIGHT', "sftl": 'SOFTLIGHT',
    "hardlight": 'HARDLIGHT', "hrdl": 'HARDLIGHT',
    "vividlight": 'VIVIDLIGHT', "linearlight": 'LINEARLIGHT', "pinlight": 'PINLIGHT',
    "difference": 'DIFFERENCE', "dfrn": 'DIFFERENCE',
    "exclusion": 'EXCLUSION', "xclu": 'EXCLUSION',
    "subtract": 'SUB',
    "hue": 'HUE', "h   ": 'HUE',
    "saturation": 'SATURATION', "strt": 'SATURATION',
    "color": 'COLOR', "clr ": 'COLOR',
    "luminosity": 'LUMINOSITY', "lmns": 'LUMINOSITY',
}


class BrushResult(NamedTuple):
    brush: bpy.types.Brush
    unmapped: List[str]


class ImportResult(NamedTuple):
    brushes: List[BrushResult]
    skipped: List[Tuple[str, str]]  # (preset name, reason)


# --- Descriptor access ---

def _num(value, default: float = 0.0) -> float:
    """A number from a descriptor value (plain or with a unit)."""
    if isinstance(value, abr.Unit):
        return value.value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return default


def _dyn(desc: dict, key: str) -> Tuple[int, float, float]:
    """(control type, jitter 0-1, minimum 0-1) of a dynamics entry."""
    entry = desc.get(key)
    if not isinstance(entry, dict):
        return CONTROL_OFF, 0.0, 0.0
    return int(entry.get("bVTy", 0)), _num(entry.get("jitter")) / 100.0, _num(entry.get("Mnm ")) / 100.0


def _blend_id(value) -> str:
    if isinstance(value, abr.Enum):
        value = value.value
    return str(value or "normal").lower()


# --- Tip images ---

def _resize(a: np.ndarray, height: int, width: int) -> np.ndarray:
    """Bilinear resize of a 2D array."""
    height, width = max(1, height), max(1, width)
    if a.shape == (height, width):
        return a
    ys = np.linspace(0, a.shape[0] - 1, height)
    xs = np.linspace(0, a.shape[1] - 1, width)
    y0 = np.floor(ys).astype(int)
    x0 = np.floor(xs).astype(int)
    y1 = np.minimum(y0 + 1, a.shape[0] - 1)
    x1 = np.minimum(x0 + 1, a.shape[1] - 1)
    fy = (ys - y0)[:, None]
    fx = (xs - x0)[None, :]
    top = a[y0][:, x0] * (1 - fx) + a[y0][:, x1] * fx
    bottom = a[y1][:, x0] * (1 - fx) + a[y1][:, x1] * fx
    return top * (1 - fy) + bottom * fy


def _fit_in_circle(a: np.ndarray) -> Tuple[np.ndarray, float]:
    """Pad a tip to a square whose inscribed circle holds all of it.

    Blender cuts every dab to a circle the size of the brush, while Photoshop fits the
    tip's box to the brush diameter. Returns the square and how much larger it is than
    the tip's longest side, to scale the brush size by.
    """
    h, w = a.shape
    ys, xs = np.nonzero(a > 1.0 / 255.0)
    if len(xs):
        cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
        radius = float(np.sqrt(((ys - cy) ** 2 + (xs - cx) ** 2).max())) + 1.0
    else:
        radius = max(h, w) / 2.0
    side = int(math.ceil(max(h, w, 2 * radius)))
    side += side % 2 != max(h, w) % 2  # keep the tip centered on whole pixels
    out = np.zeros((side, side), np.float32)
    top, left = (side - h) // 2, (side - w) // 2
    out[top:top + h, left:left + w] = a
    return out, side / float(max(h, w))


def _sampled_tip(tip: abr.Tip, roundness: float, flip_x: bool, flip_y: bool) -> np.ndarray:
    a = np.frombuffer(tip.pixels, np.uint8).reshape(tip.height, tip.width).astype(np.float32) / 255.0
    if flip_x:
        a = a[:, ::-1]
    if flip_y:
        a = a[::-1]
    if roundness < 0.995:
        a = _resize(a, int(round(tip.height * roundness)), tip.width)
    return a


def _computed_tip(hardness: float, roundness: float, resolution: int = 256) -> np.ndarray:
    """An elliptical tip with Photoshop-like hardness falloff."""
    coords = (np.arange(resolution) + 0.5) / resolution * 2.0 - 1.0
    x = coords[None, :]
    y = coords[:, None] / max(roundness, 0.01)
    d = np.sqrt(x * x + y * y)
    t = np.clip((d - hardness) / max(1.0 - hardness, 1e-4), 0.0, 1.0)
    a = 1.0 - t * t * (3.0 - 2.0 * t)
    a[d > 1.0] = 0.0
    return a.astype(np.float32)


def _make_image(name: str, a: np.ndarray) -> bpy.types.Image:
    """A packed image whose RGB is the tip (white = paint), bottom row first."""
    h, w = a.shape
    img = bpy.data.images.get(name)
    if img is None or tuple(img.size) != (w, h):
        if img is not None:
            bpy.data.images.remove(img)
        img = bpy.data.images.new(name, w, h, alpha=False, float_buffer=False)
    try:
        img.colorspace_settings.name = 'Non-Color'
    except TypeError:
        pass
    rgba = np.ones((h, w, 4), np.float32)
    rgba[..., :3] = a[::-1, :, None]
    img.pixels.foreach_set(rgba.ravel())
    img.update()
    img.pack()
    return img


def _make_texture(name: str, img: bpy.types.Image) -> bpy.types.ImageTexture:
    tex = bpy.data.textures.get(name)
    if tex is None or tex.type != 'IMAGE':
        tex = bpy.data.textures.new(name, 'IMAGE')
    tex.image = img
    tex.extension = 'CLIP'
    tex.use_interpolation = True
    # Brushes read a mask texture's alpha; this makes the alpha the tip's brightness.
    tex.use_alpha = False
    tex.use_calculate_alpha = True
    return tex


def _set_preview(brush: bpy.types.Brush, a: np.ndarray) -> None:
    """Asset thumbnail: the tip, light on dark."""
    size = PREVIEW_SIZE
    h, w = a.shape
    scale = (size - 8) / float(max(h, w))
    small = _resize(a, max(1, int(h * scale)), max(1, int(w * scale)))
    canvas = np.zeros((size, size), np.float32)
    sh, sw = small.shape
    top, left = (size - sh) // 2, (size - sw) // 2
    canvas[top:top + sh, left:left + sw] = small
    canvas = canvas[::-1]
    bg, fg = 0.13, 0.9
    value = bg + (fg - bg) * canvas
    rgba = np.ones((size, size, 4), np.float32)
    rgba[..., :3] = value[..., None]
    preview = brush.preview_ensure()
    preview.image_size = (size, size)
    preview.image_pixels_float.foreach_set(rgba.ravel())


# --- Curves ---

def _set_curve(mapping: bpy.types.CurveMapping, points: List[Tuple[float, float]]) -> None:
    curve = mapping.curves[0]
    while len(curve.points) > 2:
        curve.points.remove(curve.points[-1])
    while len(curve.points) < len(points):
        curve.points.new(0.5, 0.5)
    for point, (x, y) in zip(curve.points, points):
        point.location = (x, y)
        point.handle_type = 'AUTO'
    mapping.update()


def _set_hardness_falloff(brush: bpy.types.Brush, hardness: float) -> None:
    """Round tip hardness on the falloff curve (x: 0 at the edge, 1 at the center)."""
    if hardness >= 0.99:
        brush.curve_distance_falloff_preset = 'CONSTANT'
        return
    brush.curve_distance_falloff_preset = 'CUSTOM'
    inner = 1.0 - hardness
    _set_curve(brush.curve_distance_falloff, [(0.0, 0.0), (inner * 0.5, 0.5), (inner, 1.0), (1.0, 1.0)])


# --- Brushes ---

def _apply_preset(brush: bpy.types.Brush, desc: dict, tips: Dict[str, abr.Tip],
                  tip_cache: Dict[str, Tuple[bpy.types.Texture, np.ndarray, float]]) -> List[str]:
    """Map one preset's settings onto a brush. Returns the settings that didn't map."""
    unmapped: List[str] = []
    tip_desc = desc.get("Brsh") or {}
    tip_class = tip_desc.get("_class", "")

    diameter = _num(tip_desc.get("Dmtr"), 30.0)
    spacing = _num(tip_desc.get("Spcn"), 25.0)
    angle = math.radians(_num(tip_desc.get("Angl")))
    roundness = _num(tip_desc.get("Rndn"), 100.0) / 100.0
    hardness = _num(tip_desc.get("Hrdn"), 100.0) / 100.0
    flip_x = bool(tip_desc.get("flipX")) ^ bool(desc.get("flipX"))
    flip_y = bool(tip_desc.get("flipY")) ^ bool(desc.get("flipY"))
    use_spacing = tip_desc.get("Intr", True)

    # Tip shape.
    size_scale = 1.0
    if tip_class == "sampledBrush":
        tip = tips.get(tip_desc.get("sampledData", ""))
        if tip is None:
            raise abr.AbrError("its tip image is missing from the file")
        key = f"{tip.uuid}|{roundness:.3f}|{flip_x}|{flip_y}"
        if key not in tip_cache:
            a, scale = _fit_in_circle(_sampled_tip(tip, roundness, flip_x, flip_y))
            name = f"{TIP_PREFIX} {tip.uuid[:8]}" + ("" if key.endswith("|1.000|False|False") else f" {len(tip_cache)}")
            tex = _make_texture(name, _make_image(name, a))
            tip_cache[key] = (tex, a, scale)
        tex, a, size_scale = tip_cache[key]
        brush.mask_texture = tex
        brush.curve_distance_falloff_preset = 'CONSTANT'
    elif roundness < 0.995:
        a = _computed_tip(hardness, roundness)
        name = f"{TIP_PREFIX} {brush.name}"
        brush.mask_texture = _make_texture(name, _make_image(name, a))
        brush.curve_distance_falloff_preset = 'CONSTANT'
    else:
        a = _computed_tip(hardness, 1.0, PREVIEW_SIZE)
        brush.mask_texture = None
        _set_hardness_falloff(brush, hardness)

    slot = brush.mask_texture_slot
    if brush.mask_texture is not None:
        slot.mask_map_mode = 'VIEW_PLANE'
        slot.angle = angle % (2 * math.pi)

    brush.size = max(1, min(10000, int(round(diameter * size_scale))))
    brush.stroke_method = 'SPACE'
    brush.spacing = max(1, min(1000, int(round(spacing)))) if use_spacing else 25

    # Opacity, flow and blend mode live in the tool options.
    tool = desc.get("toolOptions") or {}
    brush.strength = _num(tool.get("Opct"), 100.0) / 100.0
    brush.flow = _num(tool.get("flow"), 100.0) / 100.0
    blend = BLEND_MODES.get(_blend_id(tool.get("Md  ")))
    if blend:
        brush.blend = blend
    else:
        brush.blend = 'MIX'
        unmapped.append(f"blend mode {_blend_id(tool.get('Md  '))}")

    # Shape dynamics.
    brush.use_pressure_size = False
    brush.use_pressure_strength = False
    brush.use_pressure_jitter = False
    brush.jitter = 0.0
    slot.use_rake = False
    slot.use_random = False
    if desc.get("useTipDynamics"):
        control, jitter, _ = _dyn(desc, "szVr")
        if control == CONTROL_PRESSURE:
            brush.use_pressure_size = True
            minimum = _num(desc.get("minimumDiameter")) / 100.0
            _set_curve(brush.curve_size, [(0.0, minimum), (1.0, 1.0)])
        elif control != CONTROL_OFF:
            unmapped.append("size control (only pen pressure maps)")
        if jitter > 0:
            unmapped.append(f"size jitter {jitter:.0%}")

        control, jitter, _ = _dyn(desc, "angleDynamics")
        if control in (CONTROL_DIRECTION, CONTROL_INITIAL_DIRECTION):
            if brush.mask_texture is not None:
                slot.use_rake = True
        elif control != CONTROL_OFF:
            unmapped.append("angle control (only direction maps)")
        if jitter > 0 and brush.mask_texture is not None:
            slot.use_random = True
            slot.random_angle = min(2 * math.pi, jitter * 2 * math.pi)

        control, jitter, _ = _dyn(desc, "roundnessDynamics")
        if control != CONTROL_OFF or jitter > 0:
            unmapped.append("roundness jitter")

    # Scattering.
    if desc.get("useScatter"):
        control, jitter, _ = _dyn(desc, "scatterDynamics")
        brush.jitter_unit = 'BRUSH'
        brush.jitter = min(1000.0, jitter)
        brush.use_pressure_jitter = control == CONTROL_PRESSURE
        if _num(desc.get("Cnt "), 1.0) > 1.0 or _dyn(desc, "countDynamics")[1] > 0:
            unmapped.append("scatter count")

    # Transfer.
    if desc.get("usePaintDynamics"):
        for key, label in (("opVr", "opacity"), ("prVr", "flow")):
            control, jitter, _ = _dyn(desc, key)
            if control == CONTROL_PRESSURE:
                brush.use_pressure_strength = True
            elif control != CONTROL_OFF:
                unmapped.append(f"{label} control (only pen pressure maps)")
            if jitter > 0:
                unmapped.append(f"{label} jitter {jitter:.0%}")

    # Color dynamics.
    brush.use_color_jitter = False
    if desc.get("useColorDynamics"):
        hue = _num(desc.get("H   ")) / 100.0
        sat = _num(desc.get("Strt")) / 100.0
        val = _num(desc.get("Brgh")) / 100.0
        if hue or sat or val:
            brush.use_color_jitter = True
            brush.hue_jitter, brush.saturation_jitter, brush.value_jitter = hue, sat, val
        if _dyn(desc, "clVr")[1] > 0:
            unmapped.append("foreground/background jitter")
        if _num(desc.get("purity")):
            unmapped.append("purity")

    # Options Blender has no match for.
    if (desc.get("dualBrush") or {}).get("useDualBrush"):
        unmapped.append("dual brush")
    if desc.get("useTexture"):
        pattern = (desc.get("Txtr") or {}).get("Nm  ", "")
        unmapped.append(f"texture {pattern}".strip())
    if (desc.get("brushGroup") or {}).get("useBrushGroup"):
        unmapped.append("brush group")
    for key, label in (("Wtdg", "wet edges"), ("Nose", "noise"), ("Rpt ", "build-up")):
        if desc.get(key):
            unmapped.append(label)

    _set_preview(brush, a)
    return unmapped


def import_file(path: str, prefix: str = "") -> ImportResult:
    """Create a brush asset in the current file for every preset in an .abr file."""
    data = abr.read_abr(path)
    results: List[BrushResult] = []
    skipped: List[Tuple[str, str]] = []
    tip_cache: Dict[str, Tuple[bpy.types.Texture, np.ndarray, float]] = {}

    for preset in data.presets:
        tip_class = (preset.descriptor.get("Brsh") or {}).get("_class")
        if tip_class not in ("sampledBrush", "computedBrush"):
            skipped.append((preset.name, f"unsupported tip type {tip_class}"))
            continue
        brush = bpy.data.brushes.new(prefix + preset.name, mode='TEXTURE_PAINT')
        try:
            unmapped = _apply_preset(brush, preset.descriptor, data.tips, tip_cache)
        except (abr.AbrError, ValueError) as exc:
            bpy.data.brushes.remove(brush)
            skipped.append((preset.name, str(exc)))
            continue
        brush.asset_mark()
        asset = brush.asset_data
        asset.description = (
            f"From {os.path.basename(path)}."
            + (f" Not carried over: {', '.join(unmapped)}." if unmapped else "")
        )
        asset.tags.new("Photoshop", skip_if_exists=True)
        results.append(BrushResult(brush, unmapped))
    return ImportResult(results, skipped)


# --- Asset libraries ---

def library_items(_self=None, context=None):
    items = [('CURRENT_FILE', "Current File", "Keep the brushes in this .blend file only")]
    for lib in bpy.context.preferences.filepaths.asset_libraries:
        items.append((lib.name, lib.name, f"Save to the '{lib.name}' asset library ({lib.path})"))
    return items


def _ensure_catalog(library_dir: str, catalog_path: str) -> str:
    """The UUID of a catalog in a library's catalog file, adding the catalog if needed."""
    cats = os.path.join(library_dir, "blender_assets.cats.txt")
    lines: List[str] = []
    if os.path.exists(cats):
        with open(cats, encoding="utf-8") as f:
            lines = f.read().splitlines()
    for line in lines:
        parts = line.split(":")
        if len(parts) >= 3 and not line.startswith("#") and parts[1] == catalog_path:
            return parts[0]

    # Parent catalogs are implied by the path, but Blender shows them better when listed.
    new_lines = []
    known = {line.split(":")[1] for line in lines if line.count(":") >= 2 and not line.startswith("#")}
    segments = catalog_path.split("/")
    catalog_id = ""
    for depth in range(1, len(segments) + 1):
        path = "/".join(segments[:depth])
        if path in known:
            continue
        cid = str(uuid_lib.uuid4())
        new_lines.append(f"{cid}:{path}:{path.replace('/', '-')}")
        if depth == len(segments):
            catalog_id = cid
    if not lines:
        lines = [
            "# This is an Asset Catalog Definition file for Blender.",
            "#",
            "# Empty lines and lines starting with `#` will be ignored.",
            "# The first non-ignored line should be the version indicator.",
            "# Other lines are of the format \"UUID:catalog/path/for/assets:simple catalog name\"",
            "",
            "VERSION 1",
            "",
        ]
    with open(cats, "w", encoding="utf-8") as f:
        f.write("\n".join(lines + new_lines) + "\n")
    return catalog_id


def save_to_library(brushes: List[bpy.types.Brush], library_name: str, set_name: str) -> str:
    """Write the brushes (with their tips) to <library>/Photoshop Brushes/<set>.blend."""
    lib = bpy.context.preferences.filepaths.asset_libraries.get(library_name)
    if lib is None:
        raise RuntimeError(f"No asset library named '{library_name}'")
    library_dir = bpy.path.abspath(lib.path)
    folder = os.path.join(library_dir, LIBRARY_SUBFOLDER)
    os.makedirs(folder, exist_ok=True)
    catalog_id = _ensure_catalog(library_dir, f"{CATALOG_ROOT}/{set_name}")
    for brush in brushes:
        brush.asset_data.catalog_id = catalog_id
    path = os.path.join(folder, bpy.path.clean_name(set_name) + ".blend")
    bpy.data.libraries.write(path, set(brushes), path_remap='NONE', fake_user=True, compress=True)
    return path


def remove_brushes(brushes: List[bpy.types.Brush]) -> None:
    """Remove brushes and the tip textures and images only they used."""
    textures = {b.mask_texture for b in brushes if b.mask_texture}
    for brush in brushes:
        bpy.data.brushes.remove(brush)
    for tex in textures:
        if tex.users == 0:
            img = tex.image
            bpy.data.textures.remove(tex)
            if img is not None and img.users == 0:
                bpy.data.images.remove(img)


def activate_brush(context, brush_name: str, library_name: str = "", blend_path: str = "") -> bool:
    """Make a brush asset the active Texture Paint brush. False if Blender couldn't (yet)."""
    if context.mode != 'PAINT_TEXTURE':
        return False
    try:
        if library_name and blend_path:
            lib = context.preferences.filepaths.asset_libraries[library_name]
            rel = os.path.relpath(blend_path, bpy.path.abspath(lib.path)).replace(os.sep, "/")
            result = bpy.ops.brush.asset_activate(
                asset_library_type='CUSTOM', asset_library_identifier=library_name,
                relative_asset_identifier=f"{rel}/Brush/{brush_name}",
            )
        else:
            result = bpy.ops.brush.asset_activate(
                asset_library_type='LOCAL', relative_asset_identifier=f"Brush/{brush_name}",
            )
    except (RuntimeError, KeyError):
        return False
    return 'FINISHED' in result


def activate_brush_later(brush_name: str, library_name: str, blend_path: str, tries: int = 40) -> None:
    """Keep trying to activate a brush from a library Blender is still reading (a new file)."""
    def attempt():
        nonlocal tries
        tries -= 1
        context = bpy.context
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type != 'VIEW_3D':
                    continue
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                with context.temp_override(window=window, area=area, region=region):
                    if bpy.context.mode != 'PAINT_TEXTURE':
                        return None
                    if activate_brush(bpy.context, brush_name, library_name, blend_path):
                        return None
                break
        return 0.25 if tries > 0 else None

    bpy.app.timers.register(attempt, first_interval=0.25)
