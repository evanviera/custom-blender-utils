"""Bake to Texture: turn each selected object's procedural color into an image to paint.

For every material on an object, its color is baked as Cycles' diffuse color pass
(no lighting) into one image per object on its UV map: what feeds the shader's
color input (Principled Base Color, or Color) through a temporary diffuse shader,
or for a mix or group shader, the shader itself. The image then replaces the
procedural color (see Materials below) and Paint Selected picks it to paint.

By default each object gets its own UV map for the bake, EV Bake UV: existing UVs
often overlap or repeat (tiled textures, mirrored halves), which a bake can't use.
It is laid out like a UV packer would (see bake_uv): several unwraps are tried
(the existing maps' own islands, charts grown over the surface, Smart UV Project),
each packed tight at one texel density, and the one giving the surface the most
pixels wins. The existing maps are left as they are, still the render default, so
other textures and UV-based procedurals don't change; only the baked image reads
EV Bake UV, through a UV Map node. Bakes reuse it.

An object already baked is skipped, or by Already Baked: Re-bake bakes its procedural
nodes again (losing paint); Transfer bakes its current image, paint included, onto a
new layout and/or size, reading the old image through the old UVs (no procedural
nodes needed). Either lays out EV Bake UV anew unless New UV Layout is off.

Bake To Palette (see bake_palette) instead gives each object a tiny palette image
of flat colors and gradients, for big objects with few colors such as terrain: the
color is baked at every face corner into a color attribute (or, with Transfer, read
from the object's baked image), grouped into a few colors, and each face's UVs on
its own map, EV Palette UV, are moved onto its color or along a gradient strip.

Bakes use Cycles at one sample, or RAY_SAMPLES when the shader has nodes that trace
rays (Ambient Occlusion, Bevel), whose single samples are noise; then they restore
the render engine, samples, selection and the materials' active outputs. While
an object bakes, every other object is hidden from all rays but shadow rays (see
_others_shadows_only).
"""

import os
from contextlib import contextmanager
from typing import NamedTuple

import numpy as np

import bpy

from . import bake_palette, bake_uv

BAKED_NODE = "EV Baked Color"
BAKED_SHADER = "EV Baked Shader"
BAKE_UV = "EV Bake UV"
UV_NODE = "EV Bake UV Map"
PALETTE_UV = "EV Palette UV"
SAMPLE_ATTR = "EV Palette Sample"  # the colors baked at each face corner, while a palette is made
PREVIOUS_UV = "EV Bake UV Previous"  # the old layout, kept while a transfer reads it
SOURCE_NODE_KEY = "ev_source_node"
SOURCE_SOCKET_KEY = "ev_source_socket"
TEXTURE_DIR = "//baked_textures"

RESOLUTIONS = [
    ('512', "512", "512 × 512"),
    ('1024', "1K", "1024 × 1024"),
    ('2048', "2K", "2048 × 2048"),
    ('4096', "4K", "4096 × 4096"),
    ('8192', "8K", "8192 × 8192 (slow, 256 MB of memory per texture)"),
]


# --- Materials ---
#
# What gets baked and replaced (Bake From):
# - SHADER (default): from the Material Output, step back through nodes that only
#   pass a shader along (a post-effect group such as an atmosphere, a reroute) to
#   the shader that defines the material. Those post effects aren't baked and stay
#   wired as they are.
# - OUTPUT: whatever is plugged into the Material Output, post effects included.
#
# Then, by what that target is:
# - COLOR: a shader with a color input (Principled Base Color, or Color): the baked
#   image replaces what fed that input (also on other outputs whose shader shares it).
# - SHADER: a Mix Shader or a node group making its own shader: a new Principled
#   BSDF using the image replaces it where it was plugged in.
# The replaced nodes stay in the material, unplugged (unless Delete Old Nodes), and
# the image node or the new shader remembers them so Re-bake can bake them again.

NO_COLOR_SHADERS = {'GROUP', 'MIX_SHADER', 'ADD_SHADER'}
DELETED_KEY = "ev_source_deleted"


class Target(NamedTuple):
    mode: str            # 'COLOR' or 'SHADER'
    node: object         # the shader node baked from
    color: object        # COLOR: its color input
    socket: object       # SHADER: the output socket whose links get the new shader


def _outputs(tree):
    return [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL']


def _render_output(tree):
    """The output Cycles renders, and so bakes, with."""
    return tree.get_output_node('CYCLES') or tree.get_output_node('ALL')


def _surface_socket(output):
    if output is None or not output.inputs["Surface"].is_linked:
        return None
    return output.inputs["Surface"].links[0].from_socket


def _linked_shader_inputs(node):
    return [i for i in node.inputs if i.type == 'SHADER' and i.is_linked and i.enabled]


def _color_input(node):
    """The color input that defines a shader's color, or None (mixes, post effects)."""
    if node is None or node.type in {'MIX_SHADER', 'ADD_SHADER'}:
        return None
    if node.type == 'GROUP':
        # A group making its own shader, with a Base Color input (a custom BSDF).
        return None if _linked_shader_inputs(node) else node.inputs.get("Base Color")
    return node.inputs.get("Base Color") or node.inputs.get("Color")


def _baked_node(mat):
    return mat.node_tree.nodes.get(BAKED_NODE) if mat.node_tree else None


def _baked_shader(mat):
    return mat.node_tree.nodes.get(BAKED_SHADER) if mat.node_tree else None


def find_target(mat, bake_from: str = 'SHADER'):
    """What to bake in the material and where the bake goes back in; None if it has no surface."""
    tree = mat.node_tree
    output = _render_output(tree) if tree else None
    socket = _surface_socket(output)
    via = output.inputs["Surface"] if socket is not None else None  # the shader input socket feeds
    baked_shader = _baked_shader(mat)
    for _ in range(64):
        if socket is None:
            return None
        if socket.type != 'SHADER':
            # A color plugged straight into a shader input (rendered as emission): bake that color.
            return Target('COLOR', via.node, via, None)
        node = socket.node
        if node == baked_shader:
            return Target('SHADER', node, None, socket)
        color = _color_input(node)
        if color is not None:
            return Target('COLOR', node, color, None)
        shader_inputs = _linked_shader_inputs(node)
        if bake_from == 'SHADER' and len(shader_inputs) == 1:
            via = shader_inputs[0]
            socket = via.links[0].from_socket  # a post effect: look past it
            continue
        return Target('SHADER', node, None, socket)
    return None


def is_baked(mat, bake_from: str = 'SHADER') -> bool:
    """True if the baked image already drives what the material renders."""
    target = find_target(mat, bake_from)
    if target is None:
        return False
    if target.mode == 'SHADER':
        return target.node == _baked_shader(mat)
    node = _baked_node(mat)
    return node is not None and target.color.is_linked and target.color.links[0].from_node == node


def _stored_socket(mat, holder):
    """The output socket a baked node remembers it replaced, if that node still exists."""
    src = mat.node_tree.nodes.get(holder.get(SOURCE_NODE_KEY, "")) if holder is not None else None
    if src is not None:
        for socket in src.outputs:
            if socket.identifier == holder.get(SOURCE_SOCKET_KEY):
                return socket
    return None


def _remember(holder, socket) -> None:
    if socket is not None and SOURCE_NODE_KEY not in holder:
        holder[SOURCE_NODE_KEY] = socket.node.name
        holder[SOURCE_SOCKET_KEY] = socket.identifier


def _upstream(nodes_from):
    """The given nodes and every node feeding them."""
    seen, stack = set(), list(nodes_from)
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        for inp in node.inputs:
            for link in inp.links:
                stack.append(link.from_node)
    return seen


def _make_materials_own(obj, report):
    """Give the object its own copy of any material another (non-linked) object uses,
    so wiring in the baked texture doesn't change that other object."""
    for slot in obj.material_slots:
        mat = slot.material
        if mat is None:
            continue
        shared = [
            o for o in bpy.data.objects
            if o.data != obj.data and any(s.material == mat for s in o.material_slots)
        ]
        if shared:
            copy = mat.copy()
            copy.name = f"{mat.name} ({obj.name})"
            slot.material = copy
            report.append(f"{obj.name}: gave it its own copy of {mat.name} (shared with {shared[0].name})")


# --- Images ---

def _image_for(obj, size: int):
    name = f"{obj.name} Color"
    img = bpy.data.images.get(name)
    if img is not None and img.source in {'GENERATED', 'FILE'}:
        if tuple(img.size) != (size, size):
            img.scale(size, size)
        return img
    img = bpy.data.images.new(name, size, size, alpha=True)
    img.generated_color = (0.0, 0.0, 0.0, 1.0)
    return img


def _store_image(img) -> str:
    """Save the bake next to the .blend (baked_textures/), or pack it into an unsaved file."""
    if not bpy.data.filepath:
        img.pack()
        return "packed into the .blend (save the .blend to keep it)"
    folder = bpy.path.abspath(TEXTURE_DIR)
    os.makedirs(folder, exist_ok=True)
    filename = bpy.path.clean_name(img.name) + ".png"
    path = os.path.join(folder, filename)
    img.filepath_raw = path
    img.file_format = 'PNG'
    img.save()
    img.filepath = f"{TEXTURE_DIR}/{filename}"
    return f"saved to {TEXTURE_DIR}/{filename}"


# --- Bake ---

class NothingToRebake(Exception):
    pass


RAY_SAMPLES = 64  # Auto samples for shaders with ray-traced nodes: their noise is under 2/255 (p99)
RAY_NODES = {'AMBIENT_OCCLUSION', 'BEVEL'}


def _ray_nodes(mats) -> list:
    """The names of the kinds of node that trace rays in the materials (their node groups included)."""
    found, seen, stack = {}, set(), [m.node_tree for m in mats if m.node_tree]
    while stack:
        tree = stack.pop()
        if tree in seen:
            continue
        seen.add(tree)
        for n in tree.nodes:
            if n.type in RAY_NODES and not n.mute:
                found[n.type] = n.bl_rna.name
            if n.type == 'GROUP' and n.node_tree:
                stack.append(n.node_tree)
    return sorted(found.values())


# Every kind of ray but shadow rays, as Object > Visibility > Ray Visibility names them.
NON_SHADOW_RAYS = ("visible_camera", "visible_diffuse", "visible_glossy", "visible_transmission",
                   "visible_volume_scatter")


@contextmanager
def _others_shadows_only(context, obj):
    """Hide every object but obj from all rays but shadow rays, for the length of a bake.

    A color bake reads only obj's own shader, and Ambient Occlusion nodes find other objects with
    shadow rays, so the bake doesn't change. Cycles does still send other rays to the rest of the
    scene, and shading some objects there crashes Blender 5.2: an emission material whose image
    texture is projected from a camera object read outside its image (EXC_BAD_ACCESS in
    kernel_image_interp)."""
    depsgraph = context.evaluated_depsgraph_get()
    others = set(context.scene.objects)
    for inst in depsgraph.object_instances:  # objects in instanced collections, and instancers
        others.add(inst.object.original)
        if inst.parent is not None:
            others.add(inst.parent.original)
    others.discard(obj)
    hidden = []
    for o in others:
        for flag in NON_SHADOW_RAYS:
            if getattr(o, flag, False):
                try:
                    setattr(o, flag, False)
                except (AttributeError, RuntimeError):  # linked from a library: left as it is
                    break
                hidden.append((o, flag))
    try:
        yield
    finally:
        for o, flag in hidden:
            setattr(o, flag, True)


class _Setup:
    """Temporary nodes that make one material show only its color to the bake."""

    def __init__(self, mat, img, uv_name, bake_from):
        self.mat = mat
        tree = mat.node_tree
        nodes, links = tree.nodes, tree.links
        target = find_target(mat, bake_from)
        self.bake_from = bake_from
        image_node = _baked_node(mat)
        baked_shader = _baked_shader(mat)

        # What to bake, and which way to wire the result in.
        self.mode = target.mode if target else 'SHADER'
        self.color = target.color if target else None
        self.socket = target.socket if target else None
        self.source = None
        if target is None:
            pass  # no surface: bake the viewport color
        elif target.mode == 'COLOR':
            if target.color.is_linked and target.color.links[0].from_node != image_node:
                self.source = target.color.links[0].from_socket
            elif image_node is not None:  # re-bake
                if image_node.get(DELETED_KEY):
                    raise NothingToRebake(f"{mat.name}: its procedural nodes were deleted, nothing to re-bake "
                                          "(Transfer works without them)")
                self.source = _stored_socket(mat, image_node)  # None: the input's own color
        elif target.node == baked_shader:  # re-bake a replaced shader
            if baked_shader.get(DELETED_KEY):
                raise NothingToRebake(f"{mat.name}: its procedural nodes were deleted, nothing to re-bake "
                                      "(Transfer works without them)")
            self.source = _stored_socket(mat, baked_shader)
        else:
            self.source = target.socket

        if image_node is None:
            image_node = nodes.new("ShaderNodeTexImage")
            image_node.name = BAKED_NODE
            image_node.label = "Baked Color"
            anchor = target.node if target else _render_output(tree)
            if anchor is not None:
                image_node.location = (anchor.location.x - 600, anchor.location.y + 300)
        image_node.image = img
        self.image_node = image_node
        uv_node = nodes.get(UV_NODE)
        if uv_node is None:
            uv_node = nodes.new("ShaderNodeUVMap")
            uv_node.name = UV_NODE
            uv_node.location = (image_node.location.x - 220, image_node.location.y - 120)
        uv_node.uv_map = uv_name
        links.new(uv_node.outputs["UV"], image_node.inputs["Vector"])

        # A temporary Cycles output, the only active one, showing just the color.
        self.was_active = {n.name: n.is_active_output for n in _outputs(tree)}
        self.temp = []
        out = nodes.new("ShaderNodeOutputMaterial")
        out.target = 'CYCLES'
        self.temp.append(out)
        if self.mode == 'SHADER' and self.source is not None:
            links.new(self.source, out.inputs["Surface"])
        else:
            diffuse = nodes.new("ShaderNodeBsdfDiffuse")
            self.temp.append(diffuse)
            if self.source is not None:
                links.new(self.source, diffuse.inputs["Color"])
            elif self.color is not None and self.color.type != 'SHADER':  # (a shader input has no color)
                diffuse.inputs["Color"].default_value = self.color.default_value
            else:
                diffuse.inputs["Color"].default_value = mat.diffuse_color
            links.new(diffuse.outputs["BSDF"], out.inputs["Surface"])
        for n in _outputs(tree):
            if n != out:
                n.is_active_output = False
        out.is_active_output = True
        nodes.active = image_node  # the bake writes to the active image node

    def finish(self, connect: bool, delete_old: bool = False) -> int:
        """Remove the temporary nodes and wire the bake in; returns how many old nodes were deleted."""
        tree = self.mat.node_tree
        nodes, links = tree.nodes, tree.links
        for n in self.temp:
            nodes.remove(n)
        for n in _outputs(tree):
            n.is_active_output = self.was_active.get(n.name, False)
        node = self.image_node
        nodes.active = node
        if not connect:
            return 0

        old = _upstream([self.source.node]) if self.source is not None else set()
        if self.mode == 'COLOR':
            holder = node
            _remember(node, self.source)
            links.new(node.outputs["Color"], self.color)
            # The same color on other outputs (say, a separate EEVEE output).
            for out in _outputs(tree):
                sock = _surface_socket(out)
                color = _color_input(sock.node) if sock is not None else None
                if color is None or color == self.color:
                    continue
                if self.source is not None and color.is_linked and color.links[0].from_socket == self.source:
                    links.new(node.outputs["Color"], color)
        else:
            shader = _baked_shader(self.mat)
            if shader is None:
                shader = nodes.new("ShaderNodeBsdfPrincipled")
                shader.name = BAKED_SHADER
                shader.label = "Baked Shader"
                shader.location = (node.location.x + 300, node.location.y)
            holder = shader
            _remember(shader, self.source)
            links.new(node.outputs["Color"], shader.inputs["Base Color"])
            if self.socket is not None and self.socket.node != shader:
                # Plug it in wherever the replaced shader went (post effects stay after it).
                for link in list(self.socket.links):
                    links.new(shader.outputs["BSDF"], link.to_socket)
            if self.bake_from == 'OUTPUT' or self.socket is None:
                for out in _outputs(tree):
                    links.new(shader.outputs["BSDF"], out.inputs["Surface"])

        if not delete_old or not old:
            return 0
        keep = _upstream(_outputs(tree)) | {node, nodes.get(UV_NODE), _baked_shader(self.mat)}
        doomed = [n for n in old if n not in keep]
        for n in doomed:
            nodes.remove(n)
        if doomed:
            holder[DELETED_KEY] = True
            holder.pop(SOURCE_NODE_KEY, None)
            holder.pop(SOURCE_SOCKET_KEY, None)
        return len(doomed)


def _deleted(mat) -> bool:
    """True if a bake in mat deleted the procedural nodes it replaced."""
    return any(h is not None and h.get(DELETED_KEY) for h in (_baked_node(mat), _baked_shader(mat)))


def _baked_image(mats):
    """The image an earlier bake put in these materials, or None."""
    for mat in mats:
        node = _baked_node(mat)
        if node is not None and node.image is not None:
            return node.image
    return None


def _baked_uv(obj, mats):
    """The UV map the baked image is read through: its UV Map node's, else the render map's."""
    uvs = obj.data.uv_layers
    for mat in mats:
        node = mat.node_tree.nodes.get(UV_NODE)
        if node is not None and node.uv_map in uvs:
            return node.uv_map
    render = next((u for u in uvs if u.active_render), None)
    return render.name if render is not None else None


def _new_uv(me, name: str) -> None:
    """A new UV map, leaving the active and render maps as they were."""
    active = me.uv_layers.active.name if me.uv_layers.active is not None else None
    render = next((u.name for u in me.uv_layers if u.active_render), None)
    me.uv_layers.new(name=name, do_init=False)
    if active is not None:
        me.uv_layers.active = me.uv_layers[active]
    if render is not None:
        me.uv_layers[render].active_render = True


def _palette_image(obj):
    name = f"{obj.name} Palette"
    img = bpy.data.images.get(name)
    if img is not None and img.source in {'GENERATED', 'FILE'}:
        return img
    return bpy.data.images.new(name, 8, 8, alpha=True)


def _sample_corners(me, img, uv_name: str) -> np.ndarray:
    """The image's color at every face corner, as display sRGB (loops, 3): each corner read a
    little inside its face, clear of the bake margin at island edges."""
    width, height = img.size
    pixels = np.empty(width * height * 4, np.float32)
    img.pixels.foreach_get(pixels)
    pixels = pixels.reshape(height, width, 4)[..., :3]
    if img.is_float:  # float images hold linear color, byte images display color
        pixels = bake_palette.srgb(pixels)
    uv = np.empty(len(me.loops) * 2, np.float32)
    me.uv_layers[uv_name].uv.foreach_get("vector", uv)
    uv = uv.reshape(-1, 2).astype(np.float64)
    loop_face = bake_palette.read_mesh(me).loop_face
    count = np.bincount(loop_face, minlength=len(me.polygons))[:, None]
    centre = np.stack([np.bincount(loop_face, uv[:, i], len(me.polygons)) for i in range(2)], 1) / np.maximum(count, 1)
    uv += 0.15 * (centre[loop_face] - uv)
    x = np.clip((np.mod(uv[:, 0], 1.0) * width).astype(np.int64), 0, width - 1)
    y = np.clip((np.mod(uv[:, 1], 1.0) * height).astype(np.int64), 0, height - 1)
    return pixels[y, x]


def _use_image(mat, img, uv_name: str) -> None:
    """Point the material's baked image node at img, read through uv_name."""
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    node = nodes.get(BAKED_NODE)
    if node is None:
        return
    node.image = img
    uv_node = nodes.get(UV_NODE)
    if uv_node is None:
        uv_node = nodes.new("ShaderNodeUVMap")
        uv_node.name = UV_NODE
        uv_node.location = (node.location.x - 220, node.location.y - 120)
    uv_node.uv_map = uv_name
    links.new(uv_node.outputs["UV"], node.inputs["Vector"])


def _copy_uv(me, src: str, dst: str) -> None:
    """A copy of UV map src named dst, leaving the render map as it was."""
    render = next((u.name for u in me.uv_layers if u.active_render), None)
    uv = np.empty(len(me.loops) * 2, np.float32)
    me.uv_layers[src].uv.foreach_get("vector", uv)
    layer = me.uv_layers.new(name=dst, do_init=False)
    me.uv_layers[layer.name].uv.foreach_set("vector", uv)
    if render is not None:
        me.uv_layers[render].active_render = True


class _TransferSetup:
    """Temporary nodes that make one material show its old baked image, read through the old UVs,
    for the bake to write into the image on the new UVs."""

    def __init__(self, mat, img, source, source_uv: str, uv_name: str):
        self.mat = mat
        tree = mat.node_tree
        nodes, links = tree.nodes, tree.links
        self.was_active = {n.name: n.is_active_output for n in _outputs(tree)}
        self.temp = []

        def temp(kind):
            node = nodes.new(kind)
            self.temp.append(node)
            return node

        read_uv = temp("ShaderNodeUVMap")
        read_uv.uv_map = source_uv
        read = temp("ShaderNodeTexImage")
        read.image = source
        read.interpolation = 'Cubic'  # smooth when the image grows
        read.extension = 'EXTEND'
        links.new(read_uv.outputs["UV"], read.inputs["Vector"])
        diffuse = temp("ShaderNodeBsdfDiffuse")
        links.new(read.outputs["Color"], diffuse.inputs["Color"])
        out = temp("ShaderNodeOutputMaterial")
        out.target = 'CYCLES'
        links.new(diffuse.outputs["BSDF"], out.inputs["Surface"])
        for n in _outputs(tree):
            n.is_active_output = n == out

        # Where the bake goes: the material's baked image node, or a temporary one if it has none
        # (a material added since: the bake writes every material's faces).
        write = _baked_node(mat)
        if write is None or write.image != img:
            write = temp("ShaderNodeTexImage")
            write.image = img
        self.uv_node = nodes.get(UV_NODE) if write.name == BAKED_NODE else None
        write_uv = temp("ShaderNodeUVMap")
        write_uv.uv_map = uv_name
        self.vector_from = write.inputs["Vector"].links[0].from_socket if write.inputs["Vector"].is_linked else None
        links.new(write_uv.outputs["UV"], write.inputs["Vector"])
        self.write = write
        nodes.active = write  # the bake writes to the active image node

    def finish(self, uv_name) -> None:
        """Remove the temporary nodes; with uv_name, the baked image is read through that map from now on."""
        tree = self.mat.node_tree
        nodes, links = tree.nodes, tree.links
        write = self.write if self.write.name == BAKED_NODE else None
        for n in self.temp:
            nodes.remove(n)
        for n in _outputs(tree):
            n.is_active_output = self.was_active.get(n.name, False)
        if write is None:
            return
        if self.vector_from is not None:
            links.new(self.vector_from, write.inputs["Vector"])
        if uv_name is None:
            return
        uv_node = self.uv_node
        if uv_node is None:
            uv_node = nodes.new("ShaderNodeUVMap")
            uv_node.name = UV_NODE
            uv_node.location = (write.location.x - 220, write.location.y - 120)
        uv_node.uv_map = uv_name
        links.new(uv_node.outputs["UV"], write.inputs["Vector"])
        nodes.active = write


def _bake_uv(context, obj, mode: str, margin: int, size: int, relayout: bool = False, search: float = 0.0):
    """The UV map to bake onto, made active for the bake; (name, note) or (None, reason)."""
    uvs = obj.data.uv_layers
    if mode == 'EXISTING' and uvs.active is not None and uvs.active.name != BAKE_UV:
        return uvs.active.name, None
    layer = uvs.get(BAKE_UV)
    if layer is not None and not relayout:
        uvs.active = layer
        return layer.name, None
    if layer is None:
        if len(uvs) >= 8:
            return None, "it already has 8 UV maps, Blender's limit (remove one, or bake with Existing UVs)"
        render = next((u for u in uvs if u.active_render), None)
        layer = uvs.new(name=BAKE_UV, do_init=False)
        if render is not None:
            render.active_render = True  # other textures keep their UVs
    uvs.active = layer
    # Islands the bake margin apart: each one's margin meets its neighbour's halfway.
    gap = max(2, margin) / size
    best = bake_uv.lay_out(context, obj, BAKE_UV, gap, search)
    obj.data.uv_layers.active = obj.data.uv_layers[BAKE_UV]  # (layer is stale after the mode switches)
    if best is None:
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.smart_project(angle_limit=bake_uv.SMART_ANGLE, island_margin=gap, area_weight=0.0)
        bpy.ops.object.mode_set(mode='OBJECT')
        obj.data.uv_layers.active = obj.data.uv_layers[BAKE_UV]
        return BAKE_UV, f"unwrapped a new {BAKE_UV} map with Smart UV Project (no packed layout worked)"
    note = f"laid out {BAKE_UV} from {best.label}, covering {best.coverage:.0%} of the texture"
    if best.overlap > bake_uv.MAX_OVERLAP:
        note += f" ({best.overlap:.1%} of the surface still overlaps: those faces share pixels)"
    return BAKE_UV, note


def _select_only(context, obj) -> None:
    for o in context.view_layer.objects:
        o.select_set(o == obj)
    context.view_layer.objects.active = obj


class OBJECT_OT_ev_bake_to_texture(bpy.types.Operator):
    """Bake each selected object's procedural color into an image texture on its UVs, or into a small
    palette of colors and gradients its UVs point at, and use that image in place of the procedural nodes"""

    bl_idname = "object.ev_bake_to_texture"
    bl_label = "Bake to Texture"
    bl_options = {'REGISTER', 'UNDO'}

    bake_to: bpy.props.EnumProperty(
        name="Bake To",
        items=[
            ('TEXTURE', "Texture", "An image covering the whole surface, laid out on its own UVs, to paint on"),
            ('PALETTE', "Palette",
             f"A tiny image of a few colors and gradients, with each face's UVs ({PALETTE_UV}) moved onto its "
             "color: for big objects with few colors, such as terrain. Recolor a swatch to recolor every face "
             "using it. Detail smaller than a face is lost, and it isn't for painting"),
        ],
        default='TEXTURE',
    )
    resolution: bpy.props.EnumProperty(name="Resolution", items=RESOLUTIONS, default='2048')
    samples: bpy.props.IntProperty(
        name="Samples",
        description="Cycles samples per pixel (or face corner, for a palette). 0 (Auto): 1 for plain procedural "
                    f"nodes, {RAY_SAMPLES} when the shader has nodes that trace rays (Ambient Occlusion, Bevel), "
                    "whose single samples are speckled noise. More is smoother and slower",
        default=0, min=0, soft_max=4096, max=65536,
    )
    margin: bpy.props.IntProperty(
        name="Margin", description="Pixels the bake extends past UV island edges, so seams don't show",
        default=16, min=0, max=64,
    )
    uv_mode: bpy.props.EnumProperty(
        name="UVs",
        items=[
            ('NEW', "New Bake UVs",
             f"Lay out a dedicated {BAKE_UV} map for the baked image only: the best of several unwraps "
             "(existing maps' islands, grown charts, Smart UV Project), packed tight at one texel density. "
             "Existing UV maps stay as they are and keep driving everything else"),
            ('EXISTING', "Existing UVs",
             "Bake onto the active UV map. Only for clean UVs: overlapping or repeating UVs (tiling, "
             "mirroring) bake the same pixels several times. Objects without UVs get new ones"),
        ],
        default='NEW',
    )
    pack_search: bpy.props.FloatProperty(
        name="Pack Search", subtype='TIME_ABSOLUTE', unit='TIME_ABSOLUTE',
        description=f"Seconds per object spent repacking a new {BAKE_UV} map tighter (a heuristic search, "
                    "trying other island orders and turns); 0 packs once",
        default=2.0, min=0.0, soft_max=10.0, max=60.0,
    )
    palette_colors: bpy.props.IntProperty(
        name="Colors", description="How many colors the palette holds (gradients run between them)",
        default=16, min=2, max=64,
    )
    palette_gradients: bpy.props.BoolProperty(
        name="Gradients",
        description="Let a face blend between two palette colors along a gradient strip, where that fits it "
                    "clearly better than one flat color",
        default=True,
    )
    palette_cleanup: bpy.props.IntProperty(
        name="Clean Up",
        description="Passes smoothing away specks: colors averaged with neighbouring vertices (gradients), "
                    "or a face unlike all its neighbours taking their color (flat). 0 keeps every speck",
        default=1, min=0, max=5,
    )
    connect: bpy.props.BoolProperty(
        name="Use Baked Texture",
        description="Plug the baked image into the color in place of the procedural nodes (they stay in the material)",
        default=True,
    )
    bake_from: bpy.props.EnumProperty(
        name="Bake From",
        items=[
            ('SHADER', "Shader",
             "Bake the shader that defines the material (its Principled BSDF, say), looking past nodes after it "
             "that only pass a shader along to the Material Output, such as an atmosphere group: those aren't "
             "baked and stay wired in"),
            ('OUTPUT', "Material Output",
             "Bake everything plugged into the Material Output, post effects included, and replace all of it. "
             "It bakes surface color, so glow a post effect adds with emission isn't captured"),
        ],
        default='SHADER',
    )
    delete_old: bpy.props.BoolProperty(
        name="Delete Old Nodes",
        description="Delete the procedural nodes the baked texture replaces (those feeding nothing else). "
                    "Cleaner, but those objects can't be re-baked",
        default=False,
    )
    already: bpy.props.EnumProperty(
        name="Already Baked",
        items=[
            ('SKIP', "Skip", "Leave objects already baked as they are"),
            ('TRANSFER', "Transfer",
             "Keep the baked image, painting included, and bake it onto a new UV layout and/or the size above, "
             "reading it through its old UVs. Needs no procedural nodes"),
            ('REBAKE', "Re-bake",
             "Bake again from the procedural nodes, replacing the baked image and anything painted on it"),
        ],
        default='SKIP',
    )
    relayout: bpy.props.BoolProperty(
        name="New UV Layout",
        description=f"When transferring or re-baking, lay out {BAKE_UV} anew (off: keep its layout, "
                    "change only the size)",
        default=True,
    )
    paint_after: bpy.props.BoolProperty(
        name="Start Painting", description="Paint the active object's baked texture afterwards", default=True,
    )

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'PAINT_TEXTURE'} and any(
            o.type == 'MESH' for o in context.selected_objects
        )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=340, title="Bake Selected to Texture")

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        texture = self.bake_to == 'TEXTURE'
        layout.prop(self, "bake_to", expand=True)
        if texture:
            layout.prop(self, "resolution", expand=True)
            layout.prop(self, "margin")
            layout.prop(self, "uv_mode", expand=True)
            sub = layout.column()
            sub.active = self.uv_mode == 'NEW'
            sub.prop(self, "pack_search")
        else:
            layout.prop(self, "palette_colors")
            layout.prop(self, "palette_gradients")
            layout.prop(self, "palette_cleanup")
        layout.prop(self, "samples")
        layout.prop(self, "already", expand=True)
        if texture:
            sub = layout.column()
            sub.active = self.uv_mode == 'NEW' and self.already != 'SKIP'
            sub.prop(self, "relayout")
        layout.prop(self, "bake_from", expand=True)
        layout.prop(self, "connect")
        sub = layout.column()
        sub.active = self.connect
        sub.prop(self, "delete_old")
        if texture:
            layout.prop(self, "paint_after")
        names = [o.name for o in context.selected_objects if o.type == 'MESH']
        each = f"one {self.resolution} px texture each" if texture else "one small palette image each"
        layout.label(text=f"{len(names)} object(s): {each}", icon='INFO')

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        scene = context.scene
        size = int(self.resolution)
        objects = [o for o in context.selected_objects if o.type == 'MESH']
        active = context.view_layer.objects.active
        selected = list(context.selected_objects)
        notes, baked, done_meshes = [], [], {}

        engine = scene.render.engine
        samples = scene.cycles.samples if hasattr(scene, "cycles") else None
        try:
            scene.render.engine = 'CYCLES'
            for obj in objects:
                self._bake_object(context, obj, size, notes, baked, done_meshes)
        finally:
            scene.render.engine = engine
            if samples is not None:
                scene.cycles.samples = samples
            for o in context.view_layer.objects:
                o.select_set(o in selected)
            context.view_layer.objects.active = active

        for note in notes:
            print("Bake to Texture:", note)
        if not baked:
            self.report({'WARNING'}, notes[0] if notes else "Nothing was baked")
            return {'CANCELLED'}

        msg = (f"Baked {len(baked)} texture(s) at {size} px" if self.bake_to == 'TEXTURE'
               else f"Baked {len(baked)} palette(s)")
        if notes:
            msg += f"; {notes[0]}" + (f" (+{len(notes) - 1} more in the console)" if len(notes) > 1 else "")
        self.report({'INFO'}, msg)

        if self.bake_to == 'TEXTURE' and self.paint_after and self.connect and active in [o for o, _img in baked]:
            img = next(img for o, img in baked if o == active)
            try:
                bpy.ops.paint.ev_paint_selected(image=img.name)
            except RuntimeError as exc:
                self.report({'WARNING'}, f"Baked, but couldn't start painting: {exc}")
        return {'FINISHED'}

    def _bake_object(self, context, obj, size, notes, baked, done_meshes) -> None:
        if not obj.visible_get():
            notes.append(f"{obj.name}: skipped, it's hidden")
            return
        if obj.data in done_meshes:
            notes.append(f"{obj.name}: shares its mesh with {done_meshes[obj.data]}, so it uses that texture")
            return
        mats = [s.material for s in obj.material_slots if s.material is not None and s.material.use_nodes]
        if not mats:
            notes.append(f"{obj.name}: skipped, no node material to bake")
            return
        transfer = self.already == 'TRANSFER' and _baked_image(mats) is not None
        context.scene.cycles.samples = self.samples or 1  # a transfer only reads an image
        if transfer and self.bake_to == 'TEXTURE':
            self._transfer(context, obj, mats, size, notes, baked, done_meshes)
            return
        if not transfer:
            if self.already == 'SKIP' and all(is_baked(m, self.bake_from) for m in mats):
                notes.append(f"{obj.name}: already baked (set Already Baked to Transfer or Re-bake to redo it)")
                return
            gone = next((m for m in mats if is_baked(m, self.bake_from) and _deleted(m)), None)
            if gone is not None:  # say so before the UVs or the image change
                notes.insert(0, f"{gone.name}: its procedural nodes were deleted, nothing to re-bake "
                                "(Transfer works without them)")
                return
            rays = [] if self.samples else _ray_nodes(mats)
            if rays:
                # One sample of a ray-traced node is speckled noise: average many.
                context.scene.cycles.samples = RAY_SAMPLES
                notes.append(f"{obj.name}: baked at {RAY_SAMPLES} samples to smooth its {' and '.join(rays)} "
                             "(set Samples to change that)")
        if self.bake_to == 'PALETTE':
            self._palette(context, obj, mats, transfer, notes, baked, done_meshes)
            return

        _select_only(context, obj)
        relayout = self.already == 'REBAKE' and self.relayout
        uv_name, uv_note = _bake_uv(context, obj, self.uv_mode, self.margin, size, relayout=relayout,
                                    search=self.pack_search)
        if uv_name is None:
            notes.append(f"{obj.name}: skipped, {uv_note}")
            return
        if uv_note:
            notes.append(f"{obj.name}: {uv_note}")

        _make_materials_own(obj, notes)
        mats = list(dict.fromkeys(
            s.material for s in obj.material_slots if s.material is not None and s.material.use_nodes
        ))
        img = _image_for(obj, size)
        setups = []
        try:
            for mat in mats:
                already = is_baked(mat, self.bake_from)
                setup = _Setup(mat, img, uv_name, self.bake_from)
                setups.append(setup)
                if setup.mode == 'SHADER' and self.connect and not already:
                    notes.append(
                        f"{mat.name}: its shader has no single color input (a mix or group), so a new "
                        f"Principled BSDF with the texture takes its place"
                    )
            # Diffuse color only: no lighting, and the temporary nodes show just the color.
            with _others_shadows_only(context, obj):
                bpy.ops.object.bake(
                    type='DIFFUSE', pass_filter={'COLOR'}, margin=self.margin, margin_type='EXTEND',
                    use_clear=True, target='IMAGE_TEXTURES', use_selected_to_active=False,
                )
        except (RuntimeError, NothingToRebake) as exc:
            for setup in setups:
                setup.finish(connect=False)
            reason = str(exc).strip()
            notes.insert(0, reason if isinstance(exc, NothingToRebake) else f"{obj.name}: bake failed: {reason}")
            return
        deleted = sum(setup.finish(connect=self.connect, delete_old=self.delete_old) for setup in setups)
        if deleted:
            notes.append(f"{obj.name}: deleted {deleted} old procedural node(s)")

        where = _store_image(img)
        done_meshes[obj.data] = obj.name
        baked.append((obj, img))
        print(f"Bake to Texture: {obj.name} -> {img.name}, {where}")

    def _palette(self, context, obj, mats, transfer: bool, notes, baked, done_meshes) -> None:
        """Bake the object's color at every face corner (or, transferring, read it from its baked
        image) and replace it with a palette of colors and gradients its UVs point at."""
        me = obj.data
        if me.uv_layers.get(PALETTE_UV) is None and len(me.uv_layers) >= 8:
            notes.append(f"{obj.name}: skipped, it already has 8 UV maps, Blender's limit (remove one)")
            return
        _select_only(context, obj)
        setups = []
        if transfer:
            source = _baked_image(mats)
            source_uv = _baked_uv(obj, mats)
            if not source.has_data and source.source == 'FILE':
                source.reload()
            if source_uv is None or not source.size[0]:
                notes.append(f"{obj.name}: skipped, can't read its baked image {source.name}")
                return
            corners = _sample_corners(me, source, source_uv)
            img = _palette_image(obj)
        else:
            _make_materials_own(obj, notes)
            mats = list(dict.fromkeys(
                s.material for s in obj.material_slots if s.material is not None and s.material.use_nodes
            ))
            img = _palette_image(obj)
            if me.uv_layers.get(PALETTE_UV) is None:
                _new_uv(me, PALETTE_UV)
            colors = me.color_attributes
            was = colors.active_color_index, colors.render_color_index
            sample = colors.new(SAMPLE_ATTR, 'FLOAT_COLOR', 'CORNER').name
            colors.active_color = colors[sample]
            try:
                for mat in mats:
                    setups.append(_Setup(mat, img, PALETTE_UV, self.bake_from))
                with _others_shadows_only(context, obj):
                    bpy.ops.object.bake(
                        type='DIFFUSE', pass_filter={'COLOR'}, target='VERTEX_COLORS', use_clear=True,
                        use_selected_to_active=False,
                    )
                data = np.empty(len(me.loops) * 4, np.float32)
                colors[sample].data.foreach_get("color", data)
                corners = bake_palette.srgb(data.reshape(-1, 4)[:, :3])
            except (RuntimeError, NothingToRebake) as exc:
                for setup in setups:
                    setup.finish(connect=False)
                reason = str(exc).strip()
                notes.insert(0, reason if isinstance(exc, NothingToRebake) else f"{obj.name}: bake failed: {reason}")
                return
            finally:
                colors.remove(colors[sample])
                if was[0] < len(colors):
                    colors.active_color_index = was[0]
                if was[1] < len(colors):
                    colors.render_color_index = was[1]

        result = bake_palette.build(bake_palette.read_mesh(me), corners, self.palette_colors,
                                    self.palette_gradients, self.palette_cleanup)
        height, width = result.pixels.shape[:2]
        if tuple(img.size) != (width, height):
            img.scale(width, height)
        img.pixels.foreach_set(result.pixels.astype(np.float32).ravel())
        if me.uv_layers.get(PALETTE_UV) is None:
            _new_uv(me, PALETTE_UV)
        me.uv_layers[PALETTE_UV].uv.foreach_set("vector", result.uv.astype(np.float32).ravel())

        if transfer:
            for mat in dict.fromkeys(mats):
                _use_image(mat, img, PALETTE_UV)
        else:
            deleted = sum(setup.finish(connect=self.connect, delete_old=self.delete_old) for setup in setups)
            if deleted:
                notes.append(f"{obj.name}: deleted {deleted} old procedural node(s)")
        for mat in dict.fromkeys(mats):
            node = _baked_node(mat)
            if node is not None and node.image == img:
                node.interpolation = 'Linear' if result.gradients else 'Closest'

        where = _store_image(img)
        done_meshes[obj.data] = obj.name
        baked.append((obj, img))
        gradients = f" and {result.gradients} gradients" if result.gradients else ""
        notes.append(f"{obj.name}: {result.colors} colors{gradients} in a {width}x{height} px palette, "
                     f"typically {result.error:.0f}/255 off the {'baked image' if transfer else 'material'}")
        print(f"Bake to Texture: {obj.name} -> {img.name}, {where}")

    def _transfer(self, context, obj, mats, size, notes, baked, done_meshes) -> None:
        """Bake the object's current baked image onto its new layout and size, paint included."""
        me = obj.data
        img = _baked_image(mats)
        if not img.has_data and img.source == 'FILE':
            img.reload()
        width, height = img.size
        if not width or not height:
            notes.append(f"{obj.name}: skipped, its baked image {img.name} has no pixels (is its file missing?)")
            return
        old_uv = _baked_uv(obj, mats)
        if old_uv is None:
            notes.append(f"{obj.name}: skipped, can't tell which UV map its baked image uses")
            return
        _select_only(context, obj)

        source = None
        source_uv = old_uv
        try:
            relayout = self.uv_mode == 'NEW' and self.relayout
            if relayout and old_uv == BAKE_UV:
                # The new layout overwrites EV Bake UV: keep the old one to read the image through.
                if len(me.uv_layers) >= 8:
                    notes.append(f"{obj.name}: skipped, it has 8 UV maps, Blender's limit, and a transfer "
                                 "to a new layout needs one more for a moment (turn off New UV Layout)")
                    return
                _copy_uv(me, old_uv, PREVIOUS_UV)
                source_uv = PREVIOUS_UV
            uv_name, uv_note = _bake_uv(context, obj, self.uv_mode, self.margin, size, relayout=relayout,
                                        search=self.pack_search)
            if uv_name is None:
                notes.append(f"{obj.name}: skipped, {uv_note}")
                return
            if uv_note:
                notes.append(f"{obj.name}: {uv_note}")

            # A copy of the image as it is now (paint included) to read from, then the image itself is
            # resized and baked into, so the materials keep using it.
            pixels = np.empty(width * height * 4, np.float32)
            img.pixels.foreach_get(pixels)
            source = bpy.data.images.new(f"{img.name} (transfer)", width, height, alpha=True,
                                         float_buffer=img.is_float)
            source.colorspace_settings.name = img.colorspace_settings.name
            source.pixels.foreach_set(pixels)
            # A palette isn't resized into a texture: the texture gets its own image.
            from_palette = img == bpy.data.images.get(f"{obj.name} Palette")
            target = _image_for(obj, size) if from_palette else img
            nodes = [n for n in map(_baked_node, dict.fromkeys(mats)) if n is not None and n.image == img]
            was = [(n, n.image, n.interpolation) for n in nodes]
            if from_palette:
                for n in nodes:
                    n.image, n.interpolation = target, 'Linear'
            elif tuple(img.size) != (size, size):
                img.scale(size, size)

            setups = []
            try:
                for mat in dict.fromkeys(mats):
                    setups.append(_TransferSetup(mat, target, source, source_uv, uv_name))
                with _others_shadows_only(context, obj):
                    bpy.ops.object.bake(
                        type='DIFFUSE', pass_filter={'COLOR'}, margin=self.margin, margin_type='EXTEND',
                        use_clear=True, target='IMAGE_TEXTURES', use_selected_to_active=False,
                    )
            except RuntimeError as exc:
                for setup in setups:
                    setup.finish(None)
                for n, image, interpolation in was:
                    n.image, n.interpolation = image, interpolation
                if not from_palette:
                    img.scale(width, height)
                    img.pixels.foreach_set(pixels)  # as it was, paint and all
                notes.insert(0, f"{obj.name}: transfer failed: {str(exc).strip()}")
                return
            for setup in setups:
                setup.finish(uv_name)
        finally:
            if source is not None:
                bpy.data.images.remove(source)
            if me.uv_layers.get(PREVIOUS_UV) is not None:
                me.uv_layers.remove(me.uv_layers[PREVIOUS_UV])
                me.uv_layers.active = me.uv_layers.get(BAKE_UV) or me.uv_layers.active

        where = _store_image(target)
        done_meshes[obj.data] = obj.name
        baked.append((obj, target))
        notes.append(f"{obj.name}: transferred {img.name} from {width} px on {old_uv} to {target.name}, "
                     f"{size} px on {uv_name}")
        print(f"Bake to Texture: {obj.name} -> {target.name} (transferred), {where}")


classes = (OBJECT_OT_ev_bake_to_texture,)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
