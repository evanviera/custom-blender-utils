"""Texture Paint tools: Photoshop brush import, a sidebar panel and Photoshop-style keys.

The color panel itself is in color_wheel.py, the .abr reader in abr.py and the
brush mapping in brush_import.py.
"""

import os

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from . import abr
from . import brush_import
from . import color_wheel


ERASER_PREV_BLEND = "ev_blend_before_eraser"


def _paint_brush(context):
    paint = context.tool_settings.image_paint
    return paint.brush if paint else None


def _in_texture_paint(context) -> bool:
    return color_wheel.is_paint_space(context)


# --- The active object's textures ---

def _paint_object(context):
    obj = context.active_object
    return obj if obj is not None and obj.type == 'MESH' else None


def object_textures(obj):
    """(material slot index, material, image node, image) for each image on the object's materials."""
    out, seen = [], set()
    for index, slot in enumerate(obj.material_slots):
        mat = slot.material
        if mat is None or mat.node_tree is None:
            continue
        for node in mat.node_tree.nodes:
            if node.type == 'TEX_IMAGE' and node.image is not None and node.image.name not in seen:
                seen.add(node.image.name)
                out.append((index, mat, node, node.image))
    return out


def _feeds_base_color(mat, node, depth: int = 4) -> bool:
    """True if the node reaches a Principled BSDF's Base Color, directly or through a few nodes."""
    links = mat.node_tree.links
    frontier = [
        link.from_node for link in links
        if link.to_node.type == 'BSDF_PRINCIPLED' and link.to_socket.identifier == "Base Color"
    ]
    for _ in range(depth):
        if node in frontier:
            return True
        frontier = [link.from_node for link in links if link.to_node in frontier]
    return False


def _default_texture(obj, textures):
    """The texture to paint first: the active material's base color, else its first image."""
    active = obj.active_material_index
    ordered = sorted(textures, key=lambda t: (t[0] != active, not _feeds_base_color(t[1], t[2])))
    return ordered[0] if ordered else None


def active_paint_image(context):
    """The image strokes go to: the active material's paint slot, or the single canvas."""
    paint = context.tool_settings.image_paint
    if paint.mode == 'IMAGE':
        return paint.canvas
    obj = _paint_object(context)
    mat = obj.active_material if obj else None
    if mat is None or not mat.texture_paint_images:
        return None
    index = min(mat.paint_active_slot, len(mat.texture_paint_images) - 1)
    return mat.texture_paint_images[index]


def _show_in_image_editors(context, image) -> None:
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                space = area.spaces.active
                if space.image is None or space.image.type not in {'RENDER_RESULT', 'COMPOSITING'}:
                    space.image = image
                area.tag_redraw()


# --- Operators ---

class PAINT_OT_ev_paint_selected(bpy.types.Operator):
    """Paint directly on the active object, on its own material textures (its base color first)"""

    bl_idname = "paint.ev_paint_selected"
    bl_label = "Paint Selected Object"
    bl_options = {'REGISTER', 'UNDO'}

    image: StringProperty(
        name="Texture",
        description="Image to paint. Empty: the object's base color texture",
        default="",
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        if _paint_object(context) is None:
            cls.poll_message_set("Select a mesh object")
            return False
        return context.mode in {'OBJECT', 'PAINT_TEXTURE'}

    def execute(self, context):
        obj = _paint_object(context)
        if context.mode != 'PAINT_TEXTURE':
            bpy.ops.object.mode_set(mode='TEXTURE_PAINT')
        paint = context.tool_settings.image_paint
        paint.mode = 'MATERIAL'  # the object's own textures, not one fixed image

        textures = object_textures(obj)
        if not textures:
            self.report({'WARNING'}, f"'{obj.name}' has no image textures yet: use New Texture in the EV Paint sidebar")
            return {'FINISHED'}
        if not obj.data.uv_layers:
            self.report({'WARNING'}, f"'{obj.name}' has no UV map, so its textures can't be painted")

        chosen = next((t for t in textures if t[3].name == self.image), None) if self.image else None
        chosen = chosen or _default_texture(obj, textures)
        slot_index, mat, node, image = chosen

        obj.active_material_index = slot_index
        mat.node_tree.nodes.active = node
        # Paint on the UV map the texture reads (say, a bake's own UVs), when a UV Map node sets it.
        vector = node.inputs.get("Vector")
        if vector is not None and vector.is_linked and vector.links[0].from_node.type == 'UVMAP':
            layer = obj.data.uv_layers.get(vector.links[0].from_node.uv_map)
            if layer is not None:
                obj.data.uv_layers.active = layer
        images = list(mat.texture_paint_images)
        if image in images:
            mat.paint_active_slot = images.index(image)
        _show_in_image_editors(context, image)

        space = context.space_data
        if space is not None and space.type == 'VIEW_3D' and space.shading.type == 'SOLID' \
                and space.shading.color_type != 'TEXTURE':
            space.shading.color_type = 'TEXTURE'  # show the texture being painted
        self.report({'INFO'}, f"Painting '{image.name}' on '{obj.name}'")
        return {'FINISHED'}


class PAINT_OT_ev_save_textures(bpy.types.Operator):
    """Save the painted (changed) textures of the active object: image files are written over, packed and new images are packed into the .blend"""

    bl_idname = "paint.ev_save_textures"
    bl_label = "Save Painted Textures"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        obj = _paint_object(context)
        return obj is not None and any(t[3].is_dirty for t in object_textures(obj))

    def execute(self, context):
        saved, packed, failed = [], [], []
        for _slot, _mat, _node, image in object_textures(_paint_object(context)):
            if not image.is_dirty:
                continue
            try:
                if image.packed_file is not None or image.source == 'GENERATED' or not image.filepath:
                    image.pack()
                    packed.append(image.name)
                else:
                    image.save()
                    saved.append(image.name)
            except RuntimeError as exc:
                failed.append(f"{image.name} ({exc})")
        parts = []
        if saved:
            parts.append(f"saved {', '.join(saved)}")
        if packed:
            parts.append(f"packed {', '.join(packed)} into the .blend (save the file to keep them)")
        if failed:
            self.report({'ERROR'}, f"Couldn't save {', '.join(failed)}")
        if parts:
            self.report({'INFO'}, "; ".join(parts).capitalize())
        return {'FINISHED'} if not failed else {'CANCELLED'}

class PAINT_OT_ev_import_abr(bpy.types.Operator, ImportHelper):
    """Import Photoshop brushes (.abr) as Texture Paint brush assets"""

    bl_idname = "paint.ev_import_abr"
    bl_label = "Import Photoshop Brushes"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".abr"
    filter_glob: StringProperty(default="*.abr", options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    library: EnumProperty(
        name="Save To",
        description=(
            "Where the brushes go. An asset library makes them available in every file "
            "(saved to its 'Photoshop Brushes' folder, in a Photoshop catalog)"
        ),
        items=brush_import.library_items,
    )
    prefix: StringProperty(
        name="Name Prefix",
        description="Text put in front of every brush name",
        default="",
    )
    activate: BoolProperty(
        name="Activate First Brush",
        description="Make the first imported brush the active one (in Texture Paint mode)",
        default=True,
    )

    def invoke(self, context, event):
        from . import preferences
        default = preferences.pref(context, "abr_library", "")
        if default and context.preferences.filepaths.asset_libraries.get(default):
            self.library = default
        return super().invoke(context, event)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, "library")
        layout.prop(self, "prefix")
        layout.prop(self, "activate")

    def execute(self, context):
        paths = [os.path.join(self.directory, f.name) for f in self.files if f.name] or [self.filepath]
        imported, notes, first = 0, [], None
        for path in paths:
            set_name = os.path.splitext(os.path.basename(path))[0]
            try:
                result = brush_import.import_file(path, prefix=self.prefix)
            except (abr.AbrError, OSError) as exc:
                notes.append(f"{os.path.basename(path)}: {exc}")
                continue
            brushes = [r.brush for r in result.brushes]
            for name, reason in result.skipped:
                notes.append(f"Skipped '{name}': {reason}")
            for r in result.brushes:
                if r.unmapped:
                    print(f"EV Toolkit: '{r.brush.name}' not carried over: {', '.join(r.unmapped)}")
            if not brushes:
                continue
            imported += len(brushes)
            if self.library != 'CURRENT_FILE':
                names = [b.name for b in brushes]
                try:
                    blend_path = brush_import.save_to_library(brushes, self.library, set_name)
                except (RuntimeError, OSError) as exc:
                    notes.append(f"Couldn't save to '{self.library}': {exc}. Kept in this file")
                    first = first or (names[0], "", "")
                    continue
                brush_import.remove_brushes(brushes)
                first = first or (names[0], self.library, blend_path)
            else:
                first = first or (brushes[0].name, "", "")

        if self.activate and first and _in_texture_paint(context):
            if not brush_import.activate_brush(context, *first) and first[1]:
                brush_import.activate_brush_later(*first)

        for note in notes:
            self.report({'WARNING'}, note)
        if not imported:
            self.report({'ERROR'}, "No brushes imported")
            return {'CANCELLED'}
        where = "this file" if self.library == 'CURRENT_FILE' else f"the '{self.library}' library"
        self.report({'INFO'}, f"Imported {imported} brush{'es' if imported != 1 else ''} to {where}. "
                              "What didn't carry over is in each brush's description")
        return {'FINISHED'}


class PAINT_OT_ev_eraser(bpy.types.Operator):
    """Switch the active brush between painting and erasing (to transparency), keeping its tip"""

    bl_idname = "paint.ev_eraser"
    bl_label = "Brush / Eraser"
    bl_options = {'REGISTER'}

    mode: EnumProperty(
        name="Mode",
        items=[
            ('ERASER', "Eraser", "Erase with the active brush"),
            ('BRUSH', "Brush", "Paint with the active brush"),
            ('TOGGLE', "Toggle", "Switch between painting and erasing"),
        ],
        default='TOGGLE',
    )

    @classmethod
    def poll(cls, context):
        return _in_texture_paint(context) and _paint_brush(context) is not None

    def execute(self, context):
        brush = _paint_brush(context)
        erasing = brush.blend == 'ERASE_ALPHA'
        want_eraser = not erasing if self.mode == 'TOGGLE' else self.mode == 'ERASER'
        if want_eraser and not erasing:
            brush[ERASER_PREV_BLEND] = brush.blend
            brush.blend = 'ERASE_ALPHA'
        elif not want_eraser and erasing:
            previous = brush.get(ERASER_PREV_BLEND, 'MIX')
            try:
                brush.blend = previous
            except TypeError:
                brush.blend = 'MIX'
        return {'FINISHED'}


class PAINT_OT_ev_set_opacity(bpy.types.Operator):
    """Set the brush opacity (strength), like Photoshop's number keys"""

    bl_idname = "paint.ev_set_opacity"
    bl_label = "Set Opacity"
    bl_options = {'REGISTER'}

    value: FloatProperty(name="Opacity", min=0.0, max=1.0, default=1.0, subtype='FACTOR')

    @classmethod
    def poll(cls, context):
        return _in_texture_paint(context)

    def execute(self, context):
        paint = context.tool_settings.image_paint
        ups = paint.unified_paint_settings
        if ups.use_unified_strength or paint.brush is None:
            ups.strength = self.value
        else:
            paint.brush.strength = self.value
        self.report({'INFO'}, f"Opacity {self.value:.0%}")
        return {'FINISHED'}


# --- Sidebar ---

def _draw_object_textures(layout, context):
    """What gets painted: the active object's textures, one click to switch."""
    obj = _paint_object(context)
    box = layout.box()
    if obj is None:
        box.label(text="Select a mesh object to paint", icon='INFO')
        return
    box.label(text=obj.name, icon='OBJECT_DATA')
    paint = context.tool_settings.image_paint
    textures = object_textures(obj)

    if paint.mode == 'IMAGE':
        warn = box.column(align=True)
        warn.alert = True
        canvas = paint.canvas.name if paint.canvas else "no image"
        warn.label(text=f"Painting one fixed image: {canvas}", icon='ERROR')
        warn.operator(PAINT_OT_ev_paint_selected.bl_idname, text="Paint This Object's Textures", icon='BRUSH_DATA')

    if not textures:
        box.label(text="No image textures on its materials")
    else:
        current = active_paint_image(context) if paint.mode == 'MATERIAL' else None
        col = box.column(align=True)
        for _slot, _mat, _node, image in textures:
            label = image.name + ("  •  unsaved" if image.is_dirty else "")
            op = col.operator(
                PAINT_OT_ev_paint_selected.bl_idname, text=label,
                icon='IMAGE_DATA', depress=image == current,
            )
            op.image = image.name
    row = box.row(align=True)
    row.operator(PAINT_OT_ev_save_textures.bl_idname, text="Save Painted", icon='FILE_TICK')
    row.operator("paint.add_texture_paint_slot", text="New Texture", icon='ADD')
    box.operator("object.ev_bake_to_texture", text="Bake Procedural to Texture", icon='RENDER_STILL')


def _draw_paint_panel(layout, context):
    paint = context.tool_settings.image_paint
    ups = paint.unified_paint_settings
    brush = paint.brush

    _draw_object_textures(layout, context)
    layout.operator(PAINT_OT_ev_import_abr.bl_idname, text="Import Photoshop Brushes", icon='IMPORT')

    if brush is not None:
        box = layout.box()
        box.label(text=brush.name, icon='BRUSH_DATA')
        row = box.row(align=True)
        op = row.operator(PAINT_OT_ev_eraser.bl_idname, text="Brush", depress=brush.blend != 'ERASE_ALPHA')
        op.mode = 'BRUSH'
        op = row.operator(PAINT_OT_ev_eraser.bl_idname, text="Eraser", depress=brush.blend == 'ERASE_ALPHA')
        op.mode = 'ERASER'
        col = box.column(align=True)
        size_owner = ups if ups.use_unified_size else brush
        col.prop(size_owner, "size", slider=True)
        strength_owner = ups if ups.use_unified_strength else brush
        col.prop(strength_owner, "strength", text="Opacity", slider=True)
        col.prop(brush, "spacing", slider=True)
        if brush.blend != 'ERASE_ALPHA':
            box.prop(brush, "blend", text="Mode")
        box.prop(ups, "use_unified_size", text="Same Size for All Brushes")
        if brush.asset_data and brush.asset_data.description:
            col = box.column(align=True)
            col.scale_y = 0.8
            for line in _wrap(brush.asset_data.description, 40):
                col.label(text=line)



def _draw_color_panel(layout, context):
    from . import preferences
    prefs = preferences.get_prefs(context)
    wm = context.window_manager
    if wm.ev_show_color_wheel and color_wheel.in_sidebar(context):
        # Empty space the sidebar draw handler paints the wheel into.
        color_wheel.note_panel_drawn(context)
        col = layout.column()
        col.scale_y = color_wheel.sidebar_height(context) / color_wheel._widget_unit(context)
        col.label(text="")
    paint = context.tool_settings.image_paint
    ups = paint.unified_paint_settings
    owner = ups if ups.use_unified_color or paint.brush is None else paint.brush
    row = layout.row(align=True)
    row.prop(owner, "color", text="")
    row.operator("paint.brush_colors_flip", text="", icon='ARROW_LEFTRIGHT')
    row.prop(owner, "secondary_color", text="")
    row = layout.row(align=True)
    if prefs is not None:
        row.prop(prefs, "paint_wheel_placement", text="")
        if prefs.paint_wheel_placement == 'FLOATING':
            row.prop(prefs, "paint_wheel_scale", text="Size")
    if not wm.ev_show_color_wheel:
        layout.prop(wm, "ev_show_color_wheel", text="Show Color Wheel (F6)", icon='HIDE_ON')


def _wrap(text, width):
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        lines.append(line)
    return lines


class VIEW3D_PT_ev_paint_color(bpy.types.Panel):
    bl_label = "Color"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "EV Paint"
    bl_order = 0

    @classmethod
    def poll(cls, context):
        return context.mode == 'PAINT_TEXTURE'

    def draw(self, context):
        _draw_color_panel(self.layout, context)


class IMAGE_PT_ev_paint_color(bpy.types.Panel):
    bl_label = "Color"
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "EV Paint"
    bl_order = 0

    @classmethod
    def poll(cls, context):
        return context.space_data and context.space_data.ui_mode == 'PAINT'

    def draw(self, context):
        _draw_color_panel(self.layout, context)


class VIEW3D_PT_ev_paint(bpy.types.Panel):
    bl_label = "Photoshop Painting"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "EV Paint"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return context.mode in {'PAINT_TEXTURE', 'OBJECT'}

    def draw(self, context):
        if context.mode == 'OBJECT':
            obj = _paint_object(context)
            col = self.layout.column()
            col.scale_y = 1.5
            col.operator(
                PAINT_OT_ev_paint_selected.bl_idname,
                text=f"Paint {obj.name}" if obj else "Paint Selected Object", icon='BRUSH_DATA',
            )
            if obj is not None and not object_textures(obj):
                self.layout.label(text="No image textures yet: bake its procedural color first", icon='INFO')
            self.layout.operator("object.ev_bake_to_texture", text="Bake Selected to Texture", icon='RENDER_STILL')
            return
        _draw_paint_panel(self.layout, context)


class IMAGE_PT_ev_paint(bpy.types.Panel):
    bl_label = "Photoshop Painting"
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "EV Paint"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return context.space_data and context.space_data.ui_mode == 'PAINT'

    def draw(self, context):
        _draw_paint_panel(self.layout, context)


def draw_import_menu(self, context):
    self.layout.operator(PAINT_OT_ev_import_abr.bl_idname, text="Photoshop Brushes (.abr)")


# --- Keymaps ---

# (operator, key, modifiers, properties, description). All in the "Image Paint" keymap,
# which covers painting in both the 3D View and the Image Editor.
KEYMAP_ITEMS = (
    ("paint.ev_color_wheel", 'LEFTMOUSE', {"any": True}, {}, "Color panel clicks"),
    ("paint.sample_color", 'LEFTMOUSE', {"alt": True}, {}, "Sample color (Alt-click)"),
    # Blender's own Cmd-click (paint inverted) comes before the 3D View keymap and so
    # blocks Cmd-drag orbiting while painting. Only 3D View painting uses it; in the
    # Image Editor the item doesn't apply and Cmd-click still paints.
    ("view3d.rotate", 'LEFTMOUSE', {"oskey": True}, {}, "Orbit (Cmd-drag)"),
    ("paint.ev_eraser", 'E', {}, {"mode": 'ERASER'}, "Eraser"),
    ("paint.ev_eraser", 'B', {}, {"mode": 'BRUSH'}, "Brush"),
    ("wm.context_toggle", 'F6', {}, {"data_path": "window_manager.ev_show_color_wheel"}, "Show/hide color panel"),
    *(
        ("paint.ev_set_opacity", key, {}, {"value": value}, f"Opacity {round(value * 100)}%")
        for key, value in (
            ('ONE', 0.1), ('TWO', 0.2), ('THREE', 0.3), ('FOUR', 0.4), ('FIVE', 0.5),
            ('SIX', 0.6), ('SEVEN', 0.7), ('EIGHT', 0.8), ('NINE', 0.9), ('ZERO', 1.0),
        )
    ),
)

KEYMAP_NAME = "Image Paint"
addon_keymaps = []


# Clicks on the color wheel in the sidebar: the editors' generic keymaps also run in
# their sidebar region. Not listed in the preferences (they aren't hotkeys).
SIDEBAR_KEYMAPS = (("3D View Generic", 'VIEW_3D'), ("Image Generic", 'IMAGE_EDITOR'))


def register_keymaps():
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc is None:
        return
    km = kc.keymaps.get(KEYMAP_NAME) or kc.keymaps.new(name=KEYMAP_NAME, space_type='EMPTY')
    for idname, key, mods, props, _desc in KEYMAP_ITEMS:
        kmi = km.keymap_items.new(idname, type=key, value='PRESS', head=True, **mods)
        for name, value in props.items():
            setattr(kmi.properties, name, value)
        addon_keymaps.append((km, kmi))
    for name, space in SIDEBAR_KEYMAPS:
        km = kc.keymaps.get(name) or kc.keymaps.new(name=name, space_type=space)
        kmi = km.keymap_items.new("paint.ev_color_wheel", type='LEFTMOUSE', value='PRESS', any=True, head=True)
        addon_keymaps.append((km, kmi))


def unregister_keymaps():
    for km, kmi in addon_keymaps:
        try:
            km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError):
            pass
    addon_keymaps.clear()


def user_keymap_items(context):
    """(description, user keymap, user item) for each painting hotkey, as users edit them."""
    kc = context.window_manager.keyconfigs.user
    km_user = kc.keymaps.get(KEYMAP_NAME) if kc else None
    out = []
    if km_user is None:
        return out
    for (km, kmi), (_id, _key, _mods, _props, desc) in zip(addon_keymaps, KEYMAP_ITEMS):
        try:
            match = km_user.keymap_items.find_match(km, kmi)
        except (ReferenceError, RuntimeError):
            match = None
        if match is not None:
            out.append((desc, km_user, match))
    return out


classes = (
    PAINT_OT_ev_paint_selected,
    PAINT_OT_ev_save_textures,
    PAINT_OT_ev_import_abr,
    PAINT_OT_ev_eraser,
    PAINT_OT_ev_set_opacity,
    VIEW3D_PT_ev_paint_color,
    VIEW3D_PT_ev_paint,
    IMAGE_PT_ev_paint_color,
    IMAGE_PT_ev_paint,
)


def register():
    color_wheel.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(draw_import_menu)


def unregister():
    try:
        bpy.types.TOPBAR_MT_file_import.remove(draw_import_menu)
    except Exception:
        pass
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    color_wheel.unregister()
