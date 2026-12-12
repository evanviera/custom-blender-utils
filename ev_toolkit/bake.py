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
EV Bake UV, through a UV Map node. Bakes reuse it; Re-bake lays it out anew.

Bakes use Cycles at one sample and restore the render engine, samples,
selection and the materials' active outputs afterwards.
"""

import os
from typing import NamedTuple

import bpy

from . import bake_uv

BAKED_NODE = "EV Baked Color"
BAKED_SHADER = "EV Baked Shader"
BAKE_UV = "EV Bake UV"
UV_NODE = "EV Bake UV Map"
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
    socket = _surface_socket(_render_output(tree)) if tree else None
    baked_shader = _baked_shader(mat)
    for _ in range(64):
        if socket is None:
            return None
        node = socket.node
        if node == baked_shader:
            return Target('SHADER', node, None, socket)
        color = _color_input(node)
        if color is not None:
            return Target('COLOR', node, color, None)
        shader_inputs = _linked_shader_inputs(node)
        if bake_from == 'SHADER' and len(shader_inputs) == 1:
            socket = shader_inputs[0].links[0].from_socket  # a post effect: look past it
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
                    raise NothingToRebake(f"{mat.name}: its procedural nodes were deleted, nothing to re-bake")
                self.source = _stored_socket(mat, image_node)  # None: the input's own color
        elif target.node == baked_shader:  # re-bake a replaced shader
            if baked_shader.get(DELETED_KEY):
                raise NothingToRebake(f"{mat.name}: its procedural nodes were deleted, nothing to re-bake")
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
            elif self.color is not None:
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
    """Bake each selected object's procedural color into an image texture on its UVs and use
    that image in place of the procedural nodes, ready to paint"""

    bl_idname = "object.ev_bake_to_texture"
    bl_label = "Bake to Texture"
    bl_options = {'REGISTER', 'UNDO'}

    resolution: bpy.props.EnumProperty(name="Resolution", items=RESOLUTIONS, default='2048')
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
             "Existing UV maps stay as they are and keep driving everything else. Re-bake lays it out anew"),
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
    rebake: bpy.props.BoolProperty(
        name="Re-bake Already Baked",
        description="Bake again from the procedural nodes, replacing the baked image and anything painted on it "
                    f"(and laying out {BAKE_UV} anew)",
        default=False,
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
        layout.prop(self, "resolution", expand=True)
        layout.prop(self, "margin")
        layout.prop(self, "uv_mode", expand=True)
        sub = layout.column()
        sub.active = self.uv_mode == 'NEW'
        sub.prop(self, "pack_search")
        layout.prop(self, "bake_from", expand=True)
        layout.prop(self, "connect")
        sub = layout.column()
        sub.active = self.connect
        sub.prop(self, "delete_old")
        layout.prop(self, "rebake")
        layout.prop(self, "paint_after")
        names = [o.name for o in context.selected_objects if o.type == 'MESH']
        layout.label(text=f"{len(names)} object(s): one {self.resolution} px texture each", icon='INFO')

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
            scene.cycles.samples = 1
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

        msg = f"Baked {len(baked)} texture(s) at {size} px"
        if notes:
            msg += f"; {notes[0]}" + (f" (+{len(notes) - 1} more in the console)" if len(notes) > 1 else "")
        self.report({'INFO'}, msg)

        if self.paint_after and self.connect and active in [o for o, _img in baked]:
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
        if not self.rebake and all(is_baked(m, self.bake_from) for m in mats):
            notes.append(f"{obj.name}: already baked (turn on Re-bake to replace it and its paint)")
            return

        _select_only(context, obj)
        uv_name, uv_note = _bake_uv(context, obj, self.uv_mode, self.margin, size, relayout=self.rebake,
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


classes = (OBJECT_OT_ev_bake_to_texture,)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
