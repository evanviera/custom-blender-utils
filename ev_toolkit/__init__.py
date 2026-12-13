"""Package entry for the EV Toolkit Blender addon.

Handles module reloading during development and delegates to submodules for
registration.
"""

import importlib

bl_info = {
    "name": "EV Toolkit",
    "author": "Evan Viera",
    "version": (0, 7, 0),
    "blender": (4, 5, 0),
    "location": "3D View > Header menus (Utilities, Collections, Paint & Bake) and pie menus: V Utilities, C Collections, Y Paint & Bake, D Select, G/R/S Move/Rotate/Scale; Texture Paint > Sidebar > EV Paint",
    "description": "Everyday modeling, selection and scene-management tools with configurable pie menus, plus Photoshop-style texture painting.",
    "warning": "",
    "wiki_url": "",
    "category": "Interface",
}

from . import functions
from . import catalog
from . import preferences
from . import operators
from . import ui
from . import abr
from . import brush_import
from . import color_wheel
from . import painting
from . import bake_uv
from . import bake_palette
from . import bake
from . import psd_writer
from . import matte_export

# If any of these modules were previously imported, reload them (dependencies first)
if "bpy" in locals():
    importlib.reload(functions)
    importlib.reload(catalog)
    importlib.reload(preferences)
    importlib.reload(operators)
    importlib.reload(ui)
    importlib.reload(abr)
    importlib.reload(brush_import)
    importlib.reload(color_wheel)
    importlib.reload(painting)
    importlib.reload(bake_uv)
    importlib.reload(bake_palette)
    importlib.reload(bake)
    importlib.reload(psd_writer)
    importlib.reload(matte_export)

import bpy  # noqa: E402  (marks a reload on the next import)


def register():
    preferences.register()
    operators.register()
    ui.register()
    painting.register()
    bake.register()
    matte_export.register()
    preferences.register_keymaps()
    painting.register_keymaps()


def unregister():
    painting.unregister_keymaps()
    preferences.unregister_keymaps()
    matte_export.unregister()
    bake.unregister()
    painting.unregister()
    ui.unregister()
    operators.unregister()
    preferences.unregister()
