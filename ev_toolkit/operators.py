import bpy
"""Operators for the EV Toolkit Blender addon.

This module defines all operator classes exposed by the addon. Operators here
focus on discrete actions such as measuring, copying/pasting transformations,
cleaning materials, changing origins, and moving objects between collections.
"""

import json

import math

from bpy.props import StringProperty, EnumProperty, IntProperty, BoolProperty, CollectionProperty, FloatProperty
from mathutils import Matrix

from . import functions as fn
from . import preferences as prefs_mod

class DistanceMeasureOperator(bpy.types.Operator):
    bl_idname = "object.measure_surface_point"
    bl_label = "Distance Measurement Modal Operator"
    bl_description = "Click in the 3D View to measure distance from active camera to the surface point"

    def modal(self, context, event):
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            fn.handle_mouse_click(
                context,
                event,
                self,
                precision=prefs_mod.pref(context, "measure_precision", 2),
                copy_to_clipboard=prefs_mod.pref(context, "measure_copy_to_clipboard", True),
            )
            return {'FINISHED'}

        return {'PASS_THROUGH'}

    def invoke(self, context, event):
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

class CopyTransformationsOperator(bpy.types.Operator):
    bl_idname = "object.copy_transformations"
    bl_label = "Copy Transformations"
    bl_description = "Copy location, rotation, and scale (plus type-specific data) to an internal clipboard"

    def execute(self, context):
        for obj in bpy.context.selected_objects:
            fn.copy_transformations(obj)
        return {'FINISHED'}

class PasteTransformationsOperator(bpy.types.Operator):
    bl_idname = "object.paste_transformations"
    bl_label = "Paste Transformations"
    bl_description = "Paste transformations from the internal clipboard to selected objects"

    def execute(self, context):
        for obj in bpy.context.selected_objects:
            fn.paste_transformations(obj)
        return {'FINISHED'}

class ClearTransformationsClipboardOperator(bpy.types.Operator):
    bl_idname = "object.clear_transformations_clipboard"
    bl_label = "Clear Transformations Clipboard"
    bl_description = "Clear the internal transformations clipboard"

    def execute(self, context):
        fn.clear_transformations()
        return {'FINISHED'}


class CUSTOMUTILS_PG_gn_network_selection_item(bpy.types.PropertyGroup):
    entry_id: StringProperty(name="Entry ID", default="")
    label: StringProperty(name="Label", default="")
    enabled: BoolProperty(name="Enabled", default=True)


class CUSTOMUTILS_PG_gn_parameter_selection_item(bpy.types.PropertyGroup):
    entry_id: StringProperty(name="Entry ID", default="")
    kind: StringProperty(name="Kind", default="")
    key: StringProperty(name="Key", default="")
    label: StringProperty(name="Label", default="")
    enabled: BoolProperty(name="Enabled", default=True)


class CUSTOMUTILS_PG_gn_match_network_item(bpy.types.PropertyGroup):
    group_key: StringProperty(name="Group Key", default="")
    label: StringProperty(name="Label", default="")
    enabled: BoolProperty(name="Enabled", default=True)


class CUSTOMUTILS_UL_gn_network_selection(bpy.types.UIList):
    bl_idname = "CUSTOMUTILS_UL_gn_network_selection"

    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_propname,
        index=0,
        flt_flag=0,
    ):
        if item is None:
            return
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.label)


class CUSTOMUTILS_UL_gn_parameter_selection(bpy.types.UIList):
    bl_idname = "CUSTOMUTILS_UL_gn_parameter_selection"

    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_propname,
        index=0,
        flt_flag=0,
    ):
        if item is None:
            return
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.label(text=item.label)


class CopyGeometryNodesModifierAttributesOperator(bpy.types.Operator):
    bl_idname = "object.copy_geometry_nodes_modifier_attributes"
    bl_label = "Copy Geometry Nodes Attributes"
    bl_description = "Copy all Geometry Nodes modifier settings and inputs from the active object"
    bl_options = {"REGISTER"}

    def execute(self, context):
        active_obj = context.active_object
        if active_obj is None:
            self.report({'WARNING'}, "No active object to copy from")
            return {'CANCELLED'}

        stats = fn.copy_geometry_nodes_modifiers(active_obj)
        copied_modifiers = stats.get('copied_modifiers', 0)
        copied_groups = stats.get('copied_groups', 0)

        if copied_modifiers == 0:
            self.report({'WARNING'}, f"No Geometry Nodes modifiers found on '{active_obj.name}'")
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            (
                f"Copied {copied_modifiers} Geometry Nodes modifier(s) from '{active_obj.name}' "
                f"across {copied_groups} node group key(s)"
            ),
        )
        return {'FINISHED'}


class PasteGeometryNodesModifierAttributesOperator(bpy.types.Operator):
    bl_idname = "object.paste_geometry_nodes_modifier_attributes"
    bl_label = "Paste Geometry Nodes Attributes"
    bl_description = "Paste copied Geometry Nodes modifier settings/inputs to matching modifiers on selected objects"
    bl_options = {"REGISTER", "UNDO"}

    exclude_active: BoolProperty(
        name="Exclude Active Object",
        description="Skip the active object when pasting to selected objects",
        default=False,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"exclude_active": "gn_paste_exclude_active"}

    @staticmethod
    def _populate_selection_lists(context: bpy.types.Context) -> bool:
        network_items = fn.get_geometry_nodes_clipboard_network_items()
        parameter_items_by_entry = fn.get_geometry_nodes_clipboard_entry_parameter_items()

        if not network_items:
            return False

        wm = context.window_manager
        wm.custom_utils_gn_network_selection_items.clear()
        wm.custom_utils_gn_parameter_selection_items.clear()

        for entry_id, label, _description in network_items:
            item = wm.custom_utils_gn_network_selection_items.add()
            item.entry_id = entry_id
            item.label = label
            item.enabled = True

            for param in parameter_items_by_entry.get(entry_id, []):
                item = wm.custom_utils_gn_parameter_selection_items.add()
                item.entry_id = entry_id
                item.kind = param.get('kind', '')
                item.key = param.get('key', '')
                item.label = param.get('label', item.key)
                item.enabled = True

        wm.custom_utils_gn_network_selection_index = 0
        wm.custom_utils_gn_parameter_selection_index = 0
        return bool(wm.custom_utils_gn_parameter_selection_items)

    def invoke(self, context, event):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        if not fn.has_geometry_nodes_modifiers_data():
            self.report({'WARNING'}, "Geometry Nodes clipboard is empty")
            return {'CANCELLED'}

        if not self._populate_selection_lists(context):
            self.report({'WARNING'}, "No copied Geometry Nodes networks/parameters found in clipboard")
            return {'CANCELLED'}

        return context.window_manager.invoke_props_dialog(self, width=640)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "exclude_active")

        wm = context.window_manager

        params_box = layout.box()
        params_box.label(text="Geometry Nodes Networks and Parameters")
        if not wm.custom_utils_gn_network_selection_items:
            params_box.label(text="No copied networks available")
            return

        for network_item in wm.custom_utils_gn_network_selection_items:
            network_box = params_box.box()
            header = network_box.row(align=True)
            header.prop(network_item, "enabled", text="")
            header.label(text=network_item.label)

            params_col = network_box.column(align=True)
            params_col.enabled = network_item.enabled
            has_params = False
            for param_item in wm.custom_utils_gn_parameter_selection_items:
                if param_item.entry_id != network_item.entry_id:
                    continue
                params_col.prop(param_item, "enabled", text=param_item.label)
                has_params = True
            if not has_params:
                params_col.label(text="No parameters captured")

    def execute(self, context):
        if not fn.has_geometry_nodes_modifiers_data():
            self.report({'WARNING'}, "Geometry Nodes clipboard is empty")
            return {'CANCELLED'}

        wm = context.window_manager
        if not wm.custom_utils_gn_network_selection_items or not wm.custom_utils_gn_parameter_selection_items:
            if not self._populate_selection_lists(context):
                self.report({'WARNING'}, "No copied Geometry Nodes networks/parameters found in clipboard")
                return {'CANCELLED'}

        selected_networks = {
            item.entry_id for item in wm.custom_utils_gn_network_selection_items if item.enabled
        }
        if not selected_networks:
            self.report({'WARNING'}, "No Geometry Nodes networks selected")
            return {'CANCELLED'}

        selected_parameters_by_entry = {}
        for item in wm.custom_utils_gn_parameter_selection_items:
            if item.entry_id not in selected_networks:
                continue
            if not item.enabled:
                continue
            selected_parameters_by_entry.setdefault(item.entry_id, set()).add((item.kind, item.key))

        selected_objects = list(context.selected_objects)
        if not selected_objects:
            self.report({'WARNING'}, "No selected objects to paste to")
            return {'CANCELLED'}

        active_obj = context.active_object
        targets = selected_objects
        if self.exclude_active and active_obj is not None:
            targets = [obj for obj in selected_objects if obj != active_obj]

        if not targets:
            self.report({'WARNING'}, "No target objects remain after excluding the active object")
            return {'CANCELLED'}

        matched_modifiers = 0
        applied_values = 0
        skipped_missing = 0
        skipped_type = 0

        for obj in targets:
            stats = fn.paste_geometry_nodes_modifiers(
                obj,
                selected_entry_ids=selected_networks,
                selected_parameters_by_entry=selected_parameters_by_entry,
                context=context,
            )
            matched_modifiers += stats.get('matched_modifiers', 0)
            applied_values += stats.get('applied_values', 0)
            skipped_missing += stats.get('skipped_missing', 0)
            skipped_type += stats.get('skipped_type', 0)

            try:
                obj.update_tag(refresh={'DATA'})
            except TypeError:
                try:
                    obj.update_tag()
                except Exception:
                    pass
            except Exception:
                pass

            obj_data = getattr(obj, "data", None)
            if obj_data is not None and hasattr(obj_data, "update_tag"):
                try:
                    obj_data.update_tag()
                except Exception:
                    pass

        try:
            context.view_layer.update()
        except Exception:
            pass
        try:
            context.evaluated_depsgraph_get().update()
        except Exception:
            pass
        if matched_modifiers > 0:
            try:
                current_frame = context.scene.frame_current
                context.scene.frame_set(current_frame)
            except Exception:
                pass

        report_level = {'INFO'} if matched_modifiers > 0 else {'WARNING'}
        self.report(
            report_level,
            (
                f"Pasted to {len(targets)} object(s): matched {matched_modifiers} Geometry Nodes modifier(s), "
                f"applied {applied_values} value(s), skipped {skipped_missing} missing socket/setting(s), "
                f"skipped {skipped_type} type-mismatch or non-writable value(s)"
            ),
        )
        return {'FINISHED'}


class SelectObjectsWithMatchingGeometryNodesOperator(bpy.types.Operator):
    bl_idname = "object.select_objects_with_matching_geometry_nodes"
    bl_label = "Select Matching Geometry Nodes Objects"
    bl_description = (
        "Select all objects in the active scene that use the same Geometry Nodes "
        "network(s) as the active object"
    )
    bl_options = {"REGISTER", "UNDO"}

    @staticmethod
    def _populate_network_list(context: bpy.types.Context, source_obj: bpy.types.Object) -> bool:
        choices = fn.get_object_geometry_nodes_network_choices(source_obj)
        if not choices:
            return False

        wm = context.window_manager
        wm.custom_utils_gn_match_network_items.clear()

        for choice in choices:
            item = wm.custom_utils_gn_match_network_items.add()
            item.group_key = choice.get('group_key', '')
            item.label = choice.get('label', choice.get('name', item.group_key))
            item.enabled = True

        wm.custom_utils_gn_match_network_index = 0
        return True

    def invoke(self, context, event):
        active_obj = context.active_object
        if active_obj is None:
            self.report({'WARNING'}, "No active object")
            return {'CANCELLED'}

        if not self._populate_network_list(context, active_obj):
            self.report({'WARNING'}, f"Active object '{active_obj.name}' has no Geometry Nodes modifiers")
            return {'CANCELLED'}

        return context.window_manager.invoke_props_dialog(self, width=540)

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        layout.label(text="Geometry Nodes Networks to Match")
        layout.template_list(
            "CUSTOMUTILS_UL_gn_network_selection",
            "",
            wm,
            "custom_utils_gn_match_network_items",
            wm,
            "custom_utils_gn_match_network_index",
            rows=8,
        )

    def execute(self, context):
        active_obj = context.active_object
        if active_obj is None:
            self.report({'WARNING'}, "No active object")
            return {'CANCELLED'}

        wm = context.window_manager
        if not wm.custom_utils_gn_match_network_items:
            if not self._populate_network_list(context, active_obj):
                self.report({'WARNING'}, f"Active object '{active_obj.name}' has no Geometry Nodes modifiers")
                return {'CANCELLED'}

        selected_network_keys = {
            item.group_key
            for item in wm.custom_utils_gn_match_network_items
            if item.enabled and item.group_key
        }
        if not selected_network_keys:
            self.report({'WARNING'}, "No Geometry Nodes networks selected to match")
            return {'CANCELLED'}

        source_keys = set(fn.get_geometry_nodes_modifier_group_keys(active_obj))
        if not source_keys:
            self.report({'WARNING'}, f"Active object '{active_obj.name}' has no Geometry Nodes modifiers")
            return {'CANCELLED'}

        for obj in list(context.selected_objects):
            try:
                obj.select_set(False)
            except Exception:
                pass

        selected_matches = []
        unselectable_matches = 0
        for obj in context.scene.objects:
            target_keys = set(fn.get_geometry_nodes_modifier_group_keys(obj))
            if not selected_network_keys.issubset(target_keys):
                continue
            try:
                obj.select_set(True)
                selected_matches.append(obj)
            except Exception:
                unselectable_matches += 1

        if not selected_matches:
            if unselectable_matches > 0:
                self.report(
                    {'WARNING'},
                    (
                        f"Found {unselectable_matches} matching object(s), but none were selectable "
                        f"in the current view layer"
                    ),
                )
            else:
                self.report({'WARNING'}, "No matching objects found in the active scene")
            return {'CANCELLED'}

        try:
            if active_obj in selected_matches:
                context.view_layer.objects.active = active_obj
            else:
                context.view_layer.objects.active = selected_matches[0]
        except Exception:
            pass

        message = (
            f"Selected {len(selected_matches)} object(s) matching {len(selected_network_keys)} "
            f"Geometry Nodes network(s) from '{active_obj.name}'"
        )
        if unselectable_matches > 0:
            message += f"; {unselectable_matches} matching object(s) were not selectable"
        self.report({'INFO'}, message)
        return {'FINISHED'}


class ExportGeometryNodesNetworkToJSONOperator(bpy.types.Operator):
    bl_idname = "object.export_geometry_nodes_network_to_json"
    bl_label = "Export Geometry Nodes Network (JSON)"
    bl_description = (
        "Export one Geometry Nodes network from the active object to JSON, "
        "including nested node groups recursively"
    )
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        active_obj = context.active_object
        if active_obj is None:
            return False
        for modifier in active_obj.modifiers:
            if modifier.type == 'NODES' and modifier.node_group is not None:
                return True
        return False

    def _network_items(self, context):
        active_obj = context.active_object
        if active_obj is None:
            return []
        return fn.get_object_geometry_nodes_network_enum_items(active_obj)

    network_key: EnumProperty(
        name="Geometry Nodes Network",
        description="Choose which Geometry Nodes network to export from the active object",
        items=_network_items,
    )

    filepath: StringProperty(
        name="Filepath",
        description="Output path for the exported JSON file",
        subtype='FILE_PATH',
        default="",
    )

    def invoke(self, context, event):
        active_obj = context.active_object
        if active_obj is None:
            self.report({'WARNING'}, "No active object")
            return {'CANCELLED'}

        choices = fn.get_object_geometry_nodes_network_choices(active_obj)
        if not choices:
            self.report({'WARNING'}, f"Active object '{active_obj.name}' has no Geometry Nodes modifiers")
            return {'CANCELLED'}

        valid_keys = {choice.get('group_key', '') for choice in choices}
        if not self.network_key or self.network_key not in valid_keys:
            self.network_key = choices[0].get('group_key', '')

        if not self.filepath:
            selected_name = choices[0].get('name', 'geometry_nodes_network')
            for choice in choices:
                if choice.get('group_key', '') == self.network_key:
                    selected_name = choice.get('name', selected_name)
                    break
            self.filepath = fn.get_default_geometry_nodes_export_filepath(
                selected_name, prefs_mod.pref(context, "gn_export_directory", "")
            )

        return context.window_manager.invoke_props_dialog(self, width=620)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "network_key", text="Network")
        layout.prop(self, "filepath")
        layout.label(text="Includes nested node groups recursively.")

    def execute(self, context):
        active_obj = context.active_object
        if active_obj is None:
            self.report({'WARNING'}, "No active object")
            return {'CANCELLED'}

        if not self.network_key:
            self.report({'WARNING'}, "No Geometry Nodes network selected")
            return {'CANCELLED'}

        if not self.filepath.strip():
            self.report({'WARNING'}, "No export filepath provided")
            return {'CANCELLED'}

        try:
            stats = fn.export_geometry_nodes_network_to_json(
                active_obj,
                self.network_key,
                self.filepath,
            )
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        except OSError as exc:
            self.report({'ERROR'}, f"Failed to write JSON file: {exc}")
            return {'CANCELLED'}
        except Exception as exc:
            self.report({'ERROR'}, f"Unexpected export error: {exc}")
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            (
                f"Exported '{stats.get('root_group_name', 'network')}' to '{stats.get('filepath', self.filepath)}' "
                f"with {stats.get('group_count', 0)} node group(s), {stats.get('node_count', 0)} node(s), "
                f"and {stats.get('link_count', 0)} link(s)"
            ),
        )
        return {'FINISHED'}


class ImportGeometryNodesNetworkFromJSONOperator(bpy.types.Operator):
    bl_idname = "object.import_geometry_nodes_network_from_json"
    bl_label = "Import Geometry Nodes Network (JSON)"
    bl_description = (
        "Import a Geometry Nodes network JSON export (including nested groups) "
        "and optionally attach it to the active object"
    )
    bl_options = {"INTERNAL", "UNDO"}

    filter_glob: StringProperty(
        default="*.json",
        options={'HIDDEN'},
    )

    filepath: StringProperty(
        name="Filepath",
        description="Path to a Geometry Nodes JSON export file",
        subtype='FILE_PATH',
        default="",
    )

    attach_to_active_object: BoolProperty(
        name="Attach to Active Object",
        description="Create a Geometry Nodes modifier on the active object using the imported root group",
        default=True,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"attach_to_active_object": "gn_import_attach"}

    def invoke(self, context, event):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        if not self.filepath:
            blend_path = bpy.data.filepath
            if blend_path:
                self.filepath = bpy.path.abspath("//")
            else:
                self.filepath = ""
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "attach_to_active_object")
        if self.attach_to_active_object and context.active_object is None:
            layout.label(text="No active object; disable attach or pick an active object.")

    def execute(self, context):
        if not self.filepath.strip():
            self.report({'WARNING'}, "No import filepath provided")
            return {'CANCELLED'}

        target_obj = context.active_object if self.attach_to_active_object else None
        if self.attach_to_active_object and target_obj is None:
            self.report({'WARNING'}, "No active object available for attaching imported network")
            return {'CANCELLED'}

        try:
            stats = fn.import_geometry_nodes_network_from_json(
                filepath=self.filepath,
                target_object=target_obj,
                attach_to_active_object=self.attach_to_active_object,
            )
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        except OSError as exc:
            self.report({'ERROR'}, f"Failed to read JSON file: {exc}")
            return {'CANCELLED'}
        except Exception as exc:
            self.report({'ERROR'}, f"Unexpected import error: {exc}")
            return {'CANCELLED'}

        try:
            context.view_layer.update()
        except Exception:
            pass
        try:
            context.evaluated_depsgraph_get().update()
        except Exception:
            pass

        message = (
            f"Imported '{stats.get('root_group_name', 'network')}' from '{stats.get('filepath', self.filepath)}' "
            f"with {stats.get('group_count', 0)} group(s), {stats.get('node_count', 0)} node(s), "
            f"{stats.get('link_count', 0)} link(s)"
        )
        if stats.get('attached_modifier', False) and target_obj is not None:
            message += f"; attached as modifier '{stats.get('modifier_name', '')}' on '{target_obj.name}'"
        if stats.get('skipped_nodes', 0) or stats.get('skipped_links', 0) or stats.get('skipped_values', 0):
            message += (
                f"; skipped nodes={stats.get('skipped_nodes', 0)}, "
                f"links={stats.get('skipped_links', 0)}, values={stats.get('skipped_values', 0)}"
            )

        self.report({'INFO'}, message)
        return {'FINISHED'}


class SetOriginToBottomCenterOperator(bpy.types.Operator):
    bl_idname = "object.set_origin_to_bottom_center"
    bl_label = "Set Origin to Bottom Center"
    bl_description = "Set the object's origin to the center of its bounding box bottom"

    def execute(self, context):
        for obj in bpy.context.selected_objects:
            if obj.type == 'MESH':
                fn.set_origin_to_bottom_center(obj)
        return {'FINISHED'}

class RemoveDuplicateMaterialsOperator(bpy.types.Operator):
    bl_idname = "object.remove_duplicate_materials"
    bl_label = "Remove Duplicate Materials"
    bl_description = "Remove materials that are node-identical duplicates, remapping users to the original"

    def execute(self, context):
        def get_base_name(material_name):
            split_name = material_name.split('.')
            if len(split_name) > 1 and split_name[-1].isdigit():
                return '.'.join(split_name[:-1])
            return material_name

        def compare_materials(mat1, mat2):
            if mat1.node_tree is None or mat2.node_tree is None:
                return False  # or handle this case as per your requirements

            nodes1 = mat1.node_tree.nodes
            nodes2 = mat2.node_tree.nodes

            # Compare the number of nodes in each material
            if len(nodes1) != len(nodes2):
                return False

            # For each node, create a tuple containing its type, location, properties, and connections
            node_data1 = [(node.type, node.location, str(node.inputs), str(node.outputs)) for node in nodes1]
            node_data2 = [(node.type, node.location, str(node.inputs), str(node.outputs)) for node in nodes2]

            return sorted(node_data1) == sorted(node_data2)

        materials = bpy.data.materials
        unique_materials = {}
        removed_shaders = []  # List to store the names of removed shaders

        for mat in materials:
            base_name = get_base_name(mat.name)
            if base_name not in unique_materials:
                unique_materials[base_name] = mat
            else:
                if compare_materials(mat, unique_materials[base_name]):
                    mat.user_remap(unique_materials[base_name])
                    removed_shaders.append(mat.name)  # Add the name of the removed shader to the list
                    bpy.data.materials.remove(mat)

        # Check if any shaders were removed
        if removed_shaders:
            report_message = f"{len(removed_shaders)} duplicate shaders remapped and removed: {', '.join(removed_shaders)}"
        else:
            report_message = "No duplicate shaders were found."

        self.report({'INFO'}, report_message)
        return {'FINISHED'}


class MoveSelectedToCollectionOperator(bpy.types.Operator):
    bl_idname = "object.move_selected_to_collection"
    bl_label = "Move Selected to Collection"
    bl_options = {"REGISTER", "UNDO"}
    bl_description = "Move selected objects to a chosen collection with optional name filter"

    filter_text: StringProperty(
        name="Filter",
        description="Filter collections by name",
        default="",
        options={"TEXTEDIT_UPDATE"},
    )

    def _collection_items(self, context):
        items = []
        filter_lower = (self.filter_text or "").lower()
        for col in bpy.data.collections:
            name = col.name
            if filter_lower and filter_lower not in name.lower():
                continue
            items.append((name, name, ""))
        if not items:
            # Provide a disabled placeholder so the enum shows something
            items.append(("", "<no matches>", ""))
        return items

    target_collection: EnumProperty(
        name="Collection",
        description="Target collection to move selected objects to",
        items=_collection_items,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "filter_text")
        layout.prop(self, "target_collection")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=380)

    def execute(self, context):
        if not self.target_collection:
            self.report({'WARNING'}, "No collection selected")
            return {'CANCELLED'}

        target = bpy.data.collections.get(self.target_collection)
        if target is None:
            self.report({'ERROR'}, "Collection not found")
            return {'CANCELLED'}

        selected_objects = list(context.selected_objects)
        if not selected_objects:
            self.report({'WARNING'}, "No selected objects to move")
            return {'CANCELLED'}

        moved_count = 0
        for obj in selected_objects:
            # Link first to ensure the object always remains in at least one collection
            if target not in obj.users_collection:
                try:
                    target.objects.link(obj)
                except RuntimeError:
                    pass

            # Unlink from all other collections
            for col in list(obj.users_collection):
                if col != target:
                    try:
                        col.objects.unlink(obj)
                    except RuntimeError:
                        pass
            moved_count += 1

        self.report({'INFO'}, f"Moved {moved_count} object(s) to '{target.name}'")
        return {'FINISHED'}

class ReloadAllImagesOperator(bpy.types.Operator):
    bl_idname = "image.reload_all_images"
    bl_label = "Reload All Images"
    bl_description = "Reload all image files in the opened Blender file"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        reloaded_count = 0
        skipped_count = 0
        
        for image in bpy.data.images:
            # Only reload images that have a filepath (skip generated/packed images)
            if image.filepath:
                try:
                    image.reload()
                    # reload() alone doesn't re-evaluate the depsgraph, so Geometry Nodes
                    # that read the image (modifier inputs, Image nodes) keep stale pixels.
                    image.update_tag()
                    reloaded_count += 1
                except Exception as e:
                    skipped_count += 1
                    print(f"Failed to reload image '{image.name}': {e}")
        
        if reloaded_count > 0:
            self.report({'INFO'}, f"Reloaded {reloaded_count} image(s)" + (f", skipped {skipped_count}" if skipped_count > 0 else ""))
        else:
            self.report({'WARNING'}, "No images with filepaths found to reload")
        
        return {'FINISHED'}

class CopyRenderSettingsToAllScenesOperator(bpy.types.Operator):
    bl_idname = "scene.copy_render_settings_to_all_scenes"
    bl_label = "Copy Render Settings to All Scenes"
    bl_description = (
        "Copy every Render Properties setting of the current scene (engine, sampling, "
        "light paths, color management, etc.) to all other scenes. Level Link settings are not copied"
    )
    bl_options = {"REGISTER", "UNDO"}

    include_output: BoolProperty(
        name="Include Output Properties",
        description="Also copy Output tab settings: resolution, frame rate, output path, file format and metadata",
        default=False,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"include_output": "render_include_output"}

    @staticmethod
    def _target_scenes(context: bpy.types.Context):
        return [
            scene for scene in bpy.data.scenes
            if scene != context.scene and scene.library is None
        ]

    @classmethod
    def poll(cls, context):
        return context.scene is not None and len(bpy.data.scenes) > 1

    def invoke(self, context, event):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        if not self._target_scenes(context):
            self.report({'WARNING'}, "No other editable scenes in this file")
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        targets = self._target_scenes(context)
        layout.label(text=f"Overwrite render settings in {len(targets)} scene(s) with '{context.scene.name}'?")
        layout.prop(self, "include_output")

    def execute(self, context):
        targets = self._target_scenes(context)
        if not targets:
            self.report({'WARNING'}, "No other editable scenes in this file")
            return {'CANCELLED'}

        stats = fn.copy_render_settings_to_scenes(context.scene, targets, include_output=self.include_output)
        failures = stats['failures']
        for failure in failures:
            print(f"Copy Render Settings: could not set {failure}")

        message = f"Copied render settings from '{context.scene.name}' to {stats['updated_scenes']} scene(s)"
        if failures:
            self.report({'WARNING'}, f"{message}; {len(failures)} value(s) could not be set (see console)")
        else:
            self.report({'INFO'}, message)
        return {'FINISHED'}

EDIT_COLLECTION_NAME_KEY = "custom_utils_edit_collection_name"
EDIT_COLLECTION_LINKED_KEY = "custom_utils_edit_collection_linked_by_operator"
EDIT_COLLECTION_AREA_POINTER_KEY = "custom_utils_edit_collection_area_ptr"
EDIT_COLLECTION_REGION_POINTER_KEY = "custom_utils_edit_collection_region_ptr"
# JSON {"view_layer": name, "changes": [[path, prop], ...]}: layer-collection flags the
# edit session turned off (exclude / hide) so the collection's objects are editable.
EDIT_COLLECTION_RESTORE_KEY = "custom_utils_edit_collection_restore"


class CUSTOMUTILS_UL_collection_picker(bpy.types.UIList):
    """UI list to display collections with icons."""

    bl_idname = "CUSTOMUTILS_UL_collection_picker"

    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_propname,
        index=0,
        flt_flag=0,
    ):
        if item is None:
            return
        layout.label(text=item.name, icon='OUTLINER_COLLECTION')


class EditInstancedCollectionOperator(bpy.types.Operator):
    bl_idname = "collection.edit_instanced_collection"
    bl_label = "Edit Collection"
    bl_description = (
        "Toggle editing of an instanced collection: link and isolate it in the active "
        "3D View, or close editing (optionally unlinking it) when run again"
    )
    bl_options = {"REGISTER", "UNDO"}

    def _update_collection_name(self, context):
        name = (self.collection_name or "").strip()
        collections = bpy.data.collections
        if not collections:
            return
        if name:
            coll = collections.get(name)
            if coll is not None:
                idx = list(collections).index(coll)
                if idx != self.collection_index:
                    self.collection_index = idx

    def _update_collection_index(self, context):
        collections = bpy.data.collections
        if not collections:
            return
        idx = self.collection_index
        if idx < 0 or idx >= len(collections):
            return
        name = collections[idx].name
        if name != self.collection_name:
            self.collection_name = name

    collection_name: StringProperty(
        name="Collection",
        description="Collection to edit when none is selected",
        default="",
        update=_update_collection_name,
    )
    collection_index: IntProperty(
        name="Collection Index",
        default=0,
        min=0,
        update=_update_collection_index,
    )

    @staticmethod
    def _get_context_collection(context: bpy.types.Context):
        """Return the active collection from the current context, if any."""
        coll = getattr(context, "collection", None)
        if coll is not None:
            return coll
        view_layer = getattr(context, "view_layer", None)
        if view_layer is not None:
            layer_coll = getattr(view_layer, "active_layer_collection", None)
            if layer_coll is not None:
                return layer_coll.collection
        return None

    def _assign_collection(self, collection: bpy.types.Collection):
        """Sync operator properties to a specific collection."""
        if collection is None:
            return
        self.collection_name = collection.name
        collections = list(bpy.data.collections)
        try:
            self.collection_index = collections.index(collection)
        except ValueError:
            pass

    def draw(self, context):
        layout = self.layout
        layout.prop_search(self, "collection_name", bpy.data, "collections", text="Collection")
        layout.template_list(
            "CUSTOMUTILS_UL_collection_picker",
            "",
            bpy.data,
            "collections",
            self,
            "collection_index",
            rows=8,
        )

    def invoke(self, context, event):
        scene = context.scene
        obj = context.active_object
        target_collection = self._get_instanced_collection(obj)
        if target_collection:
            # No need to show a dialog; proceed immediately
            self._assign_collection(target_collection)
            return self.execute(context)

        current_name = scene.get(EDIT_COLLECTION_NAME_KEY)
        if current_name:
            coll = bpy.data.collections.get(current_name)
            self._assign_collection(coll)
            return self.execute(context)

        context_collection = self._get_context_collection(context)
        if context_collection is not None:
            self._assign_collection(context_collection)

        if not bpy.data.collections:
            self.report({'WARNING'}, "No collections exist in this file")
            return {'CANCELLED'}

        if not self.collection_name:
            self._assign_collection(bpy.data.collections[0])

        return context.window_manager.invoke_props_dialog(self, width=360)

    @staticmethod
    def _get_instanced_collection(obj: bpy.types.Object):
        """Return the collection instanced by the object, or None."""
        if obj is None:
            return None
        if obj.type == 'EMPTY' and getattr(obj, "instance_type", None) == 'COLLECTION' and obj.instance_collection:
            return obj.instance_collection
        if hasattr(obj, "instance_collection") and obj.instance_collection:
            return obj.instance_collection
        return None

    @staticmethod
    def _gather_objects_from_collection(collection: bpy.types.Collection):
        """Recursively gather all objects from the collection and its children."""
        objs = set()

        def _gather(coll: bpy.types.Collection):
            for o in coll.objects:
                objs.add(o)
            for child in coll.children:
                _gather(child)

        _gather(collection)
        return objs

    @staticmethod
    def _iter_view3d_regions(
        context: bpy.types.Context,
        area_id=None,
        region_id=None,
    ):
        """Yield (area, region) pairs for VIEW_3D WINDOW regions, optionally filtered."""
        screen = getattr(context, "screen", None)
        if screen is None:
            return

        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            if area_id is not None and str(area.as_pointer()) != area_id:
                continue

            window_regions = [reg for reg in area.regions if reg.type == "WINDOW"]
            if region_id is not None:
                window_regions.sort(key=lambda reg: str(reg.as_pointer()) != region_id)

            for region in window_regions:
                yield area, region

            if area_id is not None:
                break

    @staticmethod
    def _find_view3d_space(area: bpy.types.Area):
        """Return the first VIEW_3D space for an area, or None."""
        if not hasattr(area, "spaces"):
            return None
        for space in area.spaces:
            if space.type == "VIEW_3D":
                return space
        return None

    @staticmethod
    def _toggle_local_view_for_region(
        context: bpy.types.Context,
        area: bpy.types.Area,
        region: bpy.types.Region,
    ) -> bool:
        """Toggle local view for the provided area/region if currently active."""
        space = EditInstancedCollectionOperator._find_view3d_space(area)
        if space is None:
            return False

        rv3d = getattr(region, "data", None)
        if rv3d is None:
            rv3d = getattr(space, "region_3d", None)

        # In Blender 4.x the space tracks whether local view is active
        if getattr(space, "local_view", None) is None:
            return False

        try:
            if hasattr(context, "temp_override"):
                override_kwargs = {
                    "area": area,
                    "region": region,
                    "space_data": space,
                }
                window = getattr(context, "window", None)
                screen = getattr(context, "screen", None)
                if window is not None:
                    override_kwargs["window"] = window
                if screen is not None:
                    override_kwargs["screen"] = screen
                if rv3d is not None:
                    override_kwargs["region_data"] = rv3d
                with context.temp_override(**override_kwargs):
                    result = bpy.ops.view3d.localview(frame_selected=False)
            else:
                override = context.copy()
                override["area"] = area
                override["region"] = region
                override["space_data"] = space
                if rv3d is not None:
                    override["region_data"] = rv3d
                window = getattr(context, "window", None)
                screen = getattr(context, "screen", None)
                if window is not None:
                    override["window"] = window
                if screen is not None:
                    override["screen"] = screen
                result = bpy.ops.view3d.localview(override, frame_selected=False)
        except Exception:
            return False

        if not isinstance(result, set) or 'FINISHED' not in result:
            return False

        # Ensure local view has been cleared
        return getattr(space, "local_view", None) is None

    @staticmethod
    def _exit_local_view_if_active(
        context: bpy.types.Context,
        preferred_area_id=None,
        preferred_region_id=None,
    ):
        """Exit local view, prioritizing the VIEW_3D area/region we entered with."""
        # Attempt to toggle using the stored area/region from the active session
        if preferred_area_id is not None or preferred_region_id is not None:
            for area, region in EditInstancedCollectionOperator._iter_view3d_regions(
                context, preferred_area_id, preferred_region_id
            ):
                if EditInstancedCollectionOperator._toggle_local_view_for_region(context, area, region):
                    return

        # Try the current context (e.g., the viewport where the operator was invoked)
        area = getattr(context, "area", None)
        region = getattr(context, "region", None)
        if (
            area is not None
            and area.type == "VIEW_3D"
            and region is not None
            and region.type == "WINDOW"
        ):
            if EditInstancedCollectionOperator._toggle_local_view_for_region(context, area, region):
                return

        # Fallback: scan all VIEW_3D window regions and exit the first local view found
        for area, region in EditInstancedCollectionOperator._iter_view3d_regions(context):
            if EditInstancedCollectionOperator._toggle_local_view_for_region(context, area, region):
                return

    @staticmethod
    def _start_edit_collection(
        context: bpy.types.Context, collection: bpy.types.Collection
    ):
        """Prepare the scene and view for editing this collection.

        Returns a tuple: (linked_now, area_id, region_id, restore), where restore is the
        layer-collection state to put back on close (see EDIT_COLLECTION_RESTORE_KEY).
        """
        scene = context.scene
        scene_collection = scene.collection
        linked_now = False
        area_id = None
        region_id = None
        restore = None

        # Ensure the collection is linked to the scene's master collection
        if collection.name in scene_collection.children:
            if scene_collection.children[collection.name] != collection:
                # Name collision with a different collection; still try to link.
                try:
                    scene_collection.children.link(collection)
                    linked_now = True
                except RuntimeError as e:
                    error_msg = str(e)
                    if "already linked" not in error_msg.lower() and "already in" not in error_msg.lower():
                        raise
        else:
            try:
                scene_collection.children.link(collection)
                linked_now = True
            except RuntimeError as e:
                error_msg = str(e)
                if "already linked" not in error_msg.lower() and "already in" not in error_msg.lower():
                    raise

        # The collection may be excluded or hidden in this view layer (e.g. after Replace
        # with Instance); its objects are then not in the view layer and can't be selected.
        view_layer = context.view_layer
        changes = EditInstancedCollectionOperator._reveal_layer_collection(view_layer, collection)
        if changes:
            restore = {"view_layer": view_layer.name, "changes": changes}

        # Collect all objects in the collection, including nested child collections
        objs_in_collection = EditInstancedCollectionOperator._gather_objects_from_collection(
            collection
        )

        if not objs_in_collection:
            return linked_now, area_id, region_id, restore

        # Ensure we're in Object mode so view operators work reliably
        if context.mode != 'OBJECT':
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass

        # Deselect everything and select all objects in the collection
        for obj_sel in list(context.selected_objects):
            obj_sel.select_set(False)

        # Only objects that made it into the view layer can be selected (objects in child
        # collections disabled in viewports, or hidden per object, stay out).
        in_view_layer = {o.as_pointer() for o in view_layer.objects}
        selected = []
        for o in sorted(objs_in_collection, key=lambda ob: ob.name):
            if o.as_pointer() not in in_view_layer:
                continue
            try:
                o.select_set(True)
            except RuntimeError:
                continue
            selected.append(o)

        # Set an active object from the collection
        if selected:
            view_layer.objects.active = selected[0]

        # Isolate and frame in the active 3D View (if we are in one)
        area = getattr(context, "area", None)
        region = getattr(context, "region", None)
        if area is not None and area.type == 'VIEW_3D':
            area_id = str(area.as_pointer())
            if region is not None and region.type == 'WINDOW':
                region_id = str(region.as_pointer())

        if area and area.type == 'VIEW_3D':
            try:
                bpy.ops.view3d.localview(frame_selected=True)
            except Exception:
                # Fallback: at least frame the selected objects
                try:
                    bpy.ops.view3d.view_selected()
                except Exception:
                    pass

        return linked_now, area_id, region_id, restore

    @staticmethod
    def _edit_layer_collection(view_layer, collection):
        """The collection's layer collection directly under the view layer root, or None."""
        for layer_coll in view_layer.layer_collection.children:
            if layer_coll.collection == collection:
                return layer_coll
        return None

    @staticmethod
    def _reveal_layer_collection(view_layer, collection):
        """Turn off exclude / hide on the collection's layer collection and its children.

        Returns [[path, prop], ...] in the order applied; path lists child collection names
        below the collection's own layer collection.
        """
        root = EditInstancedCollectionOperator._edit_layer_collection(view_layer, collection)
        changes = []
        if root is None:
            return changes

        def _walk(layer_coll, path):
            for prop in ("exclude", "hide_viewport"):
                if getattr(layer_coll, prop, False):
                    setattr(layer_coll, prop, False)
                    changes.append([list(path), prop])
            for child in layer_coll.children:
                _walk(child, path + [child.collection.name])

        _walk(root, [])
        return changes

    @staticmethod
    def _restore_layer_collection(scene, collection, restore) -> None:
        """Put back the layer-collection flags recorded by _reveal_layer_collection."""
        if not restore:
            return
        view_layer = scene.view_layers.get(restore.get("view_layer", ""))
        if view_layer is None:
            return
        root = EditInstancedCollectionOperator._edit_layer_collection(view_layer, collection)
        if root is None:
            return
        for path, prop in reversed(restore.get("changes", [])):
            layer_coll = root
            for name in path:
                layer_coll = next((c for c in layer_coll.children if c.collection.name == name), None)
                if layer_coll is None:
                    break
            if layer_coll is not None:
                try:
                    setattr(layer_coll, prop, True)
                except (AttributeError, TypeError):
                    pass

    @staticmethod
    def _close_edit_collection(
        context: bpy.types.Context,
        collection: bpy.types.Collection,
        linked_by_operator: bool,
        preferred_area_id=None,
        preferred_region_id=None,
        restore=None,
    ) -> None:
        """Close editing for the given collection: exit local view and optionally unlink."""
        scene = context.scene
        scene_collection = scene.collection

        # Exit local view for the active 3D View, but only if it's currently active
        EditInstancedCollectionOperator._exit_local_view_if_active(
            context, preferred_area_id, preferred_region_id
        )

        # Re-exclude / re-hide what the session revealed (no-op if we unlink below)
        if not linked_by_operator:
            EditInstancedCollectionOperator._restore_layer_collection(scene, collection, restore)

        # Only unlink if this operator originally linked the collection
        if linked_by_operator and collection.name in scene_collection.children:
            try:
                if scene_collection.children[collection.name] == collection:
                    scene_collection.children.unlink(collection)
            except RuntimeError:
                # If unlink fails (e.g., already unlinked), just ignore
                pass

    def execute(self, context):
        scene = context.scene

        # Current selection / target collection (for a potential new edit session)
        obj = context.active_object
        override_name = (self.collection_name or "").strip()
        override_collection = (
            bpy.data.collections.get(override_name) if override_name else None
        )
        target_collection = override_collection or self._get_instanced_collection(obj)
        if target_collection is None:
            context_collection = self._get_context_collection(context)
            if context_collection is not None:
                target_collection = context_collection
        if target_collection is not None:
            self._assign_collection(target_collection)

        # Read current edit-session state from the scene
        current_name = scene.get(EDIT_COLLECTION_NAME_KEY)
        linked_flag = bool(scene.get(EDIT_COLLECTION_LINKED_KEY))
        current_collection = (
            bpy.data.collections.get(current_name) if current_name else None
        )
        stored_area_id = scene.get(EDIT_COLLECTION_AREA_POINTER_KEY)
        stored_region_id = scene.get(EDIT_COLLECTION_REGION_POINTER_KEY)
        try:
            stored_restore = json.loads(scene.get(EDIT_COLLECTION_RESTORE_KEY) or "null")
        except (TypeError, ValueError):
            stored_restore = None

        # Determine whether we're closing the same collection we would otherwise edit
        closing_same = (
            current_collection is not None
            and target_collection is not None
            and current_collection == target_collection
        )

        # If there's an active edit collection, close it first
        if current_collection is not None:
            self._close_edit_collection(
                context,
                current_collection,
                linked_flag,
                stored_area_id or None,
                stored_region_id or None,
                stored_restore,
            )
            # Clear state
            for key in (
                EDIT_COLLECTION_NAME_KEY,
                EDIT_COLLECTION_LINKED_KEY,
                EDIT_COLLECTION_AREA_POINTER_KEY,
                EDIT_COLLECTION_REGION_POINTER_KEY,
                EDIT_COLLECTION_RESTORE_KEY,
            ):
                if key in scene:
                    del scene[key]

        # If we just closed the same collection, we're done (pure "Close Collection")
        if closing_same:
            self.report({'INFO'}, f"Closed editing for collection '{current_collection.name}'")
            return {'FINISHED'}

        # If there's no collection to start editing, stop here
        if target_collection is None:
            self.report(
                {'WARNING'},
                "No instanced collection found on the active object to start editing",
            )
            return {'CANCELLED'}

        # Start editing the new target collection
        try:
            linked_now, new_area_id, new_region_id, restore = self._start_edit_collection(
                context, target_collection
            )
        except RuntimeError as e:
            self.report({'ERROR'}, f"Failed to prepare collection for editing: {e}")
            return {'CANCELLED'}

        # Persist edit-session state on the scene
        scene[EDIT_COLLECTION_NAME_KEY] = target_collection.name
        scene[EDIT_COLLECTION_LINKED_KEY] = bool(linked_now)
        if restore:
            scene[EDIT_COLLECTION_RESTORE_KEY] = json.dumps(restore)
        else:
            scene.pop(EDIT_COLLECTION_RESTORE_KEY, None)
        if new_area_id:
            scene[EDIT_COLLECTION_AREA_POINTER_KEY] = new_area_id
        else:
            scene.pop(EDIT_COLLECTION_AREA_POINTER_KEY, None)
        if new_region_id:
            scene[EDIT_COLLECTION_REGION_POINTER_KEY] = new_region_id
        else:
            scene.pop(EDIT_COLLECTION_REGION_POINTER_KEY, None)

        if linked_now:
            self.report(
                {'INFO'},
                f"Editing collection '{target_collection.name}' "
                f"(linked to scene and isolated in active view)",
            )
        else:
            self.report(
                {'INFO'},
                f"Editing collection '{target_collection.name}' "
                f"(already in scene, isolated in active view)",
            )

        return {'FINISHED'}


def _collection_instance_poll(context: bpy.types.Context, minimum: int = 1) -> bool:
    if context.mode != 'OBJECT':
        return False
    return len(fn.get_selected_collection_instances(context)) >= minimum


class DecomposeCollectionOperator(bpy.types.Operator):
    bl_idname = "object.decompose_collection_instance"
    bl_label = "Decompose Collection"
    bl_description = (
        "Replace the selected collection instances with editable copies of their contents, "
        "exactly where they were. The source collection is not changed"
    )
    bl_options = {"REGISTER", "UNDO"}

    depth: EnumProperty(
        name="Depth",
        description="How far to go into collection instances nested inside the collection",
        items=prefs_mod.DECOMPOSE_DEPTH_ITEMS,
        default='ALL',
        options={'SKIP_SAVE'},
    )
    levels: IntProperty(
        name="Levels",
        description="Levels of collection instances to expand (1 = only the selected instances)",
        default=2,
        min=1,
        max=fn.DECOMPOSE_MAX_LEVELS,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"depth": "decompose_depth", "levels": "decompose_levels"}

    @classmethod
    def poll(cls, context):
        return _collection_instance_poll(context)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, "depth")
        row = layout.row()
        row.active = self.depth == 'LEVELS'
        row.prop(self, "levels")

    def _levels(self):
        if self.depth == 'TOP':
            return 1
        if self.depth == 'LEVELS':
            return self.levels
        return None

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        instancers = fn.get_selected_collection_instances(context)
        if not instancers:
            self.report({'WARNING'}, "Select at least one collection instance")
            return {'CANCELLED'}

        for obj in context.selected_objects:
            obj.select_set(False)

        created = []
        approximate = 0
        levels = self._levels()
        for instancer in instancers:
            objs, approx = fn.decompose_collection_instance(instancer, levels=levels)
            created.extend(objs)
            approximate += approx

        for obj in created:
            try:
                obj.select_set(True)
            except RuntimeError:
                pass  # not in this view layer
        selectable = [obj for obj in created if obj.select_get()]
        if selectable:
            context.view_layer.objects.active = selectable[0]

        message = f"Decomposed {len(instancers)} instance(s) into {len(created)} object(s)"
        if approximate:
            self.report({'WARNING'}, f"{message}; {approximate} sheared object(s) without mesh data were approximated")
        else:
            self.report({'INFO'}, message)
        return {'FINISHED'}


class MergeCollectionsOperator(bpy.types.Operator):
    bl_idname = "object.merge_collection_instances"
    bl_label = "Merge Collections"
    bl_description = (
        "Merge the collections of the selected instances into one new collection, instanced by "
        "the active instance. Nothing moves visually; source collections are not changed"
    )
    bl_options = {"REGISTER", "UNDO"}

    new_name: StringProperty(
        name="Name",
        description="Name of the merged collection",
        default="",
    )

    @classmethod
    def poll(cls, context):
        return _collection_instance_poll(context, minimum=2)

    def invoke(self, context, event):
        instancers = fn.get_selected_collection_instances(context)
        if len(instancers) < 2:
            self.report({'WARNING'}, "Select at least two collection instances")
            return {'CANCELLED'}
        base = instancers[0].instance_collection.name
        self.new_name = fn.unique_collection_name(f"{base}_merged")
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        self.layout.prop(self, "new_name")

    def execute(self, context):
        instancers = fn.get_selected_collection_instances(context)
        if len(instancers) < 2:
            self.report({'WARNING'}, "Select at least two collection instances")
            return {'CANCELLED'}

        keeper = instancers[0]
        sources = len(instancers)
        merged, approximate = fn.merge_collection_instances(instancers, self.new_name.strip())
        if merged is None:
            self.report({'ERROR'}, "Nothing to merge")
            return {'CANCELLED'}

        for obj in context.selected_objects:
            obj.select_set(False)
        keeper.select_set(True)
        context.view_layer.objects.active = keeper

        message = f"Merged {sources} instances into collection '{merged.name}'"
        if approximate:
            self.report({'WARNING'}, f"{message}; {approximate} sheared object(s) without mesh data were approximated")
        else:
            self.report({'INFO'}, message)
        return {'FINISHED'}


class DuplicateCollectionOperator(bpy.types.Operator):
    bl_idname = "object.duplicate_instanced_collection"
    bl_label = "Duplicate Collection"
    bl_description = (
        "Make an independent copy of the active instance's collection (objects and data) and "
        "switch the selected instances of it to the copy, e.g. to create a variation"
    )
    bl_options = {"REGISTER", "UNDO"}

    new_name: StringProperty(
        name="Name",
        description="Name of the new collection",
        default="",
    )

    @classmethod
    def poll(cls, context):
        return _collection_instance_poll(context)

    def invoke(self, context, event):
        instancers = fn.get_selected_collection_instances(context)
        if not instancers:
            self.report({'WARNING'}, "Select a collection instance")
            return {'CANCELLED'}
        self.new_name = fn.unique_collection_name(instancers[0].instance_collection.name)
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        layout = self.layout
        instancers = fn.get_selected_collection_instances(context)
        if instancers:
            layout.label(text=f"Source: {instancers[0].instance_collection.name}", icon='OUTLINER_COLLECTION')
        layout.prop(self, "new_name")

    def execute(self, context):
        instancers = fn.get_selected_collection_instances(context)
        if not instancers:
            self.report({'WARNING'}, "Select a collection instance")
            return {'CANCELLED'}

        source = instancers[0].instance_collection
        switched = sum(1 for obj in instancers if obj.instance_collection == source)
        new_coll = fn.duplicate_instanced_collection(instancers, self.new_name.strip())
        if new_coll is None:
            self.report({'ERROR'}, "Could not duplicate collection")
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            f"Duplicated '{source.name}' as '{new_coll.name}' and switched {switched} instance(s)",
        )
        return {'FINISHED'}



class ResetCollectionAnchorOperator(bpy.types.Operator):
    bl_idname = "object.reset_collection_anchor"
    bl_label = "Reset Collection Anchor"
    bl_description = (
        "Move the anchor point (instance offset) of the selected instances' collections to the "
        "bottom center of their contents. Every instance of the collection is compensated, so "
        "nothing moves"
    )
    bl_options = {"REGISTER", "UNDO"}

    anchor: EnumProperty(
        name="Anchor",
        description="Where the collection's anchor point goes",
        items=prefs_mod.RESET_ANCHOR_ITEMS,
        default='BOTTOM_CENTER',
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"anchor": "reset_anchor"}

    @classmethod
    def poll(cls, context):
        return _collection_instance_poll(context)

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        depsgraph = context.evaluated_depsgraph_get()
        # One pass per collection; the first selected instance of it maps the cursor.
        targets = {}
        for instancer in fn.get_selected_collection_instances(context):
            coll = fn.get_instanced_collection(instancer)
            targets.setdefault(coll.as_pointer(), (coll, instancer))

        done, skipped, total = [], [], {"instances": 0, "linked": 0, "animated": 0}
        for coll, instancer in targets.values():
            if coll.library is not None:
                skipped.append(f"{coll.name} (linked)")
                continue
            if self.anchor == 'CURSOR':
                space = fn._instance_space(instancer)
                try:
                    anchor = space.inverted() @ context.scene.cursor.location
                except ValueError:
                    anchor = None
            else:
                anchor = fn.collection_anchor_point(coll, depsgraph, self.anchor)
            if anchor is None:
                skipped.append(f"{coll.name} (empty)")
                continue
            counts = fn.set_collection_anchor(coll, anchor)
            for key, value in counts.items():
                total[key] += value
            done.append(coll.name)

        if not done:
            self.report({'WARNING'}, "No anchor changed: " + ", ".join(skipped))
            return {'CANCELLED'}

        message = (
            f"Reset anchor of {', '.join(done)}; compensated {total['instances']} instance(s)"
        )
        notes = []
        if skipped:
            notes.append("skipped " + ", ".join(skipped))
        if total["linked"]:
            notes.append(f"{total['linked']} linked instance(s) could not be adjusted and will shift")
        if total["animated"]:
            notes.append(f"{total['animated']} instance(s) have animated transforms; their keys were not changed")
        if notes:
            message += " (" + "; ".join(notes) + ")"
        self.report({'WARNING'} if total["linked"] or total["animated"] else {'INFO'}, message)
        return {'FINISHED'}


class ApplyCollectionTransformOperator(bpy.types.Operator):
    bl_idname = "object.apply_collection_transform"
    bl_label = "Apply Collection Transform"
    bl_description = (
        "Apply the active instance's rotation and scale to its collection, about the "
        "collection's anchor. Every instance of the collection is compensated, so nothing "
        "moves in any scene"
    )
    bl_options = {"REGISTER", "UNDO"}

    rotation: BoolProperty(name="Rotation", description="Apply the instance's rotation", default=True)
    scale: BoolProperty(name="Scale", description="Apply the instance's scale", default=True)

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and fn.get_instanced_collection(context.active_object) is not None

    def execute(self, context):
        instancer = context.active_object
        coll = fn.get_instanced_collection(instancer)
        if not (self.rotation or self.scale):
            self.report({'WARNING'}, "Nothing to apply: enable Rotation and/or Scale")
            return {'CANCELLED'}

        apply = fn.instance_apply_matrix(instancer, self.rotation, self.scale)
        if fn._is_identity(apply):
            what = " and ".join(name for name, on in (("rotation", self.rotation), ("scale", self.scale)) if on)
            self.report({'INFO'}, f"'{instancer.name}' has no {what} to apply")
            return {'CANCELLED'}

        problems = fn.apply_collection_transform_problems(coll, apply, instancer)
        if problems:
            message = f"Can't apply transform to '{coll.name}': " + "; ".join(problems[:3])
            if len(problems) > 3:
                message += f" (and {len(problems) - 3} more)"
            self.report({'ERROR'}, message)
            return {'CANCELLED'}

        result = fn.apply_collection_transform(coll, apply)

        stage = fn.get_stage_scene()
        notes = []
        if result["baked"]:
            notes.append(f"shear baked into the data of {result['baked']} object(s)")
        if result["animated"]:
            notes.append(f"{result['animated']} instance(s) have animated transforms; their keys were not changed")
        direct = [scene.name for scene in fn._scenes_showing(coll, stage)]
        if direct:
            notes.append(f"shown directly (not instanced) in {', '.join(direct)}, where it turns")
        if stage is not None and coll in fn.get_stage_collections(stage):
            notes.append("on the Collection Stage; Update Collection Stage with Relayout All if it now overlaps")

        message = f"Applied transform to '{coll.name}'; compensated {result['instances']} instance(s)"
        if notes:
            message += " (" + "; ".join(notes) + ")"
        self.report({'WARNING'} if result["animated"] or direct else {'INFO'}, message)
        return {'FINISHED'}


class ReplaceWithInstanceOperator(bpy.types.Operator):
    bl_idname = "object.replace_collection_with_instance"
    bl_label = "Replace with Instance"
    bl_description = (
        "Unload the collection(s) of the selected objects from the scene and replace each "
        "with a collection instance in exactly the same place"
    )
    bl_options = {"REGISTER", "UNDO"}

    pivot: EnumProperty(
        name="Pivot",
        description="Where the instance origin (and the collection's instance offset) goes",
        items=prefs_mod.REPLACE_PIVOT_ITEMS,
        default='BOTTOM_CENTER',
        options={'SKIP_SAVE'},
    )
    top_level: BoolProperty(
        name="Top-Level Collection",
        description=(
            "Replace the outermost collection containing each object (below the scene "
            "collection) instead of the collection that directly holds it"
        ),
        default=False,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"pivot": "replace_pivot", "top_level": "replace_top_level"}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(context.selected_objects)

    @staticmethod
    def _top_level(coll, scene):
        """Walk up through parents inside this scene until just below the scene collection."""
        scene_tree = {c.as_pointer() for c in scene.collection.children_recursive}
        current, seen = coll, set()
        while current.as_pointer() not in seen:
            seen.add(current.as_pointer())
            parents = [p for p in fn.get_collection_parents(current) if p.as_pointer() in scene_tree]
            if not parents:
                break
            current = parents[0]
        return current

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        scene = context.scene
        objects = list(context.selected_objects)
        active = context.active_object
        if active in objects:
            objects.remove(active)
            objects.insert(0, active)

        targets, loose = [], 0
        for obj in objects:
            coll = fn.get_object_collection(obj)
            if coll is None:
                loose += 1
                continue
            if self.top_level:
                coll = self._top_level(coll, scene)
            if coll not in targets:
                targets.append(coll)
        # Skip collections nested inside another target; the outer one covers them.
        targets = [
            coll for coll in targets
            if not any(other != coll and coll in other.children_recursive for other in targets)
        ]
        if not targets:
            self.report({'WARNING'}, "Selected objects are not in a collection")
            return {'CANCELLED'}

        instancers, kept = [], []
        for coll in targets:
            instancer, forced_keep = fn.replace_collection_with_instance(context, coll, self.pivot)
            instancers.append(instancer)
            if forced_keep:
                kept.append(coll.name)

        for obj in context.view_layer.objects:
            obj.select_set(False)
        for instancer in instancers:
            instancer.select_set(True)
        context.view_layer.objects.active = instancers[0]

        message = f"Replaced {len(targets)} collection(s) with instances: " + ", ".join(c.name for c in targets)
        notes = []
        if kept:
            notes.append(f"kept existing instance offset of {', '.join(kept)} (already instanced elsewhere)")
        if loose:
            notes.append(f"skipped {loose} object(s) not in a collection")
        if notes:
            message += " (" + "; ".join(notes) + ")"
        self.report({'INFO'}, message)
        return {'FINISHED'}


def _stage_report(operator: bpy.types.Operator, result: dict, verb: str) -> None:
    """Summarize an update_collection_stage result in one report line."""
    added = result["added"]
    message = f"{verb}: {len(added)} collection(s) added, {result['moved']} placed"
    notes = []
    if result["instanced"]:
        scenes = sorted({scene for scene, _name in result["instanced"]})
        notes.append(
            f"replaced {len(result['instanced'])} direct use(s) with instances in {', '.join(scenes)}"
        )
    if result["nested"]:
        notes.append("part of another stage collection: " + ", ".join(
            f"{name} (in {outer})" for name, outer in result["nested"]
        ))
    if result["absorbed"]:
        notes.append("now inside another stage collection: " + ", ".join(result["absorbed"]))
    if result["skipped"]:
        notes.append("skipped " + "; ".join(f"{name}: {reason}" for name, reason in result["skipped"]))
    if result["overlaps"]:
        notes.append(
            "overlapping (run Update Stage with Relayout All): "
            + ", ".join(f"{a} / {b}" for a, b in result["overlaps"])
        )
    if notes:
        message += " (" + "; ".join(notes) + ")"
    level = {'WARNING'} if result["skipped"] or result["overlaps"] else {'INFO'}
    operator.report(level, message)


def _switch_to_stage(context: bpy.types.Context, stage: bpy.types.Scene) -> None:
    window = context.window
    if window is None or window.scene == stage:
        return
    stage[fn.STAGE_RETURN_SCENE_KEY] = window.scene.name
    window.scene = stage


class UpdateCollectionStageOperator(bpy.types.Operator):
    bl_idname = "scene.update_collection_stage"
    bl_label = "Update Collection Stage"
    bl_description = (
        "Build or update the Collection Stage: a scene with every asset collection (instanced "
        "or marked as asset) in its own spot, for editing. Collections move by shifting their "
        "contents and instance offset together, so instances elsewhere stay put"
    )
    bl_options = {"REGISTER", "UNDO"}

    relayout: BoolProperty(
        name="Relayout All",
        description=(
            "Repack every collection on the stage. Off: collections already on the stage stay "
            "where they are and new ones are added below them"
        ),
        default=False,
    )
    instance_direct_uses: BoolProperty(
        name="Instance Direct Uses",
        description=(
            "Where a collection is shown directly (not instanced) in another scene, replace it "
            "there with an instance in the same place, so it doesn't move. Off: skip it"
        ),
        default=True,
        options={'SKIP_SAVE'},
    )
    spacing: bpy.props.FloatProperty(
        name="Spacing", description="Gap between collections", default=2.0, min=0.0,
        subtype='DISTANCE', unit='LENGTH',
    )
    snap: bpy.props.FloatProperty(
        name="Grid Snap",
        description=(
            "Move collections only by multiples of this step, so grid-aligned parts stay "
            "aligned. 0 disables snapping"
        ),
        default=1.0, min=0.0, subtype='DISTANCE', unit='LENGTH',
    )
    row_width: bpy.props.FloatProperty(
        name="Row Width",
        description="Maximum width of a row of collections. 0 picks a roughly square layout",
        default=0.0, min=0.0, subtype='DISTANCE', unit='LENGTH',
    )
    sort: EnumProperty(
        name="Order",
        items=prefs_mod.STAGE_SORT_ITEMS,
        default='NAME',
    )
    group: EnumProperty(
        name="Group By",
        items=prefs_mod.STAGE_GROUP_ITEMS,
        default='NONE',
    )
    packing: EnumProperty(
        name="Packing",
        items=prefs_mod.STAGE_PACKING_ITEMS,
        default='ROWS',
    )
    labels: BoolProperty(name="Labels", description="Name label in front of each collection", default=True)
    label_size: bpy.props.FloatProperty(
        name="Label Size", default=0.5, min=0.01, subtype='DISTANCE', unit='LENGTH',
    )
    open_stage: BoolProperty(
        name="Open Stage", description="Switch to the stage scene afterwards", default=True,
        options={'SKIP_SAVE'},
    )

    _SETTING_NAMES = ("spacing", "snap", "row_width", "sort", "group", "packing", "labels", "label_size")
    _PREF_DEFAULTS = {
        "instance_direct_uses": "stage_instance_direct_uses",
        "open_stage": "stage_open_after_update",
    }

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def invoke(self, context, event):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        settings = fn.get_stage_settings(fn.get_stage_scene(), prefs_mod.stage_layout_defaults(context))
        for name in self._SETTING_NAMES:
            setattr(self, name, settings[name])
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        stage = fn.get_stage_scene()
        if stage is None:
            layout.label(text=f"Creates scene '{prefs_mod.stage_scene_name(context)}'", icon='SCENE_DATA')
        else:
            layout.label(text=f"{len(fn.get_stage_collections(stage))} collection(s) on '{stage.name}'", icon='SCENE_DATA')
        layout.prop(self, "relayout")
        layout.prop(self, "instance_direct_uses")
        col = layout.column(heading="Layout")
        col.prop(self, "spacing")
        col.prop(self, "snap")
        col.prop(self, "row_width")
        col.prop(self, "sort")
        col.prop(self, "group")
        col.prop(self, "packing")
        col.prop(self, "labels")
        sub = col.column()
        sub.active = self.labels
        sub.prop(self, "label_size")
        layout.prop(self, "open_stage")

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        settings = {name: getattr(self, name) for name in self._SETTING_NAMES}
        result = fn.update_collection_stage(
            context,
            targets=None,
            relayout=self.relayout,
            instance_direct_uses=self.instance_direct_uses,
            settings=settings,
            stage_name=prefs_mod.stage_scene_name(context),
        )
        if self.open_stage:
            _switch_to_stage(context, result["stage"])
        _stage_report(self, result, f"Updated '{result['stage'].name}'")
        return {'FINISHED'}


class SendCollectionToStageOperator(bpy.types.Operator):
    bl_idname = "object.send_collection_to_stage"
    bl_label = "Send to Stage"
    bl_description = (
        "Put the collection(s) of the selection (or the active collection) in a free spot on "
        "the Collection Stage. Where a collection is shown directly in a scene it is replaced "
        "there by an instance in the same place"
    )
    bl_options = {"REGISTER", "UNDO"}

    use_active_collection: BoolProperty(
        name="Active Collection",
        description="Send the active collection (Outliner) instead of the selection's collections",
        default=False,
        options={'SKIP_SAVE'},
    )
    top_level: BoolProperty(
        name="Top-Level Collection",
        description=(
            "For selected objects, send the outermost collection containing each one (below "
            "the scene collection) instead of the collection that directly holds it"
        ),
        default=False,
        options={'SKIP_SAVE'},
    )
    anchor: EnumProperty(
        name="Anchor",
        description=(
            "Instance offset for collections nothing instances yet. Collections that are "
            "already instanced always keep theirs, so their instances don't move"
        ),
        items=prefs_mod.STAGE_ANCHOR_ITEMS,
        default='KEEP',
        options={'SKIP_SAVE'},
    )
    open_stage: BoolProperty(
        name="Open Stage", description="Switch to the stage scene afterwards", default=False,
        options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {"top_level": "send_top_level", "anchor": "send_anchor", "open_stage": "send_open_stage"}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def _targets(self, context):
        targets = []
        if not self.use_active_collection:
            objects = list(context.selected_objects)
            active = context.active_object
            if active in objects:
                objects.remove(active)
                objects.insert(0, active)
            for obj in objects:
                coll = fn.get_instanced_collection(obj)
                if coll is None:
                    coll = fn.get_object_collection(obj)
                    if coll is not None and self.top_level:
                        coll = ReplaceWithInstanceOperator._top_level(coll, context.scene)
                if coll is not None and not coll.get(fn.STAGE_LABELS_KEY) and coll not in targets:
                    targets.append(coll)
        if not targets:
            layer_coll = context.view_layer.active_layer_collection
            coll = layer_coll.collection if layer_coll is not None else None
            if coll is not None and coll != context.scene.collection and not coll.get(fn.STAGE_LABELS_KEY):
                targets.append(coll)
        return targets

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        targets = self._targets(context)
        if not targets:
            self.report({'WARNING'}, "Select objects in a collection, a collection instance, or an active collection")
            return {'CANCELLED'}

        scene = context.scene
        result = fn.update_collection_stage(
            context,
            targets=targets,
            anchor=self.anchor,
            stage_name=prefs_mod.stage_scene_name(context),
            default_settings=prefs_mod.stage_layout_defaults(context),
        )
        # Select the new instances that replaced the collections in this scene.
        new_instances = [
            obj for obj in scene.objects
            if fn.get_instanced_collection(obj) in targets and obj.name in context.view_layer.objects
        ]
        replaced_here = {name for scene_name, name in result["instanced"] if scene_name == scene.name}
        if replaced_here:
            for obj in context.selected_objects:
                obj.select_set(False)
            for obj in new_instances:
                if obj.instance_collection.name in replaced_here:
                    obj.select_set(True)
                    context.view_layer.objects.active = obj

        if self.open_stage:
            _switch_to_stage(context, result["stage"])
        _stage_report(self, result, f"Sent to '{result['stage'].name}'")
        return {'FINISHED'}


class ToggleCollectionStageOperator(bpy.types.Operator):
    bl_idname = "scene.toggle_collection_stage"
    bl_label = "Go to Stage"
    bl_description = "Switch to the Collection Stage scene, or back to the scene you came from"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return context.window is not None and fn.get_stage_scene() is not None

    def execute(self, context):
        stage = fn.get_stage_scene()
        window = context.window
        if window.scene != stage:
            _switch_to_stage(context, stage)
            return {'FINISHED'}
        back = bpy.data.scenes.get(stage.get(fn.STAGE_RETURN_SCENE_KEY, ""))
        if back is None or back == stage:
            back = next((s for s in bpy.data.scenes if s != stage), None)
        if back is None:
            self.report({'WARNING'}, "No other scene to return to")
            return {'CANCELLED'}
        window.scene = back
        return {'FINISHED'}

# Views moved by the last Apply Scale Proxy, so a redo (which undoes the scene but not the
# views) can put them back first: {"proxy": matrix before, "views": {r3d pointer: (before, after)}}.
_SCALE_PROXY_VIEWS = {}


def _scale_proxy_regions(context: bpy.types.Context):
    screen = context.screen
    if screen is None:
        return []
    regions = []
    for area in screen.areas:
        if area.type != 'VIEW_3D':
            continue
        space = area.spaces.active
        if space.region_3d is not None:
            regions.append(space.region_3d)
        regions.extend(r for r in space.region_quadviews if r is not None)
    return regions


def _matrices_close(a, b, tolerance: float = 1e-5) -> bool:
    return all(abs(a[r][c] - b[r][c]) <= tolerance for r in range(4) for c in range(4))


class WorldScaleProxyOperator(bpy.types.Operator):
    bl_idname = "object.world_scale_proxy"
    bl_label = "Scale World to Proxy"
    bl_description = (
        "First run: add a true-size proxy character at the 3D cursor. Move, rotate and scale it "
        "until it looks right against the scene, then run again: the scene takes the opposite "
        "change and the proxy returns to its true size, keeping what you saw"
    )
    bl_options = {"REGISTER", "UNDO"}

    step: EnumProperty(
        items=[('ADD', "Add", ""), ('APPLY', "Apply", "")],
        default='ADD',
        options={'HIDDEN', 'SKIP_SAVE'},
    )
    height: FloatProperty(
        name="Height",
        description="The proxy's true height (6 ft by default)",
        default=fn.SCALE_PROXY_DEFAULT_HEIGHT, min=0.01, soft_max=10.0,
        unit='LENGTH', precision=4,
        options={'SKIP_SAVE'},
    )
    use_location: BoolProperty(
        name="Location",
        description=(
            "Carry the scene so the spot the proxy stands on comes back to where it was placed. "
            "Off: the scene rotates and scales about the proxy's feet and the proxy stays there"
        ),
        default=True, options={'SKIP_SAVE'},
    )
    use_rotation: BoolProperty(
        name="Rotation",
        description="Turn the scene by the opposite of the proxy's rotation",
        default=True, options={'SKIP_SAVE'},
    )
    use_scale: BoolProperty(
        name="Scale",
        description="Scale the scene by the opposite of the proxy's scale",
        default=True, options={'SKIP_SAVE'},
    )
    uniform_scale: BoolProperty(
        name="Uniform (Height)",
        description=(
            "Scale the scene evenly by the proxy's height (its Z scale). Off: use the proxy's "
            "scale on each axis, which can't be held exactly by rotated objects"
        ),
        default=True, options={'SKIP_SAVE'},
    )
    adjust_data: BoolProperty(
        name="Adjust Cameras & Lights",
        description=(
            "Scale camera clipping, focus distance and ortho scale, and light power (inverse "
            "square) and point/spot radius, so renders look the same at the new size"
        ),
        default=True, options={'SKIP_SAVE'},
    )
    follow_view: BoolProperty(
        name="Follow in Viewport",
        description="Move the 3D Views with the scene, so the picture stays the same",
        default=True, options={'SKIP_SAVE'},
    )
    keep_proxy: BoolProperty(
        name="Keep Proxy",
        description="Keep the proxy after applying, back at its true size, to check or adjust again",
        default=True, options={'SKIP_SAVE'},
    )

    _PREF_DEFAULTS = {
        "height": "scale_proxy_height",
        "uniform_scale": "scale_proxy_uniform",
        "adjust_data": "scale_proxy_adjust_data",
        "follow_view": "scale_proxy_follow_view",
        "keep_proxy": "scale_proxy_keep",
    }

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and context.scene is not None and context.view_layer is not None

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        if self.step == 'ADD':
            layout.prop(self, "height")
            return
        col = layout.column(heading="Apply")
        col.prop(self, "use_location")
        col.prop(self, "use_rotation")
        col.prop(self, "use_scale")
        sub = col.column()
        sub.active = self.use_scale
        sub.prop(self, "uniform_scale")
        col = layout.column(heading="Options")
        col.prop(self, "adjust_data")
        col.prop(self, "follow_view")
        col.prop(self, "keep_proxy")

    def execute(self, context):
        prefs_mod.apply_operator_defaults(self, context, self._PREF_DEFAULTS)
        proxy = fn.get_scale_proxy(context)
        if proxy is None:
            self.step = 'ADD'
            fn.add_scale_proxy(context, self.height)
            self.report(
                {'INFO'},
                "Added Scale Proxy at the 3D cursor. Move, rotate and scale it to fit the scene, "
                "then run Apply Scale Proxy",
            )
            return {'FINISHED'}
        self.step = 'APPLY'
        return self._apply(context, proxy)

    def _apply(self, context, proxy):
        global _SCALE_PROXY_VIEWS
        if not (self.use_location or self.use_rotation or self.use_scale):
            self.report({'WARNING'}, "Nothing to apply: enable Location, Rotation and/or Scale")
            return {'CANCELLED'}

        before = proxy.matrix_world.copy()
        regions = _scale_proxy_regions(context)

        # A redo undid the scene but not the views: put the views back where they were.
        last = _SCALE_PROXY_VIEWS
        _SCALE_PROXY_VIEWS = {}
        if last and _matrices_close(last["proxy"], before):
            for r3d in regions:
                states = last["views"].get(r3d.as_pointer())
                if states is not None and fn.view_states_match(fn.view_state(r3d), states[1]):
                    fn.set_view_state(r3d, states[0])

        delta, factor = fn.scale_proxy_delta(
            proxy, self.use_location, self.use_rotation, self.use_scale, self.uniform_scale
        )
        if factor < 1e-6:
            self.report({'ERROR'}, "The proxy is scaled to zero; can't scale the scene by that")
            return {'CANCELLED'}
        if fn._is_identity(delta):
            self.report({'INFO'}, "The proxy is at its true size and pose: nothing to apply")
            return {'CANCELLED'}

        inverse = delta.inverted_safe()
        w = 1.0 / factor
        result = fn.apply_world_transform(context, proxy, inverse, w, self.adjust_data)

        loc, rot, scale = (inverse @ before).decompose()
        proxy.matrix_world = Matrix.LocRotScale(loc, rot, scale)

        if self.follow_view:
            views = {}
            for r3d in regions:
                old = fn.view_state(r3d)
                fn.transform_view(r3d, inverse, w)
                views[r3d.as_pointer()] = (old, fn.view_state(r3d))
            _SCALE_PROXY_VIEWS = {"proxy": before, "views": views}

        if not self.keep_proxy:
            fn.remove_scale_proxy(proxy)

        changes = []
        if abs(w - 1.0) > 1e-6:
            changes.append(f"scaled ×{w:.4g}")
        angle = math.degrees(delta.decompose()[1].angle)
        if angle > 1e-3:
            changes.append(f"rotated {angle:.4g}°")
        if self.use_location and (delta.to_translation()).length > 1e-6 and not changes:
            changes.append("moved")
        message = f"Scene {', '.join(changes) or 'moved'}: {result['moved']} object(s)"

        notes = []
        if result["cameras"] or result["lights"]:
            notes.append(f"adjusted {result['cameras']} camera(s), {result['lights']} light(s)")
        if result["linked"]:
            notes.append(f"skipped linked {', '.join(result['linked'][:3])}" + (" ..." if len(result["linked"]) > 3 else ""))
        if result["animated"]:
            notes.append(f"{result['animated']} have animated transforms; their keys were not changed")
        if result["approximated"]:
            notes.append(f"{result['approximated']} can't hold non-uniform scale over rotation exactly")
        if result["double"]:
            notes.append(
                "objects shown directly and inside instances of "
                + ", ".join(sorted(result["double"])) + " moved twice there"
            )
        if result["shared"]:
            notes.append("also changed in scene(s) " + ", ".join(sorted(result["shared"])))
        if notes:
            message += " (" + "; ".join(notes) + ")"
        warn = result["linked"] or result["animated"] or result["approximated"] or result["double"] or result["shared"]
        self.report({'WARNING'} if warn else {'INFO'}, message)
        return {'FINISHED'}


class RemoveScaleProxyOperator(bpy.types.Operator):
    bl_idname = "object.world_scale_proxy_remove"
    bl_label = "Remove Scale Proxy"
    bl_description = "Delete the scale proxy without changing the scene"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and fn.get_scale_proxy(context) is not None

    def execute(self, context):
        proxies = [obj for obj in context.scene.objects if fn.is_scale_proxy(obj)]
        for proxy in proxies:
            fn.remove_scale_proxy(proxy)
        self.report({'INFO'}, f"Removed {len(proxies)} scale prox{'y' if len(proxies) == 1 else 'ies'}")
        return {'FINISHED'}


classes = [
    CUSTOMUTILS_PG_gn_network_selection_item,
    CUSTOMUTILS_PG_gn_parameter_selection_item,
    CUSTOMUTILS_PG_gn_match_network_item,
    CUSTOMUTILS_UL_gn_network_selection,
    CUSTOMUTILS_UL_gn_parameter_selection,
    CUSTOMUTILS_UL_collection_picker,
    DistanceMeasureOperator,
    CopyTransformationsOperator,
    PasteTransformationsOperator,
    ClearTransformationsClipboardOperator,
    CopyGeometryNodesModifierAttributesOperator,
    PasteGeometryNodesModifierAttributesOperator,
    SelectObjectsWithMatchingGeometryNodesOperator,
    ExportGeometryNodesNetworkToJSONOperator,
    ImportGeometryNodesNetworkFromJSONOperator,
    SetOriginToBottomCenterOperator,
    RemoveDuplicateMaterialsOperator,
    MoveSelectedToCollectionOperator,
    ReloadAllImagesOperator,
    CopyRenderSettingsToAllScenesOperator,
    EditInstancedCollectionOperator,
    DecomposeCollectionOperator,
    MergeCollectionsOperator,
    DuplicateCollectionOperator,
    ReplaceWithInstanceOperator,
    ResetCollectionAnchorOperator,
    ApplyCollectionTransformOperator,
    UpdateCollectionStageOperator,
    SendCollectionToStageOperator,
    ToggleCollectionStageOperator,
    WorldScaleProxyOperator,
    RemoveScaleProxyOperator,
]

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.custom_utils_gn_network_selection_items = CollectionProperty(
        type=CUSTOMUTILS_PG_gn_network_selection_item
    )
    bpy.types.WindowManager.custom_utils_gn_network_selection_index = IntProperty(default=0)
    bpy.types.WindowManager.custom_utils_gn_parameter_selection_items = CollectionProperty(
        type=CUSTOMUTILS_PG_gn_parameter_selection_item
    )
    bpy.types.WindowManager.custom_utils_gn_parameter_selection_index = IntProperty(default=0)
    bpy.types.WindowManager.custom_utils_gn_match_network_items = CollectionProperty(
        type=CUSTOMUTILS_PG_gn_match_network_item
    )
    bpy.types.WindowManager.custom_utils_gn_match_network_index = IntProperty(default=0)
    
def unregister():
    for prop_name in (
        "custom_utils_gn_network_selection_items",
        "custom_utils_gn_network_selection_index",
        "custom_utils_gn_parameter_selection_items",
        "custom_utils_gn_parameter_selection_index",
        "custom_utils_gn_match_network_items",
        "custom_utils_gn_match_network_index",
    ):
        if hasattr(bpy.types.WindowManager, prop_name):
            delattr(bpy.types.WindowManager, prop_name)

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    
