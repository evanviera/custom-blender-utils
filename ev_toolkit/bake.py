"""Bake to Texture: turn each selected object's procedural color into an image to paint.

For every material on an object, what feeds its shader's color (a Principled
BSDF's Base Color, or the Color of a simpler shader) is baked through a temporary
emission shader, so lighting plays no part, into one image per object on its UV
map. The baked image node is then wired into that color input in place of the
procedural nodes, which stay in the material, unplugged, so Re-bake can use them
again. Paint Selected then picks the baked image to paint.

Bakes use Cycles at one sample (emission needs no more) and restore the render
engine, samples, selection and the materials' outputs afterwards.
"""

import os

import bpy

BAKED_NODE = "EV Baked Color"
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

def _shader_color_input(mat):
    """(shader node, its color input) of the material's surface, or (None, None)."""
    tree = mat.node_tree
    if tree is None:
        return None, None
    output = tree.get_output_node('CYCLES') or tree.get_output_node('ALL')
    if output is None or not output.inputs["Surface"].is_linked:
        return None, None
    shader = output.inputs["Surface"].links[0].from_node
    color = shader.inputs.get("Base Color") or shader.inputs.get("Color")
    return (shader, color) if color is not None else (shader, None)


def _baked_node(mat):
    return mat.node_tree.nodes.get(BAKED_NODE) if mat.node_tree else None


def is_baked(mat) -> bool:
    """True if the baked image already feeds the material's color."""
    node = _baked_node(mat)
    if node is None:
        return False
    _shader, color = _shader_color_input(mat)
    return color is not None and color.is_linked and color.links[0].from_node == node


def _color_source(mat, color):
    """The output socket whose color to bake: the procedural chain, also when the baked
    image has replaced it (Re-bake). None means the input's own color value."""
    node = _baked_node(mat)
    if color.is_linked and color.links[0].from_node != node:
        return color.links[0].from_socket
    if node is not None:
        src = mat.node_tree.nodes.get(node.get(SOURCE_NODE_KEY, ""))
        if src is not None:
            for socket in src.outputs:
                if socket.identifier == node.get(SOURCE_SOCKET_KEY):
                    return socket
    return None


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
    """Temporary nodes that make one material emit its color for the bake."""

    def __init__(self, mat, img):
        self.mat = mat
        tree = mat.node_tree
        nodes, links = tree.nodes, tree.links
        self.shader, self.color = _shader_color_input(mat)
        self.old_output = tree.get_output_node('CYCLES') or tree.get_output_node('ALL')

        image_node = _baked_node(mat)
        if image_node is None:
            image_node = nodes.new("ShaderNodeTexImage")
            image_node.name = BAKED_NODE
            image_node.label = "Baked Color"
            if self.shader is not None:
                image_node.location = (self.shader.location.x - 320, self.shader.location.y + 220)
        image_node.image = img
        self.image_node = image_node
        nodes.active = image_node  # the bake writes to the active image node

        self.source = _color_source(mat, self.color) if self.color is not None else None
        self.emission = nodes.new("ShaderNodeEmission")
        self.emission.inputs["Strength"].default_value = 1.0
        if self.source is not None:
            links.new(self.source, self.emission.inputs["Color"])
        elif self.color is not None:
            self.emission.inputs["Color"].default_value = self.color.default_value
        else:
            self.emission.inputs["Color"].default_value = mat.diffuse_color
        self.output = nodes.new("ShaderNodeOutputMaterial")
        self.output.target = 'ALL'
        links.new(self.emission.outputs["Emission"], self.output.inputs["Surface"])
        self.output.is_active_output = True

    def finish(self, connect: bool) -> None:
        tree = self.mat.node_tree
        tree.nodes.remove(self.emission)
        tree.nodes.remove(self.output)
        if self.old_output is not None:
            self.old_output.is_active_output = True
        node = self.image_node
        if self.source is not None and SOURCE_NODE_KEY not in node:
            node[SOURCE_NODE_KEY] = self.source.node.name
            node[SOURCE_SOCKET_KEY] = self.source.identifier
        if connect and self.color is not None:
            tree.links.new(node.outputs["Color"], self.color)
        tree.nodes.active = node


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
                setups.append(_Setup(mat, img))
                if setups[-1].color is None:
                    notes.append(f"{mat.name}: its shader has no color input; baked its viewport color")
            bpy.ops.object.bake(
                type='EMIT', margin=self.margin, margin_type='EXTEND', use_clear=True,
                target='IMAGE_TEXTURES', use_selected_to_active=False,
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
