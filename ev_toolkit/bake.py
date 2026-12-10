"""Bake to Texture: turn each selected object's procedural color into an image to paint.

For every material on an object, its color is baked as Cycles' diffuse color pass
(no lighting) into one image per object on its UV map: what feeds the shader's
color input (Principled Base Color, or Color) through a temporary diffuse shader,
or for a mix or group shader, the shader itself. The image then replaces the
procedural color (see Materials below) and Paint Selected picks it to paint.

Bakes use Cycles at one sample and restore the render engine, samples,
selection and the materials' active outputs afterwards.
"""

import os

import bpy

BAKED_NODE = "EV Baked Color"
BAKED_SHADER = "EV Baked Shader"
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
# Two ways a material ends up using the bake:
# - COLOR: its surface shader has a color input (Principled Base Color, or Color):
#   the baked image goes into that input, on every output whose shader shares it.
# - SHADER: the surface is a Mix Shader, a node group or similar: the image goes
#   into a new Principled BSDF that replaces the surface on every output.
# Either way the replaced nodes stay in the material, unplugged; the image node
# (or the new shader) remembers them so Re-bake can bake from them again.

NO_COLOR_SHADERS = {'GROUP', 'MIX_SHADER', 'ADD_SHADER'}


def _outputs(tree):
    return [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL']


def _render_output(tree):
    """The output Cycles renders, and so bakes, with."""
    return tree.get_output_node('CYCLES') or tree.get_output_node('ALL')


def _surface_shader(output):
    if output is None or not output.inputs["Surface"].is_linked:
        return None
    return output.inputs["Surface"].links[0].from_node


def _color_input(shader):
    if shader is None or shader.type in NO_COLOR_SHADERS:
        return None
    return shader.inputs.get("Base Color") or shader.inputs.get("Color")


def _shader_color_input(mat):
    """(surface shader node, its color input or None) of what Cycles renders."""
    if mat.node_tree is None:
        return None, None
    shader = _surface_shader(_render_output(mat.node_tree))
    return shader, _color_input(shader)


def _baked_node(mat):
    return mat.node_tree.nodes.get(BAKED_NODE) if mat.node_tree else None


def _baked_shader(mat):
    return mat.node_tree.nodes.get(BAKED_SHADER) if mat.node_tree else None


def is_baked(mat) -> bool:
    """True if the baked image already drives what the material renders."""
    shader, color = _shader_color_input(mat)
    if shader is not None and shader == _baked_shader(mat):
        return True
    node = _baked_node(mat)
    return node is not None and color is not None and color.is_linked and color.links[0].from_node == node


def _stored_socket(mat, holder):
    """The output socket a baked node remembers it replaced, if that node still exists."""
    src = mat.node_tree.nodes.get(holder.get(SOURCE_NODE_KEY, "")) if holder is not None else None
    if src is not None:
        for socket in src.outputs:
            if socket.identifier == holder.get(SOURCE_SOCKET_KEY):
                return socket
    return None


def _color_source(mat, color):
    """The output socket whose color to bake: the procedural chain, also when the baked
    image has replaced it (Re-bake). None means the input's own color value."""
    node = _baked_node(mat)
    if color.is_linked and color.links[0].from_node != node:
        return color.links[0].from_socket
    return _stored_socket(mat, node)


def _remember(holder, socket) -> None:
    if socket is not None and SOURCE_NODE_KEY not in holder:
        holder[SOURCE_NODE_KEY] = socket.node.name
        holder[SOURCE_SOCKET_KEY] = socket.identifier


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

class _Setup:
    """Temporary nodes that make one material show only its color to the bake."""

    def __init__(self, mat, img):
        self.mat = mat
        tree = mat.node_tree
        nodes, links = tree.nodes, tree.links
        render_out = _render_output(tree)
        shader = _surface_shader(render_out)
        baked_shader = _baked_shader(mat)

        image_node = _baked_node(mat)
        if image_node is None:
            image_node = nodes.new("ShaderNodeTexImage")
            image_node.name = BAKED_NODE
            image_node.label = "Baked Color"
            anchor = render_out or shader
            if anchor is not None:
                image_node.location = (anchor.location.x - 600, anchor.location.y + 300)
        image_node.image = img
        self.image_node = image_node

        # What to bake, and which way to wire the result in.
        self.color = None
        self.source = None
        if shader is not None and shader == baked_shader:
            self.mode = 'SHADER'  # re-bake from the shader it replaced
            self.source = _stored_socket(mat, baked_shader)
        else:
            self.color = _color_input(shader)
            if self.color is not None:
                self.mode = 'COLOR'
                self.source = _color_source(mat, self.color)
            else:
                self.mode = 'SHADER'
                self.source = render_out.inputs["Surface"].links[0].from_socket if shader is not None else None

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

    def finish(self, connect: bool) -> None:
        tree = self.mat.node_tree
        nodes, links = tree.nodes, tree.links
        for n in self.temp:
            nodes.remove(n)
        for n in _outputs(tree):
            n.is_active_output = self.was_active.get(n.name, False)
        node = self.image_node
        nodes.active = node
        if not connect:
            return

        if self.mode == 'COLOR':
            _remember(node, self.source)
            links.new(node.outputs["Color"], self.color)
            # The same color on other outputs (say, a separate EEVEE output).
            for out in _outputs(tree):
                color = _color_input(_surface_shader(out))
                if color is None or color == self.color:
                    continue
                if self.source is not None and color.is_linked and color.links[0].from_socket == self.source:
                    links.new(node.outputs["Color"], color)
            return

        shader = _baked_shader(self.mat)
        if shader is None:
            shader = nodes.new("ShaderNodeBsdfPrincipled")
            shader.name = BAKED_SHADER
            shader.label = "Baked Shader"
            shader.location = (node.location.x + 300, node.location.y)
        _remember(shader, self.source)
        links.new(node.outputs["Color"], shader.inputs["Base Color"])
        for out in _outputs(tree):
            links.new(shader.outputs["BSDF"], out.inputs["Surface"])


def _unwrap(context, obj) -> None:
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(island_margin=0.002)
    bpy.ops.object.mode_set(mode='OBJECT')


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
    unwrap_missing: bpy.props.BoolProperty(
        name="Unwrap Objects Without UVs", description="Smart UV Project objects that have no UV map", default=True,
    )
    connect: bpy.props.BoolProperty(
        name="Use Baked Texture",
        description="Plug the baked image into the color in place of the procedural nodes (they stay in the material)",
        default=True,
    )
    rebake: bpy.props.BoolProperty(
        name="Re-bake Already Baked",
        description="Bake again from the procedural nodes, replacing the baked image and anything painted on it",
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
        layout.prop(self, "unwrap_missing")
        layout.prop(self, "connect")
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
        if not self.rebake and all(is_baked(m) for m in mats):
            notes.append(f"{obj.name}: already baked (turn on Re-bake to replace it and its paint)")
            return

        _select_only(context, obj)
        if not obj.data.uv_layers:
            if not self.unwrap_missing:
                notes.append(f"{obj.name}: skipped, it has no UV map")
                return
            _unwrap(context, obj)
            notes.append(f"{obj.name}: had no UVs, unwrapped with Smart UV Project")

        _make_materials_own(obj, notes)
        mats = list(dict.fromkeys(
            s.material for s in obj.material_slots if s.material is not None and s.material.use_nodes
        ))
        img = _image_for(obj, size)
        setups = []
        try:
            for mat in mats:
                already = is_baked(mat)
                setup = _Setup(mat, img)
                setups.append(setup)
                if setup.mode == 'SHADER' and self.connect and not already:
                    notes.append(
                        f"{mat.name}: its surface has no single color input (a mix or group), so it now "
                        f"uses a new Principled BSDF with the texture; the old shader is kept, unplugged"
                    )
            # Diffuse color only: no lighting, and the temporary nodes show just the color.
            bpy.ops.object.bake(
                type='DIFFUSE', pass_filter={'COLOR'}, margin=self.margin, margin_type='EXTEND',
                use_clear=True, target='IMAGE_TEXTURES', use_selected_to_active=False,
            )
        except RuntimeError as exc:
            for setup in setups:
                setup.finish(connect=False)
            notes.insert(0, f"{obj.name}: bake failed: {str(exc).strip()}")
            return
        for setup in setups:
            setup.finish(connect=self.connect)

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
