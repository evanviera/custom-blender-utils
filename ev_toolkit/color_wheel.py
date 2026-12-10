"""A Photoshop-style color panel drawn over the canvas in Texture Paint.

Foreground/background swatches, H/S/B sliders, and a hue ring around a fixed
saturation/brightness triangle (pure hue on the right, white top left, black
bottom left), as in Photoshop's Color panel with the Color Wheel option.

Placement (preferences):
- In the Sidebar (default): drawn inside the Color panel of the sidebar's EV Paint
  tab, sized to the sidebar's width. The panel reserves the space; a draw handler
  on the sidebar region paints the wheel there. It collapses, scrolls and hides
  with that panel. Blender doesn't tell Python where a panel is, so the position
  comes from the panel being first in its tab and from measured layout margins.
- Floating: over the canvas, with a title bar to drag it by and an arrow that
  collapses it to a small swatch bar.
F6 hides it either way.

Clicks reach it through keymap items ahead of the paint stroke (canvas) and in
the editor's generic keymap (sidebar): the operator returns PASS_THROUGH when
the click is not on the wheel, so painting and the sidebar are unaffected.

H, S and B are those of the display (sRGB) color, as in Photoshop; Blender keeps
paint colors scene-linear, so they are converted both ways.
"""

import colorsys
import math
from typing import Dict, Optional, Tuple

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader


# Base sizes in pixels at 100% interface scale.
BASE_WIDTH = 230
PAD = 10
ROW_H = 22
SWATCH = 26
LABEL_W = 14
VALUE_W = 46
BAR_H = 8
HEADER_H = 20
COLLAPSED_W = 110
RING = 0.14  # ring thickness as a fraction of the wheel radius
DEFAULT_OFFSET = (110.0, 60.0)  # from the canvas top right, left of the navigation gizmo

BG_COLOR = (0.17, 0.17, 0.17, 0.94)
FIELD_COLOR = (0.11, 0.11, 0.11, 1.0)
HEADER_COLOR = (0.22, 0.22, 0.22, 0.96)
TEXT_COLOR = (0.85, 0.85, 0.85, 1.0)
OUTLINE = (0.05, 0.05, 0.05, 1.0)


class _State:
    hsv = (0.0, 0.0, 0.0)
    last_rgb: Optional[Tuple[float, float, float]] = None
    offset: Optional[Tuple[float, float]] = None  # (from right, from top), unscaled pixels
    collapsed = False  # used only when the preferences can't be read


state = _State()
_handlers = []

# Sidebar regions (by pointer) whose Color panel drew in the current redraw, and
# those showing the wheel after their last redraw (so clicks know it's there).
_panel_drawn = set()
_panel_open = set()


# --- Preferences ---

def _prefs(context):
    from . import preferences
    return preferences.get_prefs(context)


def _scale(context) -> float:
    prefs = _prefs(context)
    return context.preferences.system.ui_scale * (prefs.paint_wheel_scale if prefs else 1.0)


def _offset(context) -> Tuple[float, float]:
    if state.offset is None:
        prefs = _prefs(context)
        state.offset = tuple(prefs.paint_wheel_offset) if prefs else DEFAULT_OFFSET
    return state.offset


def in_sidebar(context) -> bool:
    prefs = _prefs(context)
    return prefs is None or prefs.paint_wheel_placement == 'SIDEBAR'


def _widget_unit(context) -> float:
    system = context.preferences.system
    return round(18 * system.ui_scale) + 2 * system.pixel_size


def sidebar_frame(context, region) -> Tuple[float, float, float]:
    """(left, top, width) of the first panel's content in a sidebar region, in region
    pixels, top measured down from the top of the panel list (view y = 0).

    Measured in Blender 5.2 with the panel first in a tabbed sidebar; linear in the
    interface scale, with a part that follows the display's pixel size."""
    system = context.preferences.system
    u, px = system.ui_scale, system.pixel_size
    left = 8 * px + 10 * u
    right = 3.5 * px + 34 * u
    top = 6 * px + 30 * u
    return left, top, max(1.0, region.width - left - right)


def sidebar_height(context, region=None) -> float:
    """Space the sidebar Color panel reserves for the wheel."""
    return Layout(context, region or context.region, sidebar=True).h


def note_panel_drawn(context) -> None:
    """Called by the sidebar Color panel's draw: it is open in this region."""
    if context.region is not None:
        _panel_drawn.add(context.region.as_pointer())


def is_collapsed(context) -> bool:
    prefs = _prefs(context)
    return bool(prefs.paint_wheel_collapsed) if prefs else state.collapsed


def set_collapsed(context, value: bool) -> None:
    state.collapsed = value
    prefs = _prefs(context)
    if prefs is not None:
        prefs.paint_wheel_collapsed = value
        context.preferences.is_dirty = True


def _store_offset(context) -> None:
    prefs = _prefs(context)
    if prefs is not None and state.offset is not None:
        prefs.paint_wheel_offset = state.offset
        context.preferences.is_dirty = True


# --- Color access ---

def _to_srgb(c: float) -> float:
    c = max(0.0, c)
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _color_owner(context):
    """Where the paint color lives: the unified settings or the active brush."""
    paint = context.tool_settings.image_paint
    ups = paint.unified_paint_settings
    brush = paint.brush
    return ups if ups.use_unified_color or brush is None else brush


def get_rgb(context, secondary: bool = False) -> Tuple[float, float, float]:
    owner = _color_owner(context)
    color = owner.secondary_color if secondary else owner.color
    return tuple(min(1.0, _to_srgb(c)) for c in color)


def set_rgb(context, rgb, secondary: bool = False) -> None:
    owner = _color_owner(context)
    value = [_to_linear(c) for c in rgb]
    if secondary:
        owner.secondary_color = value
    else:
        owner.color = value


def current_hsv(context) -> Tuple[float, float, float]:
    """H, S, B of the paint color, keeping hue (and saturation) where the color has none."""
    rgb = get_rgb(context)
    if state.last_rgb is None or any(abs(a - b) > 1e-4 for a, b in zip(rgb, state.last_rgb)):
        h, s, v = colorsys.rgb_to_hsv(*rgb)
        old_h, old_s, _ = state.hsv
        if v < 1e-5:
            h, s = old_h, old_s
        elif s < 1e-5:
            h = old_h
        state.hsv = (h, s, v)
        state.last_rgb = rgb
    return state.hsv


def set_hsv(context, h: float, s: float, v: float) -> None:
    h = h % 1.0
    s = min(1.0, max(0.0, s))
    v = min(1.0, max(0.0, v))
    set_rgb(context, colorsys.hsv_to_rgb(h, s, v))
    state.hsv = (h, s, v)
    state.last_rgb = get_rgb(context)


def swap_colors(context) -> None:
    fg, bg = get_rgb(context), get_rgb(context, secondary=True)
    set_rgb(context, bg)
    set_rgb(context, fg, secondary=True)


# --- Visibility ---

def is_paint_space(context) -> bool:
    space = context.space_data
    if space is None:
        return False
    if space.type == 'VIEW_3D':
        return context.mode == 'PAINT_TEXTURE'
    if space.type == 'IMAGE_EDITOR':
        return space.ui_mode == 'PAINT'
    return False


def is_visible(context) -> bool:
    prefs = _prefs(context)
    if prefs is not None and not prefs.paint_wheel_enabled:
        return False
    wm = context.window_manager
    if not (getattr(wm, "ev_show_color_wheel", True) and is_paint_space(context)):
        return False
    region = context.region
    if region is None:
        return False
    if in_sidebar(context):
        return region.type == 'UI' and region.as_pointer() in _panel_open
    return region.type == 'WINDOW'


def redraw_paint_areas(context) -> None:
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'IMAGE_EDITOR'}:
                area.tag_redraw()


# --- Layout ---

class Layout:
    """Positions of the panel's parts in region pixels (origin bottom left)."""

    def __init__(self, context, region=None, sidebar=None):
        region = region or context.region
        self.docked = in_sidebar(context) if sidebar is None else sidebar
        if self.docked:
            left, top, width = sidebar_frame(context, region)
            s = min(width / BASE_WIDTH, 1.8 * context.preferences.system.ui_scale)
        else:
            s = _scale(context)
        self.s = s
        self.pad = PAD * s
        self.collapsed = is_collapsed(context) and not self.docked
        self.header_h = 0.0 if self.docked else HEADER_H * s
        full_w = BASE_WIDTH * s
        self.w = COLLAPSED_W * s if self.collapsed else full_w
        self.row_h = ROW_H * s
        top_h = 3 * self.row_h
        self.wheel_d = full_w - 2 * self.pad
        if self.collapsed:
            self.h = self.header_h
        else:
            self.h = self.header_h + self.pad * 0.6 + top_h + self.pad + self.wheel_d + self.pad

        if self.docked:
            # Centered in the panel's content, following the sidebar's scrolling.
            self.x = left + (width - self.w) / 2
            top_y = region.view2d.view_to_region(0, -top, clip=False)[1] if region.type == 'UI' else region.height
            self.y = top_y - self.h
        else:
            # Keep clear of the sidebar when it overlaps the canvas.
            right_inset = 0.0
            if context.preferences.system.use_region_overlap and context.area:
                for r in context.area.regions:
                    if r.type == 'UI' and r.width > 1 and r.x + r.width >= region.x + region.width - 1:
                        right_inset = r.width
            off_x, off_y = _offset(context)
            x = region.width - right_inset - self.w - off_x * s
            y = region.height - self.h - off_y * s
            self.x = min(max(x, 0.0), max(0.0, region.width - self.w))
            self.y = min(max(y, 0.0), max(0.0, region.height - self.h))

        # Title bar: drag to move; the arrow at its right collapses / expands.
        hy = self.y + self.h - self.header_h
        self.header = (self.x, hy, self.w, self.header_h)
        self.toggle = (self.x + self.w - self.header_h, hy, self.header_h, self.header_h)
        mini = self.header_h * 0.55
        self.mini_fg = (self.x + 6 * s, hy + (self.header_h - mini) / 2 + 2 * s, mini, mini)
        self.mini_bg = (self.mini_fg[0] + mini * 0.45, self.mini_fg[1] - mini * 0.45 + s, mini, mini)

        top = hy - self.pad * 0.6
        sw = SWATCH * s
        self.fg = (self.x + self.pad, top - sw, sw, sw)
        bg_off = sw * 0.42
        self.bg = (self.fg[0] + bg_off, self.fg[1] - bg_off, sw, sw)

        bar_x0 = self.bg[0] + sw + 10 * s + LABEL_W * s
        bar_x1 = self.x + self.w - self.pad - VALUE_W * s - 8 * s
        self.label_x = bar_x0 - LABEL_W * s
        self.value_x = bar_x1 + 8 * s
        self.bars: Dict[str, Tuple[float, float, float, float]] = {}
        for i, key in enumerate(("H", "S", "B")):
            row_top = top - i * self.row_h
            cy = row_top - self.row_h * 0.38
            self.bars[key] = (bar_x0, cy - BAR_H * s / 2, bar_x1 - bar_x0, BAR_H * s)

        self.cx = self.x + self.w / 2
        self.cy = self.y + self.pad + self.wheel_d / 2
        self.r_out = self.wheel_d / 2
        self.r_in = self.r_out * (1 - RING)
        r_tri = self.r_in - 3 * s
        self.tri = {
            "hue": (self.cx + r_tri, self.cy),
            "white": (self.cx + r_tri * math.cos(2 * math.pi / 3), self.cy + r_tri * math.sin(2 * math.pi / 3)),
            "black": (self.cx + r_tri * math.cos(4 * math.pi / 3), self.cy + r_tri * math.sin(4 * math.pi / 3)),
        }

    def contains(self, mx: float, my: float) -> bool:
        return self.x <= mx <= self.x + self.w and self.y <= my <= self.y + self.h

    def hit(self, mx: float, my: float) -> Optional[str]:
        if not self.contains(mx, my):
            return None
        if self.header_h and _in_rect(self.toggle, mx, my):
            return "TOGGLE"
        if self.collapsed or (self.header_h and _in_rect(self.header, mx, my)):
            return "PANEL"
        if _in_rect(self.fg, mx, my):
            return "FG"
        if _in_rect(self.bg, mx, my):
            return "BG"
        grow = 5 * self.s
        for key, (x, y, w, h) in self.bars.items():
            if x - grow <= mx <= x + w + grow and y - grow <= my <= y + h + grow:
                return key
        d = math.hypot(mx - self.cx, my - self.cy)
        if self.r_in <= d <= self.r_out:
            return "RING"
        if _barycentric(self.tri, mx, my, clamp=False) is not None:
            return "TRIANGLE"
        return "PANEL"

    def triangle_point(self, s: float, v: float) -> Tuple[float, float]:
        wh, ww, wk = v * s, v * (1 - s), 1 - v
        pts = (self.tri["hue"], self.tri["white"], self.tri["black"])
        return (
            wh * pts[0][0] + ww * pts[1][0] + wk * pts[2][0],
            wh * pts[0][1] + ww * pts[1][1] + wk * pts[2][1],
        )


def _in_rect(rect, mx, my) -> bool:
    x, y, w, h = rect
    return x <= mx <= x + w and y <= my <= y + h


def _barycentric(tri, px, py, clamp: bool = True):
    """Weights (hue, white, black) of a point; None outside unless clamped to the triangle."""
    (ax, ay), (bx, by), (cx, cy) = tri["hue"], tri["white"], tri["black"]
    den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
    wa = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / den
    wb = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / den
    wc = 1 - wa - wb
    if min(wa, wb, wc) >= 0:
        return wa, wb, wc
    if not clamp:
        return None
    # Closest point on the triangle's edges.
    best = None
    for (p, q, ip, iq) in (((ax, ay), (bx, by), 0, 1), ((bx, by), (cx, cy), 1, 2), ((cx, cy), (ax, ay), 2, 0)):
        ex, ey = q[0] - p[0], q[1] - p[1]
        t = max(0.0, min(1.0, ((px - p[0]) * ex + (py - p[1]) * ey) / (ex * ex + ey * ey)))
        qx, qy = p[0] + t * ex, p[1] + t * ey
        dist = (qx - px) ** 2 + (qy - py) ** 2
        if best is None or dist < best[0]:
            weights = [0.0, 0.0, 0.0]
            weights[ip], weights[iq] = 1 - t, t
            best = (dist, weights)
    return tuple(best[1])


def value_at(layout: Layout, target: str, mx: float, my: float, hsv) -> Tuple[float, float, float]:
    """The H, S, B a drag on a part of the panel sets."""
    h, s, v = hsv
    if target == "RING":
        h = (math.atan2(my - layout.cy, mx - layout.cx) / (2 * math.pi)) % 1.0
    elif target == "TRIANGLE":
        wh, ww, wk = _barycentric(layout.tri, mx, my)
        v = max(0.0, min(1.0, 1 - wk))
        s = max(0.0, min(1.0, wh / v)) if v > 1e-5 else s
    elif target in layout.bars:
        x, _, w, _ = layout.bars[target]
        t = max(0.0, min(1.0, (mx - x) / w))
        if target == "H":
            h = min(t, 0.9999)
        elif target == "S":
            s = t
        else:
            v = t
    return h, s, v


# --- Drawing ---

_shaders = {}


def _shader(name):
    if name not in _shaders:
        _shaders[name] = gpu.shader.from_builtin(name)
    return _shaders[name]


def _tris(verts, colors=None, color=None):
    if colors is not None:
        sh = _shader('SMOOTH_COLOR')
        batch_for_shader(sh, 'TRIS', {"pos": verts, "color": colors}).draw(sh)
    else:
        sh = _shader('UNIFORM_COLOR')
        sh.bind()
        sh.uniform_float("color", color)
        batch_for_shader(sh, 'TRIS', {"pos": verts}).draw(sh)


def _rect_verts(x, y, w, h):
    return [(x, y), (x + w, y), (x + w, y + h), (x, y), (x + w, y + h), (x, y + h)]


def _rect(x, y, w, h, color):
    _tris(_rect_verts(x, y, w, h), color=color)


def _rounded_rect(x, y, w, h, r, color, segments=6):
    r = min(r, w / 2, h / 2)
    corners = ((x + w - r, y + h - r, 0.0), (x + r, y + h - r, 0.5), (x + r, y + r, 1.0), (x + w - r, y + r, 1.5))
    outline = []
    for cx, cy, start in corners:
        for i in range(segments + 1):
            a = math.pi * (start + 0.5 * i / segments)
            outline.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    center = (x + w / 2, y + h / 2)
    verts = []
    for i in range(len(outline)):
        verts += [center, outline[i], outline[(i + 1) % len(outline)]]
    _tris(verts, color=color)


def _gradient(x, y, w, h, stops):
    """Horizontal gradient through evenly spaced RGB stops."""
    verts, colors = [], []
    n = len(stops) - 1
    for i in range(n):
        x0, x1 = x + w * i / n, x + w * (i + 1) / n
        c0, c1 = (*stops[i], 1.0), (*stops[i + 1], 1.0)
        verts += [(x0, y), (x1, y), (x1, y + h), (x0, y), (x1, y + h), (x0, y + h)]
        colors += [c0, c1, c1, c0, c1, c0]
    _tris(verts, colors)


def _polyline(points, color, width, closed=False):
    sh = _shader('POLYLINE_UNIFORM_COLOR')
    if closed:
        points = list(points) + [points[0]]
    sh.bind()
    region = bpy.context.region
    sh.uniform_float("viewportSize", (region.width, region.height))
    sh.uniform_float("lineWidth", width)
    sh.uniform_float("color", color)
    batch_for_shader(sh, 'LINE_STRIP', {"pos": points}).draw(sh)


def _circle(cx, cy, r, color, width, segments=24):
    pts = [(cx + r * math.cos(2 * math.pi * i / segments), cy + r * math.sin(2 * math.pi * i / segments))
           for i in range(segments)]
    _polyline(pts, color, width, closed=True)


def _text(text, x, y, size, color=TEXT_COLOR, align='LEFT'):
    font = 0
    blf.size(font, size)
    blf.color(font, *color)
    w, h = blf.dimensions(font, text)
    if align == 'RIGHT':
        x -= w
    blf.position(font, x, y - h / 2, 0)
    blf.draw(font, text)


def _marker_color(rgb):
    luma = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    return (1.0, 1.0, 1.0, 1.0) if luma < 0.5 else (0.0, 0.0, 0.0, 1.0)


def _hsv(h, s, v):
    return colorsys.hsv_to_rgb(h % 1.0, s, v)


def draw_panel(context) -> None:
    lay = Layout(context)
    s = lay.s
    h, sat, val = current_hsv(context)
    rgb = _hsv(h, sat, val)

    gpu.state.blend_set('ALPHA')
    if not lay.docked:  # in the sidebar, the panel is the background
        _rounded_rect(lay.x, lay.y, lay.w, lay.h, 6 * s, BG_COLOR)
        _draw_header(lay, rgb, get_rgb(context, secondary=True))
    if lay.collapsed:
        gpu.state.blend_set('NONE')
        return

    # Swatches: background behind, foreground in front.
    bg_rgb = get_rgb(context, secondary=True)
    for rect, color in ((lay.bg, bg_rgb), (lay.fg, rgb)):
        x, y, w, hh = rect
        _rect(x - s, y - s, w + 2 * s, hh + 2 * s, (0.6, 0.6, 0.6, 1.0))
        _rect(x, y, w, hh, (*color, 1.0))

    # Sliders.
    hue_stops = [_hsv(i / 6, 1, 1) for i in range(7)]
    bar_stops = {
        "H": hue_stops,
        "S": [_hsv(h, 0, val), _hsv(h, 1, val)],
        "B": [(0.0, 0.0, 0.0), _hsv(h, sat, 1)],
    }
    values = {"H": h, "S": sat, "B": val}
    shown = {"H": f"{round(h * 360) % 360}", "S": f"{round(sat * 100)}", "B": f"{round(val * 100)}"}
    units = {"H": "°", "S": "%", "B": "%"}
    font_size = 11 * s
    for key, (x, y, w, hh) in lay.bars.items():
        _gradient(x, y, w, hh, bar_stops[key])
        _text(key, lay.label_x, y + hh / 2, font_size)
        # Marker: a small pointer under the bar.
        mx = x + w * values[key]
        tip_y = y - 1 * s
        size = 5 * s
        tri = [(mx, tip_y), (mx - size, tip_y - size * 1.3), (mx + size, tip_y - size * 1.3)]
        _tris(tri, color=(0.95, 0.95, 0.95, 1.0))
        _polyline(tri, OUTLINE, 1.0 * s, closed=True)
        # Value field.
        fx, fw, fh = lay.value_x, VALUE_W * s * 0.72, 16 * s
        _rect(fx, y + hh / 2 - fh / 2, fw, fh, FIELD_COLOR)
        _text(shown[key], fx + 4 * s, y + hh / 2, font_size)
        _text(units[key], fx + fw + 3 * s, y + hh / 2, font_size)

    # Hue ring.
    segments = 96
    verts, colors = [], []
    for i in range(segments):
        a0, a1 = 2 * math.pi * i / segments, 2 * math.pi * (i + 1) / segments
        c0, c1 = (*_hsv(i / segments, 1, 1), 1.0), (*_hsv((i + 1) / segments, 1, 1), 1.0)
        o0 = (lay.cx + lay.r_out * math.cos(a0), lay.cy + lay.r_out * math.sin(a0))
        o1 = (lay.cx + lay.r_out * math.cos(a1), lay.cy + lay.r_out * math.sin(a1))
        i0 = (lay.cx + lay.r_in * math.cos(a0), lay.cy + lay.r_in * math.sin(a0))
        i1 = (lay.cx + lay.r_in * math.cos(a1), lay.cy + lay.r_in * math.sin(a1))
        verts += [i0, o0, o1, i0, o1, i1]
        colors += [c0, c0, c1, c0, c1, c1]
    _tris(verts, colors)

    # Saturation/brightness triangle.
    _tris(
        [lay.tri["hue"], lay.tri["white"], lay.tri["black"]],
        [(*_hsv(h, 1, 1), 1.0), (1.0, 1.0, 1.0, 1.0), (0.0, 0.0, 0.0, 1.0)],
    )

    # Markers.
    ring_r = (lay.r_in + lay.r_out) / 2
    a = 2 * math.pi * h
    marker_r = (lay.r_out - lay.r_in) * 0.36
    _circle(lay.cx + ring_r * math.cos(a), lay.cy + ring_r * math.sin(a), marker_r, OUTLINE, 1.5 * s)
    px, py = lay.triangle_point(sat, val)
    _circle(px, py, 5 * s, _marker_color(rgb), 1.5 * s)

    gpu.state.blend_set('NONE')


def _draw_header(lay: Layout, fg, bg) -> None:
    s = lay.s
    x, y, w, h = lay.header
    _rounded_rect(x, y, w, h, 6 * s, HEADER_COLOR)
    if lay.collapsed:
        for rect, color in ((lay.mini_bg, bg), (lay.mini_fg, fg)):
            rx, ry, rw, rh = rect
            _rect(rx - s, ry - s, rw + 2 * s, rh + 2 * s, (0.6, 0.6, 0.6, 1.0))
            _rect(rx, ry, rw, rh, (*color, 1.0))
        text_x = lay.mini_bg[0] + lay.mini_bg[2] + 6 * s
    else:
        text_x = x + 8 * s
    _text("Color", text_x, y + h / 2, 10.5 * s, (0.75, 0.75, 0.75, 1.0))
    # Arrow: down when expanded (click to collapse), left when collapsed.
    tx, ty, tw, th = lay.toggle
    cx, cy, a = tx + tw / 2, ty + th / 2, 4 * s
    if lay.collapsed:
        tri = [(cx + a * 0.6, cy + a), (cx + a * 0.6, cy - a), (cx - a * 0.7, cy)]
    else:
        tri = [(cx - a, cy + a * 0.6), (cx + a, cy + a * 0.6), (cx, cy - a * 0.7)]
    _tris(tri, color=(0.8, 0.8, 0.8, 1.0))


def _draw_callback():
    context = bpy.context
    region = context.region
    if region is not None and region.type == 'UI':
        # The Color panel drew in this redraw (it is open and its tab is active).
        key = region.as_pointer()
        if key in _panel_drawn:
            _panel_drawn.discard(key)
            _panel_open.add(key)
        else:
            _panel_open.discard(key)
    if not is_visible(context):
        return
    try:
        draw_panel(context)
    except (AttributeError, ReferenceError):
        pass  # mode or data changed mid-draw


# --- Operators ---

class PAINT_OT_ev_color_wheel(bpy.types.Operator):
    """Pick the paint color on the color panel, move it by its title bar or background, or collapse it"""

    bl_idname = "paint.ev_color_wheel"
    bl_label = "Color Wheel"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return is_visible(context)

    def invoke(self, context, event):
        if not is_visible(context):
            return {'PASS_THROUGH'}
        lay = Layout(context)
        mx, my = event.mouse_region_x, event.mouse_region_y
        target = lay.hit(mx, my)
        if target is None:
            return {'PASS_THROUGH'}
        if target == "BG":
            swap_colors(context)
            redraw_paint_areas(context)
            return {'FINISHED'}
        if target == "FG":
            return {'FINISHED'}
        if target == "PANEL" and lay.docked:
            return {'PASS_THROUGH'}  # in the sidebar there's nothing to drag
        if target == "TOGGLE":
            set_collapsed(context, not is_collapsed(context))
            redraw_paint_areas(context)
            return {'FINISHED'}

        self.target = target
        self.start_mouse = (mx, my)
        self.start_offset = _offset(context)
        self.start_rgb = get_rgb(context)
        self.start_hsv = current_hsv(context)
        self._apply(context, event)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _apply(self, context, event):
        mx, my = event.mouse_region_x, event.mouse_region_y
        if self.target == "PANEL":
            s = _scale(context)
            dx, dy = (mx - self.start_mouse[0]) / s, (my - self.start_mouse[1]) / s
            state.offset = (self.start_offset[0] - dx, self.start_offset[1] - dy)
        else:
            lay = Layout(context)
            set_hsv(context, *value_at(lay, self.target, mx, my, current_hsv(context)))
        redraw_paint_areas(context)

    def modal(self, context, event):
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self._apply(context, event)
        elif event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            if self.target == "PANEL":
                _store_offset(context)
            return {'FINISHED'}
        elif event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
            if self.target == "PANEL":
                state.offset = self.start_offset
            else:
                set_rgb(context, self.start_rgb)
                state.hsv = self.start_hsv
                state.last_rgb = get_rgb(context)
            redraw_paint_areas(context)
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}


class PAINT_OT_ev_color_wheel_reset(bpy.types.Operator):
    """Put the color panel back in its default place"""

    bl_idname = "paint.ev_color_wheel_reset"
    bl_label = "Reset Color Panel Position"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        prefs = _prefs(context)
        state.offset = DEFAULT_OFFSET
        if prefs is not None:
            prefs.paint_wheel_offset = state.offset
            context.preferences.is_dirty = True
        redraw_paint_areas(context)
        return {'FINISHED'}


classes = (
    PAINT_OT_ev_color_wheel,
    PAINT_OT_ev_color_wheel_reset,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.ev_show_color_wheel = bpy.props.BoolProperty(
        name="Color Panel",
        description="Show the Photoshop-style color panel over the canvas while painting",
        default=True,
    )
    for space in (bpy.types.SpaceView3D, bpy.types.SpaceImageEditor):
        _handlers.append((space, 'WINDOW', space.draw_handler_add(_draw_callback, (), 'WINDOW', 'POST_PIXEL')))
        _handlers.append((space, 'UI', space.draw_handler_add(_draw_callback, (), 'UI', 'POST_PIXEL')))
    state.offset = None


def unregister():
    for space, region_type, handle in _handlers:
        try:
            space.draw_handler_remove(handle, region_type)
        except (ValueError, RuntimeError):
            pass
    _handlers.clear()
    _panel_drawn.clear()
    _panel_open.clear()
    del bpy.types.WindowManager.ev_show_color_wheel
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
