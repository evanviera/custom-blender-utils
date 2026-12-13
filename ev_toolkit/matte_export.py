"""Export Matte Painting: render the shot as a layered PSD, and each layer as a PNG or
TIFF, for background painters.

Framing. The painting is rendered from a projection camera: the shot camera at one
frame (the current one, or with a moving camera the one that needs the least extra
canvas), its frame widened by sensor and shift so the shot's own frame stays exactly
where it was, pixel for pixel, inside a bigger canvas:
- with Cover Camera Move, by what the camera sees over the whole shot. Rays are cast
  through a grid over the frame at sampled frames; where they hit the scene (or, for
  sky, far away along the ray) is mapped into the projection camera, and the canvas
  grows to hold every point. One painting has the right parallax at one depth only,
  so projecting it onto the geometry from this camera is what makes it hold up.
- then by Margins on every side, the same number of pixels each way, for painting
  past the edges.
- at Resolution Scale times the scene's resolution.
The projection camera is kept, in a Matte Painting collection, so the painting can
be projected back from exactly where it was rendered.

Layers, bottom to top: the world's sky on its own; one layer per view layer or per
top-level collection, back to front; then, hidden, the depth (from its Mist pass,
near white, far black, on a log scale) and a reference render (the full shot, atmosphere included); and on top, the
frame guides (the shot's frame in red, each sampled frame's view in yellow). Layers
are whole by default (each holds its objects entirely, also where nearer ones cover
them); Cut Out holds each out by the layers in front, so the stack shows the render.

Simple Skies adds atmospheric perspective in each material (its Atmosphere group's
Aerial Density) and can add world fog; Turn Off Atmosphere sets both to 0 for the
layers, so the painting doesn't carry the haze the shot will add again.

Everything changed for the export (render size, camera, frame, view layers,
collection and object visibility, atmosphere, output format, compositor) is put back
afterwards.
"""

import json
import os
import time

import numpy as np

import bpy

from . import psd_writer

MATTE_COLLECTION = "Matte Painting"
TEMP_LAYER = "EV Matte Export (temporary)"
DEPTH_COMPOSITOR = "EV Matte Depth (temporary)"
LAYER_KEY = "ev_matte_layers"  # scene: the layers ticked last time, by mode
NON_RENDERING = {'LIGHT', 'CAMERA', 'LIGHT_PROBE', 'SPEAKER'}

FRAME_COLOR = (1.0, 0.15, 0.1, 1.0)
SAMPLE_COLOR = (1.0, 0.85, 0.1, 0.55)


# --- Changes put back afterwards ---

class _Changes:
    """Set attributes, remembering the old values to put back."""

    def __init__(self):
        self.items = []

    def set(self, owner, attr, value):
        old = getattr(owner, attr)
        if old == value:
            return
        self.items.append((owner, attr, old))
        setattr(owner, attr, value)

    def restore(self):
        for owner, attr, old in reversed(self.items):
            try:
                setattr(owner, attr, old)
            except (ReferenceError, AttributeError, TypeError, RuntimeError):
                pass
        self.items.clear()


# --- Layers to choose from ---

def _included(view_layer) -> set:
    """The collections a view layer renders (not excluded, nor any parent)."""
    out = set()

    def walk(lc):
        for child in lc.children:
            if not child.exclude and not child.collection.hide_render:
                out.add(child.collection)
                walk(child)
    walk(view_layer.layer_collection)
    return out


def _renders(obj) -> bool:
    """True for objects that show in a render: geometry, and empties instancing a collection."""
    if obj.type == 'EMPTY':
        return obj.instance_type == 'COLLECTION' and obj.instance_collection is not None
    return obj.type not in NON_RENDERING


def layer_collections(scene) -> list:
    """Top-level collections that can be a layer: those with something to render (lights and
    cameras light every layer instead), in Outliner order."""
    return [c for c in scene.collection.children
            if c.name != MATTE_COLLECTION and any(_renders(o) for o in c.all_objects)]


def beauty_layer(scene):
    """The view layer that renders everything the others do (a full-shot layer), or None."""
    enabled = [vl for vl in scene.view_layers if vl.use]
    if len(enabled) < 2:
        return None
    sets = {vl.name: _included(vl) for vl in enabled}
    for vl in enabled:
        others = set().union(*(s for name, s in sets.items() if name != vl.name))
        if others <= sets[vl.name]:
            return vl
    return None


def _default_layers(scene, mode: str):
    """(name, ticked) back to front."""
    if mode == 'VIEW_LAYERS':
        beauty = beauty_layer(scene)
        return [(vl.name, vl.use and vl != beauty) for vl in scene.view_layers]
    active = bpy.context.view_layer
    included = _included(active)
    return [(c.name, c in included) for c in reversed(layer_collections(scene))]


# --- Camera framing ---

def _frame_rect(cam_obj, scene):
    """The camera frame on the plane one unit in front of it: (xmin, xmax, ymin, ymax)."""
    corners = cam_obj.data.view_frame(scene=scene)
    xs = [c.x / -c.z for c in corners]
    ys = [c.y / -c.z for c in corners]
    return min(xs), max(xs), min(ys), max(ys)


def _is_animated(cam_obj) -> bool:
    ob = cam_obj
    while ob is not None:
        if ob.animation_data and (ob.animation_data.action or ob.animation_data.drivers):
            return True
        if ob.constraints:
            return True
        ob = ob.parent
    data = cam_obj.data
    return bool(data.animation_data and (data.animation_data.action or data.animation_data.drivers))


class _View:
    """The camera at one frame: its matrix, frame rect and lens, and the scene points it sees."""

    def __init__(self, frame, matrix, rect, lens, points, depths):
        self.frame, self.matrix, self.rect, self.lens = frame, matrix, rect, lens
        self.points, self.depths = points, depths


def _sample_view(context, cam_obj, frame, grid_x: int = 12) -> _View:
    scene = context.scene
    scene.frame_set(frame)
    depsgraph = context.evaluated_depsgraph_get()
    matrix = np.array(cam_obj.matrix_world, dtype=np.float64)
    rect = _frame_rect(cam_obj, scene)
    width, height = _render_size(scene)
    grid_y = max(4, round(grid_x * height / width) + 1)
    origin = cam_obj.matrix_world.translation
    rot = cam_obj.matrix_world.to_3x3()
    far = max(cam_obj.data.clip_end, 1.0) * 1000.0  # sky: as good as infinitely far
    points, depths = [], []
    for y in np.linspace(rect[2], rect[3], grid_y):
        for x in np.linspace(rect[0], rect[1], grid_x):
            direction = (rot @ _vec(x, y, -1.0)).normalized()
            hit, location, *_rest = scene.ray_cast(depsgraph, origin, direction)
            if hit:
                points.append(tuple(location))
                depths.append((location - origin).length)
            else:
                points.append(tuple(origin + direction * far))
    return _View(frame, matrix, rect, cam_obj.data.lens, np.array(points, np.float64), depths)


def _vec(x, y, z):
    from mathutils import Vector
    return Vector((x, y, z))


def _project(view: _View, points: np.ndarray):
    """points in view's frame coordinates, 0-1 across its frame; and which are behind it."""
    inv = np.linalg.inv(view.matrix)
    local = points @ inv[:3, :3].T + inv[:3, 3]
    behind = local[:, 2] > -1e-6
    z = np.where(behind, -1.0, -local[:, 2])
    x, y = local[:, 0] / z, local[:, 1] / z
    xmin, xmax, ymin, ymax = view.rect
    return np.stack([(x - xmin) / (xmax - xmin), (y - ymin) / (ymax - ymin)], axis=1), behind


def _render_size(scene):
    r = scene.render
    return (max(1, round(r.resolution_x * r.resolution_percentage / 100)),
            max(1, round(r.resolution_y * r.resolution_percentage / 100)))


class Framing:
    """Where the painting is rendered from, and its canvas around the shot's frame."""

    def __init__(self, view: _View, bounds, samples, behind: int):
        self.view = view              # the projection frame
        self.bounds = bounds          # (u0, u1, v0, v1): the canvas in shot-frame units, margins excluded
        self.samples = samples        # [(frame, (u0, u1, v0, v1))]: each sampled frame's view
        self.behind = behind          # points seen in the shot but behind the projection camera


def frame_shot(context, cam_obj, cover_move: bool, projection: str, samples: int) -> Framing:
    """Pick the projection frame and the canvas it needs; leaves the scene at the projection frame."""
    scene = context.scene
    current = scene.frame_current
    if not (cover_move and _is_animated(cam_obj)):
        view = _sample_view(context, cam_obj, current)
        return Framing(view, (0.0, 1.0, 0.0, 1.0), [], 0)

    count = max(2, min(samples, scene.frame_end - scene.frame_start + 1))
    frames = sorted({int(round(f)) for f in np.linspace(scene.frame_start, scene.frame_end, count)} | {current})
    views = [_sample_view(context, cam_obj, f) for f in frames]
    points = np.concatenate([v.points for v in views])
    owner = np.concatenate([np.full(len(v.points), i) for i, v in enumerate(views)])

    candidates = [v for v in views if v.frame == current] if projection == 'CURRENT' else views
    best = None
    for cand in candidates:
        uv, behind = _project(cand, points)
        seen = uv[~behind]
        u0, u1 = min(0.0, seen[:, 0].min()), max(1.0, seen[:, 0].max())
        v0, v1 = min(0.0, seen[:, 1].min()), max(1.0, seen[:, 1].max())
        key = (int(behind.sum()), (u1 - u0) * (v1 - v0))
        if best is None or key < best[0]:
            best = (key, cand, (u0, u1, v0, v1), uv, behind)
    (behind_count, _area), view, bounds, uv, behind = best
    boxes = []
    for i, v in enumerate(views):
        mine = (owner == i) & ~behind
        if mine.any():
            pts = uv[mine]
            boxes.append((v.frame, (pts[:, 0].min(), pts[:, 0].max(), pts[:, 1].min(), pts[:, 1].max())))
    scene.frame_set(view.frame)
    return Framing(view, bounds, boxes, behind_count)


def canvas(scene, framing: Framing, scale: float, margin: float):
    """The canvas: (width, height) in pixels and (u0, u1, v0, v1) in shot-frame units, margins
    included (margin is a fraction of the frame's width, the same pixels on every side)."""
    width, height = _render_size(scene)
    u0, u1, v0, v1 = framing.bounds
    mv = margin * width / height
    u0, u1, v0, v1 = u0 - margin, u1 + margin, v0 - mv, v1 + mv
    size = (max(1, round(width * (u1 - u0) * scale)), max(1, round(height * (v1 - v0) * scale)))
    # Grow the area by the rounding to whole pixels, so the shot's frame lands on exact pixels.
    du = size[0] / (width * scale) - (u1 - u0)
    dv = size[1] / (height * scale) - (v1 - v0)
    return size, (u0 - du / 2, u1 + du / 2, v0 - dv / 2, v1 + dv / 2)


def projection_camera(context, shot_cam, framing: Framing, size, area):
    """The camera the painting is rendered from, made or updated in the Matte Painting collection."""
    scene = context.scene
    coll = bpy.data.collections.get(MATTE_COLLECTION)
    if coll is None:
        coll = bpy.data.collections.new(MATTE_COLLECTION)
    if coll.name not in scene.collection.children:
        scene.collection.children.link(coll)
    name = f"{shot_cam.name} • Matte"
    cam = bpy.data.objects.get(name)
    if cam is None or cam.type != 'CAMERA':
        cam = bpy.data.objects.new(name, shot_cam.data.copy())
        cam.data.name = name
    else:
        old = cam.data
        cam.data = shot_cam.data.copy()
        cam.data.name = name
        if old.users == 0:
            bpy.data.cameras.remove(old)
    if cam.data.animation_data:
        cam.data.animation_data_clear()
    if cam.name not in coll.objects:
        coll.objects.link(cam)

    from mathutils import Matrix
    view = framing.view
    cam.matrix_world = Matrix(view.matrix.tolist())
    data = cam.data
    data.lens = view.lens
    xmin, xmax, ymin, ymax = view.rect
    u0, u1, v0, v1 = area
    x0, x1 = xmin + u0 * (xmax - xmin), xmin + u1 * (xmax - xmin)
    y0, y1 = ymin + v0 * (ymax - ymin), ymin + v1 * (ymax - ymin)
    width, height = size
    data.sensor_fit = 'HORIZONTAL'
    data.sensor_width = (x1 - x0) * view.lens
    largest = data.sensor_width * max(1.0, height / width)  # shift is in units of the larger side
    data.shift_x = (x0 + x1) / 2 * view.lens / largest
    data.shift_y = (y0 + y1) / 2 * view.lens / largest
    cam["ev_matte"] = json.dumps({
        "shot_camera": shot_cam.name, "frame": view.frame, "canvas": [width, height],
        "shot_frame_in_canvas": _frame_pixels(size, area),
    })
    return cam


def _frame_pixels(size, area, box=(0.0, 1.0, 0.0, 1.0)):
    """A box in shot-frame units as canvas pixels (left, top, right, bottom), top row 0."""
    width, height = size
    u0, u1, v0, v1 = area
    left = (box[0] - u0) / (u1 - u0) * width
    right = (box[1] - u0) / (u1 - u0) * width
    top = (v1 - box[3]) / (v1 - v0) * height
    bottom = (v1 - box[2]) / (v1 - v0) * height
    return [round(left), round(top), round(right), round(bottom)]


def guides(size, area, framing: Framing, thickness: int) -> np.ndarray:
    """The guides layer: each sampled frame's view in yellow, the shot frame in red."""
    width, height = size
    img = np.zeros((height, width, 4), np.float32)

    def rect(box, color, t):
        left, top, right, bottom = _frame_pixels(size, area, box)
        left, right = np.clip([left, right], 0, width)
        top, bottom = np.clip([top, bottom], 0, height)
        for y0, y1, x0, x1 in ((top, top + t, left, right), (bottom - t, bottom, left, right),
                               (top, bottom, left, left + t), (top, bottom, right - t, right)):
            img[max(0, y0):max(0, y1), max(0, x0):max(0, x1)] = color

    for _frame, box in framing.samples:
        rect(box, SAMPLE_COLOR, max(1, thickness // 2))
    rect((0.0, 1.0, 0.0, 1.0), FRAME_COLOR, thickness)
    return img


# --- Atmosphere ---

def atmosphere_values(scene):
    """Simple Skies' atmosphere controls: (node, socket) of every Aerial Density and world Fog Density."""
    found = []
    for group in bpy.data.node_groups:
        for node in group.nodes:
            if node.type == 'VALUE' and node.name == "Aerial Density":
                found.append(node.outputs[0])
    world = scene.world
    if world and world.node_tree:
        for node in world.node_tree.nodes:
            if node.type == 'VALUE' and node.name == "Fog Density":
                found.append(node.outputs[0])
    return found


# --- Rendering ---

def _image_settings(changes, scene, file_format: str, depth: str):
    settings = scene.render.image_settings
    if hasattr(settings, "media_type"):
        changes.set(settings, "media_type", 'IMAGE')
    changes.set(settings, "file_format", file_format)
    changes.set(settings, "color_mode", 'RGBA')
    changes.set(settings, "color_depth", depth)
    if file_format == 'PNG':
        changes.set(settings, "compression", 15)
    elif file_format == 'TIFF':
        changes.set(settings, "tiff_codec", 'DEFLATE')


def _render(scene, path: str):
    bpy.ops.render.render(write_still=False)
    bpy.data.images["Render Result"].save_render(path, scene=scene)


def _read(path: str) -> np.ndarray:
    """An image file as float RGBA, top row first, values as stored (no color conversion)."""
    img = bpy.data.images.load(path, check_existing=False)
    try:
        img.colorspace_settings.is_data = True
        img.alpha_mode = 'CHANNEL_PACKED'
        width, height = img.size
        px = np.empty(width * height * 4, np.float32)
        img.pixels.foreach_get(px)
    finally:
        bpy.data.images.remove(img)
    return px.reshape(height, width, 4)[::-1]


def _copy_collection_flags(src, dst, changes):
    """Give view layer dst the same excluded, holdout and indirect-only collections as src."""
    flags = {}

    def read(lc):
        for c in lc.children:
            flags[c.collection] = (c.exclude, c.holdout, c.indirect_only)
            read(c)

    def write(lc):
        for c in lc.children:
            exclude, holdout, indirect = flags.get(c.collection, (False, False, False))
            changes.set(c, "exclude", exclude)
            if not exclude:
                changes.set(c, "holdout", holdout)
                changes.set(c, "indirect_only", indirect)
                write(c)
    read(src.layer_collection)
    write(dst.layer_collection)


def _hold_out_front(view_layer, front: set, changes):
    """In view_layer, render the collections of the layers in front (front) as holdouts."""
    here = _included(view_layer)

    def walk_front(lc):
        for c in lc.children:
            if c.collection in front:
                changes.set(c, "exclude", False)
                changes.set(c, "holdout", True)
                walk_front(c)
            else:
                changes.set(c, "exclude", True)

    def walk(lc):
        for c in lc.children:
            if c.collection in here:
                walk(c)
            elif c.collection in front:
                changes.set(c, "exclude", False)
                changes.set(c, "holdout", True)
                walk_front(c)
    walk(view_layer.layer_collection)


def _depth_range(context, cam, framing: Framing):
    """Near: the nearest surface the camera sees. Far: the farthest corner of anything in front of it
    (rays stop at the first surface, and transparent cards hide what's behind them)."""
    origin = np.array(framing.view.matrix)[:3, 3]
    inv = np.linalg.inv(framing.view.matrix)
    far = 0.0
    for inst in context.evaluated_depsgraph_get().object_instances:
        obj = inst.object
        if obj.type in NON_RENDERING or obj.type == 'EMPTY':
            continue
        m = np.array(inst.matrix_world)
        corners = np.array([tuple(c) for c in obj.bound_box]) @ m[:3, :3].T + m[:3, 3]
        local_z = corners @ inv[:3, :3].T[:, 2] + inv[2, 3]
        front = corners[local_z < 0]
        if len(front):
            far = max(far, float(np.linalg.norm(front - origin, axis=1).max()))
    near = min(framing.view.depths) * 0.9 if framing.view.depths else cam.data.clip_start
    far = min(far or cam.data.clip_end, cam.data.clip_end)
    return near, max(far, near * 2)


def _depth_compositor(scene, view_layer, near: float, far: float, changes):
    """Make the render show depth through the compositor, from view_layer's Mist pass (which sees
    through transparent surfaces, as the painting does): white at near, black at far, on a log scale
    so near and far both keep their detail."""
    changes.set(view_layer, "use_pass_mist", True)
    mist = scene.world.mist_settings if scene.world else None
    if mist is not None:  # mist = distance / far
        changes.set(mist, "start", 0.0)
        changes.set(mist, "depth", far)
        changes.set(mist, "falloff", 'LINEAR')
    tree = bpy.data.node_groups.get(DEPTH_COMPOSITOR) or bpy.data.node_groups.new(DEPTH_COMPOSITOR,
                                                                                    "CompositorNodeTree")
    tree.nodes.clear()
    if not tree.interface.items_tree:
        tree.interface.new_socket("Image", in_out='OUTPUT', socket_type='NodeSocketColor')
    layer = tree.nodes.new("CompositorNodeRLayers")
    layer.scene = scene
    layer.layer = view_layer.name

    def calc(op, a, b=None, clamp=False):
        node = tree.nodes.new("ShaderNodeMath")
        node.operation = op
        node.use_clamp = clamp
        for i, value in enumerate((a, b)):
            if value is None:
                continue
            if isinstance(value, (int, float)):
                node.inputs[i].default_value = value
            else:
                tree.links.new(value, node.inputs[i])
        return node.outputs[0]

    # 1 - ln(distance / near) / ln(far / near)
    ratio = calc('MULTIPLY', layer.outputs["Mist"], far / near)
    log = calc('LOGARITHM', calc('MAXIMUM', ratio, 1.0), np.e)
    depth = calc('SUBTRACT', 1.0, calc('DIVIDE', log, np.log(far / near)), clamp=True)
    out = tree.nodes.new("NodeGroupOutput")
    tree.links.new(depth, out.inputs[0])
    changes.set(scene, "compositing_node_group", tree)
    changes.set(scene.render, "use_compositing", True)


def _icc_profile(scene):
    """The PSD's color profile: Display P3's when the scene shows P3, else sRGB (None)."""
    if "P3" in scene.display_settings.display_device:
        path = os.path.join(bpy.utils.resource_path('LOCAL'), "datafiles", "colormanagement", "icc",
                            "srgb_p3d65_display.icc")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                return f.read()
    return None


# --- Operator ---

class EVMatteLayerItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    use: bpy.props.BoolProperty(name="Export", default=True)


_reference_items = []


def _reference_layer_items(self, context):
    _reference_items[:] = [(vl.name, vl.name, "") for vl in context.scene.view_layers]
    return _reference_items or [('NONE', "None", "")]


class RENDER_OT_ev_export_matte_painting(bpy.types.Operator):
    """Render the shot as a layered PSD (and each layer as an image) for matte painters: bigger than
    the shot, with margins and room for the camera's move, atmosphere off, a projection camera kept"""

    bl_idname = "render.ev_export_matte_painting"
    bl_label = "Export Matte Painting"
    bl_options = {'REGISTER'}

    directory: bpy.props.StringProperty(
        name="Folder", subtype='DIR_PATH', default="//matte_painting/",
        description="Where the PSD and the layer images go (// is next to the .blend)",
    )
    file_name: bpy.props.StringProperty(
        name="Name", default="",
        description="File name without extension (empty: the .blend's name and the camera's)",
    )
    split: bpy.props.EnumProperty(
        name="Layers From",
        items=[
            ('VIEW_LAYERS', "View Layers", "One layer per view layer, in the order the scene lists them "
                                            "(first at the back)"),
            ('COLLECTIONS', "Collections", "One layer per top-level collection, in Outliner order (top in "
                                            "front); lights light every layer"),
        ],
        default='VIEW_LAYERS',
    )
    scale: bpy.props.EnumProperty(
        name="Resolution Scale",
        items=[('1', "1x", ""), ('2', "2x", ""), ('3', "3x", ""), ('4', "4x", "")],
        default='2',
        description="Times the scene's resolution: painters often paint at 2-3x",
    )
    margin: bpy.props.FloatProperty(
        name="Margins", default=10.0, min=0.0, max=100.0, subtype='PERCENTAGE', precision=0,
        description="Room past the frame on every side, as a share of the frame's width",
    )
    cover_move: bpy.props.BoolProperty(
        name="Cover Camera Move", default=True,
        description="Grow the canvas to everything the camera sees over the shot (frame range)",
    )
    projection_frame: bpy.props.EnumProperty(
        name="Paint From",
        items=[
            ('AUTO', "Best Frame", "The frame of the shot that needs the least extra canvas"),
            ('CURRENT', "Current Frame", "The frame the scene is on"),
        ],
        default='AUTO',
    )
    motion_samples: bpy.props.IntProperty(
        name="Move Samples", default=16, min=2, max=128,
        description="Frames checked over the shot for what the camera sees",
    )
    no_atmosphere: bpy.props.BoolProperty(
        name="Turn Off Atmosphere", default=True,
        description="Set Simple Skies' Aerial Density and the world's Fog Density to 0 for the layers, so "
                    "the painting doesn't carry the haze the shot adds again",
    )
    cut_out: bpy.props.BoolProperty(
        name="Cut Out", default=False,
        description="Hold each layer out where layers in front cover it, so the stack shows the render "
                    "(off: each layer holds its objects whole, for painting behind what's in front)",
    )
    sky_layer: bpy.props.BoolProperty(name="Sky", default=True, description="The world's sky as the bottom layer")
    reference: bpy.props.BoolProperty(
        name="Reference", default=True,
        description="A hidden layer with the shot as it renders, atmosphere included",
    )
    reference_layer: bpy.props.EnumProperty(name="Reference View Layer", items=_reference_layer_items)
    depth_layer: bpy.props.BoolProperty(
        name="Depth", default=False, description="A hidden grayscale layer: near white, far black",
    )
    guides_layer: bpy.props.BoolProperty(
        name="Frame Guides", default=True,
        description="A top layer with the shot's frame (red) and each sampled frame's view (yellow)",
    )
    samples: bpy.props.IntProperty(
        name="Samples", default=0, min=0, soft_max=1024,
        description="Render samples for the layers (0: the scene's)",
    )
    bit_depth: bpy.props.EnumProperty(
        name="Bit Depth", items=[('16', "16-bit", ""), ('8', "8-bit", "")], default='16',
    )
    write_psd: bpy.props.BoolProperty(name="Layered PSD", default=True)
    layer_files: bpy.props.EnumProperty(
        name="Layer Images",
        items=[('NONE', "None", "No separate images"), ('PNG', "PNG", ""), ('TIFF', "TIFF", "")],
        default='PNG',
    )
    view_layer_items: bpy.props.CollectionProperty(type=EVMatteLayerItem)
    collection_items: bpy.props.CollectionProperty(type=EVMatteLayerItem)

    @classmethod
    def poll(cls, context):
        cam = context.scene.camera if context.scene else None
        return cam is not None and cam.type == 'CAMERA'

    # Layers ---------------------------------------------------------------

    def _items(self):
        return self.view_layer_items if self.split == 'VIEW_LAYERS' else self.collection_items

    def _fill_layers(self, context):
        scene = context.scene
        saved = json.loads(scene.get(LAYER_KEY, "{}"))
        for mode, items in (('VIEW_LAYERS', self.view_layer_items), ('COLLECTIONS', self.collection_items)):
            items.clear()
            ticked = saved.get(mode, {})
            for name, use in _default_layers(scene, mode):
                item = items.add()
                item.name = name
                item.use = ticked.get(name, use)
        beauty = beauty_layer(scene)
        self.reference_layer = (beauty or context.view_layer).name

    def invoke(self, context, event):
        self._fill_layers(context)
        return context.window_manager.invoke_props_dialog(self, width=400, title="Export Matte Painting")

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        scene = context.scene

        col = layout.column()
        col.prop(self, "directory")
        col.prop(self, "file_name", placeholder=self._default_name(context))
        row = col.row(heading="Write")
        row.prop(self, "write_psd")
        col.prop(self, "layer_files")
        col.prop(self, "bit_depth", expand=True)

        col = layout.column()
        col.prop(self, "scale", expand=True)
        col.prop(self, "margin")
        col.prop(self, "cover_move")
        sub = col.column()
        sub.active = self.cover_move
        sub.prop(self, "projection_frame")
        sub.prop(self, "motion_samples")
        col.prop(self, "no_atmosphere")
        col.prop(self, "samples")
        width, height = _render_size(scene)
        s = int(self.scale)
        grow = 1 + 2 * self.margin / 100
        col.label(text=f"Canvas {round(width * s * grow)} x {round(height * s + width * s * (grow - 1))} px"
                       + (" before the camera move" if self.cover_move else ""), icon='INFO')

        col = layout.column()
        col.prop(self, "split", expand=True)
        box = col.box()
        items = self._items()
        if not items:
            box.label(text="Nothing to export", icon='ERROR')
        # Shown as the PSD stacks them: the front layer on top.
        for item in reversed(items):
            box.prop(item, "use", text=item.name)
        col.prop(self, "cut_out")
        row = col.row(heading="Also")
        row.prop(self, "sky_layer")
        row.prop(self, "depth_layer")
        row.prop(self, "guides_layer")
        row = col.row(heading="Reference")
        row.prop(self, "reference", text="")
        sub = row.row()
        sub.active = self.reference
        sub.prop(self, "reference_layer", text="")

    def _default_name(self, context) -> str:
        blend = bpy.path.display_name_from_filepath(bpy.data.filepath) or "untitled"
        cam = context.scene.camera
        return bpy.path.clean_name(f"{blend}_{cam.name if cam else 'camera'}_matte")

    # Export ---------------------------------------------------------------

    def execute(self, context):
        scene = context.scene
        if not self.view_layer_items and not self.collection_items:
            self._fill_layers(context)
        layers = [item.name for item in self._items() if item.use]
        if not layers and not (self.sky_layer or self.reference):
            self.report({'ERROR'}, "No layers ticked to export")
            return {'CANCELLED'}
        if not (self.write_psd or self.layer_files != 'NONE'):
            self.report({'ERROR'}, "Pick a layered PSD, layer images or both")
            return {'CANCELLED'}
        shot_cam = scene.camera
        if shot_cam.data.type != 'PERSP':
            self.report({'ERROR'}, f"{shot_cam.name} isn't a perspective camera, which this export needs")
            return {'CANCELLED'}
        if self.directory.startswith("//") and not bpy.data.filepath:
            self.report({'ERROR'}, "Save the .blend first, or pick a full folder path (// is next to the .blend)")
            return {'CANCELLED'}
        folder = bpy.path.abspath(self.directory)
        base = bpy.path.clean_name(self.file_name) if self.file_name else self._default_name(context)

        start = time.time()
        changes = _Changes()
        frame = scene.frame_current
        temp_layer = None
        files = []
        wm = context.window_manager
        try:
            framing = frame_shot(context, shot_cam, self.cover_move, self.projection_frame, self.motion_samples)
            size, area = canvas(scene, framing, int(self.scale), self.margin / 100)
            if self.write_psd and max(size) > psd_writer.MAX_SIZE:
                raise RuntimeError(f"the canvas would be {size[0]} x {size[1]} px, over a PSD's "
                                   f"{psd_writer.MAX_SIZE} px: lower the scale or the margins")
            os.makedirs(folder, exist_ok=True)
            layer_dir = os.path.join(folder, base + "_layers") if self.layer_files != 'NONE' else \
                bpy.app.tempdir or folder
            os.makedirs(layer_dir, exist_ok=True)
            cam = projection_camera(context, shot_cam, framing, size, area)

            # Render settings for the export.
            render = scene.render
            changes.set(scene, "camera", cam)
            changes.set(render, "resolution_x", size[0])
            changes.set(render, "resolution_y", size[1])
            changes.set(render, "resolution_percentage", 100)
            changes.set(render, "pixel_aspect_x", 1.0)
            changes.set(render, "pixel_aspect_y", 1.0)
            changes.set(render, "use_border", False)
            changes.set(render, "use_compositing", False)
            changes.set(render, "use_sequencer", False)
            changes.set(render, "use_single_layer", False)
            changes.set(render, "film_transparent", True)
            if self.samples:
                if render.engine == 'CYCLES':
                    changes.set(scene.cycles, "samples", self.samples)
                elif hasattr(scene, "eevee"):
                    changes.set(scene.eevee, "taa_render_samples", self.samples)
            file_format = self.layer_files if self.layer_files != 'NONE' else 'PNG'
            _image_settings(changes, scene, file_format, self.bit_depth)
            ext = ".tif" if file_format == 'TIFF' else ".png"
            atmosphere = {socket: socket.default_value for socket in atmosphere_values(scene)}
            if self.no_atmosphere:
                for socket in atmosphere:
                    changes.set(socket, "default_value", 0.0)

            for vl in scene.view_layers:
                changes.set(vl, "use", False)
            temp_layer = scene.view_layers.new(TEMP_LAYER)
            temp_layer.use = False  # (removed afterwards)

            psd = psd_writer.PSDWriter(size[0], size[1], int(self.bit_depth)) if self.write_psd else None
            jobs = self._jobs(layers)
            wm.progress_begin(0, len(jobs))
            for step, (kind, name) in enumerate(jobs):
                wm.progress_update(step)
                label = {"sky": "Sky", "depth": "Depth", "reference": "Reference", "guides": "Frame Guides"}.get(
                    kind, name)
                print(f"Export Matte Painting: {step + 1}/{len(jobs)} {label}")
                if kind == "guides":
                    thickness = max(2, round(2 * int(self.scale)))
                    pixels = guides(size, area, framing, thickness)
                    path = os.path.join(layer_dir, f"{len(files):02d}_{bpy.path.clean_name(label)}.png")
                    if self.layer_files != 'NONE':
                        self._save_pixels(pixels, path)
                        files.append(path)
                else:
                    path = os.path.join(layer_dir, f"{len(files):02d}_{bpy.path.clean_name(label)}{ext}")
                    layer_changes = _Changes()
                    try:
                        self._setup_job(context, kind, name, layers, temp_layer, framing, layer_changes,
                                        atmosphere)
                        _render(scene, path)
                    finally:
                        layer_changes.restore()
                    files.append(path)
                    pixels = _read(path) if psd else None
                if psd is not None:
                    psd.add_layer(label, pixels, visible=kind not in {"depth", "reference"})
                pixels = None
            if psd is not None:
                psd_path = os.path.join(folder, base + ".psd")
                psd.write(psd_path, icc=_icc_profile(scene))
            self._write_info(folder, base, shot_cam, cam, framing, size, area, layers)
        except RuntimeError as exc:
            self.report({'ERROR'}, f"Export Matte Painting: {exc}")
            return {'CANCELLED'}
        finally:
            wm.progress_end()
            changes.restore()
            if temp_layer is not None:
                scene.view_layers.remove(temp_layer)
            tree = bpy.data.node_groups.get(DEPTH_COMPOSITOR)
            if tree is not None:
                bpy.data.node_groups.remove(tree)
            scene.frame_set(frame)
            if self.layer_files == 'NONE':
                for path in files:
                    if os.path.isfile(path):
                        os.remove(path)

        scene[LAYER_KEY] = json.dumps({
            'VIEW_LAYERS': {i.name: i.use for i in self.view_layer_items},
            'COLLECTIONS': {i.name: i.use for i in self.collection_items},
        })
        where = f"{base}.psd" if self.write_psd else f"{base}_layers"
        notes = []
        if framing.view.frame != frame:
            notes.append(f"painted from frame {framing.view.frame}")
        if framing.behind:
            notes.append(f"{framing.behind} points the shot sees are behind the projection camera "
                         "(try Paint From: Current Frame on another frame)")
        self.report({'INFO'}, f"Exported {where}: {size[0]} x {size[1]} px, {len(files)} layers, "
                              f"{time.time() - start:.0f} s" + (f"; {'; '.join(notes)}" if notes else ""))
        return {'FINISHED'}

    def _jobs(self, layers):
        jobs = [("sky", None)] if self.sky_layer else []
        jobs += [("layer", name) for name in layers]
        if self.depth_layer:
            jobs.append(("depth", None))
        if self.reference:
            jobs.append(("reference", None))
        if self.guides_layer:
            jobs.append(("guides", None))
        return jobs

    def _setup_job(self, context, kind, name, layers, temp_layer, framing, changes, atmosphere):
        """Make the next render show one layer: enable one view layer and set what it shows."""
        scene = context.scene
        reference = scene.view_layers.get(self.reference_layer) or context.view_layer
        if kind == "reference":
            changes.set(reference, "use", True)
            changes.set(scene.render, "film_transparent", False)
            for socket, value in atmosphere.items():  # as the shot renders
                changes.set(socket, "default_value", value)
            return
        if kind == "layer" and self.split == 'VIEW_LAYERS':
            vl = scene.view_layers[name]
            changes.set(vl, "use", True)
            if self.cut_out:
                index = layers.index(name)
                front = set().union(*(_included(scene.view_layers[n]) for n in layers[index + 1:])) \
                    if index + 1 < len(layers) else set()
                _hold_out_front(vl, front, changes)
            return

        # The temporary view layer, set up like the reference one, with objects hidden by layer.
        changes.set(temp_layer, "use", True)
        _copy_collection_flags(reference, temp_layer, changes)
        members = {}  # object: index of the layer it belongs to
        if self.split == 'COLLECTIONS':
            for i, coll_name in enumerate(layers):
                coll = bpy.data.collections.get(coll_name)
                for obj in (coll.all_objects if coll else ()):
                    members.setdefault(obj, i)
            for lc in temp_layer.layer_collection.children:  # ticked collections render, wherever excluded
                if lc.collection.name in layers:
                    changes.set(lc, "exclude", False)
        here = layers.index(name) if kind == "layer" else None
        for obj in scene.objects:
            if not _renders(obj) or obj.hide_render:
                continue
            if kind == "sky":
                changes.set(obj, "hide_render", True)
            elif kind == "layer":
                owner = members.get(obj)
                if owner == here:
                    continue
                if owner is not None and owner > here and self.cut_out:
                    changes.set(obj, "is_holdout", True)
                else:
                    changes.set(obj, "hide_render", True)
        if kind == "sky":
            changes.set(scene.render, "film_transparent", False)
        elif kind == "depth":
            near, far = _depth_range(context, scene.camera, framing)
            _depth_compositor(scene, temp_layer, near, far, changes)
            if scene.render.engine == 'CYCLES':  # transparent edges need a few samples
                changes.set(scene.cycles, "samples", max(scene.cycles.samples, 16))
            view = scene.view_settings
            changes.set(view, "view_transform", 'Standard')
            changes.set(view, "look", 'None')
            changes.set(view, "exposure", 0.0)
            changes.set(view, "gamma", 1.0)
            changes.set(view, "use_curve_mapping", False)

    def _save_pixels(self, pixels, path):
        height, width = pixels.shape[:2]
        img = bpy.data.images.new("EV Matte Guides", width, height, alpha=True, float_buffer=True)
        try:
            img.colorspace_settings.is_data = True
            img.alpha_mode = 'STRAIGHT'
            img.pixels.foreach_set(pixels[::-1].ravel())
            img.filepath_raw = path
            img.file_format = 'PNG'
            img.save()
        finally:
            bpy.data.images.remove(img)

    def _write_info(self, folder, base, shot_cam, cam, framing, size, area, layers):
        info = {
            "shot_camera": shot_cam.name,
            "projection_camera": cam.name,
            "projection_frame": framing.view.frame,
            "canvas_px": list(size),
            "shot_frame_px": _frame_pixels(size, area),
            "scale": int(self.scale),
            "margin_percent": self.margin,
            "layers": layers,
            "atmosphere_off": self.no_atmosphere,
            "cut_out": self.cut_out,
        }
        with open(os.path.join(folder, base + ".json"), "w") as f:
            json.dump(info, f, indent=2)


classes = (EVMatteLayerItem, RENDER_OT_ev_export_matte_painting)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
