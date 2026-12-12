# EV Toolkit (Blender Addon)

Everyday modeling, selection and scene-management tools, with configurable pie menus
(formerly “Custom Utilities”; it also replaces the older “Custom Pie Menus” / ev_pies addon):

- Measure surface point distance from active camera
- Copy/Paste/Clear transformations (with light/camera extras)
- Set origin to bottom center of bounding box
- Remove duplicate materials (node-identical remap & cleanup)
- Collection tools (own menu and pie): edit, duplicate, decompose and merge
  collection instances, replace a collection with an instance, reset a
  collection's anchor point, apply an instance's rotation/scale to its
  collection, and move selected objects to any collection
- Collection Stage: a dedicated scene with every asset collection laid out in its
  own spot for editing, without moving any instance in any scene or file
- Copy the current scene's Render Properties to all other scenes
- Scale Proxy: rescale (and turn) a whole scene around a true-size 6 ft proxy character
- Pie menus for axis-constrained Move / Rotate / Scale (G / R / S) and for
  selection (D: select linked in Object Mode, edge loops/rings in Edit Mode)
- Photoshop-style texture painting: import Photoshop brushes (.abr), a Photoshop
  color panel (hue ring and triangle) over the canvas, and Photoshop hotkeys
- Paint & bake tools (own menu and pie): paint the selected object, save painted
  textures, and bake procedural materials to textures or palettes

## Install

This is a Blender extension (4.5+). The addon lives in `ev_toolkit/`
with a `blender_manifest.toml`; the folder name must stay a valid Python
identifier matching the manifest `id`, or Blender skips it.

### Local repository (development)

1. Edit → Preferences → Get Extensions → Repositories (▾) → **+** → Add Local Repository.
2. Set the directory to the root of this git repo (the folder containing `ev_toolkit/`).
3. Enable “EV Toolkit” under Add-ons. Edits to the source load on Blender restart
   or by disabling/enabling the addon.

### From zip

Drag `ev-toolkit.zip` into Blender, or Preferences → Add-ons (▾) → Install from Disk.
Rebuild the zip after changes:

```
blender --command extension build --source-dir ev_toolkit --output-filepath ev-toolkit.zip
```

## Usage

- Utilities menu: 3D View → Header → Utilities
- Utilities pie: press `V` in Object Mode to open “Utilities Pie” (layout and hotkeys: see Preferences)
- Collections menu: 3D View → Header → Collections
- Collections pie: press `C` in Object Mode to open “Collections Pie”
  (circle select stays on `C` in other modes)
- Paint & Bake menu: 3D View → Header → Paint & Bake
- Paint & Bake pie: press `Y` in Object Mode or Texture Paint to open “Paint & Bake Pie”:
  paint, save, brush/eraser and the color panel (in Texture Paint), and bake to
  texture or palette, transfer or re-bake
- Move / Rotate / Scale pies: `G` / `R` / `S` in Object Mode and mesh Edit Mode
- Select Linked pie: `D` in Object Mode; Select Loops pie: `D` in mesh Edit Mode

### Scale Proxy (fix a scene's scale against a person)
1. Utilities → **Add Scale Proxy**: a 6 ft (1.8288 m) mannequin appears at the 3D cursor,
   facing -Y. Its scale 1 is its true height.
2. Move, rotate and scale the proxy until it looks right in the scene (standing in a
   doorway, next to a table...).
3. Utilities → **Apply Scale Proxy**: every object in the view layer takes the opposite
   change and the proxy goes back to its true size, so what you saw stays the same but
   the scene is now at real-world scale. Scaling the proxy 2× halves the scene; turning it
   90° turns the scene -90° (about the proxy).
   - Redo panel: apply Location / Rotation / Scale. With Location off, the scene pivots on
     the proxy's feet instead of being carried back to where the proxy was placed.
     Uniform (Height) scales evenly by the proxy's Z scale.
   - Adjust Cameras & Lights scales clipping, focus distance and ortho scale, plus light
     power (inverse square) and point/spot radius, so renders match.
   - Follow in Viewport moves the 3D Views too, so the picture doesn't jump.
   - Keep Proxy leaves it in place for another pass; **Remove Scale Proxy** deletes it.
   - Only roots move (children follow); objects in excluded collections (instance
     sources) are left alone, so instances don't move twice. Animated transforms keep
     their keys and are reported.

### Photoshop-style texture painting
Select the object and click **Paint <object>** in the 3D View sidebar's **EV Paint**
tab (or Paint & Bake → Paint Selected Object, or `Y`). You paint straight on the model in the
3D View: it switches to Texture Paint on the object's own material textures (its
base color first, never some other image left as the paint canvas), shows the
texture in any Image Editor, and turns on textured Solid shading. The sidebar
then lists only that object's textures: click one to paint it, **Save Painted**
writes changed image files (new or packed images are packed into the .blend),
**New Texture** adds one.

**Bake Selected to Texture** (EV Paint sidebar, Paint & Bake menu and pie) turns procedural
materials into textures you can paint. For each selected mesh it bakes the
material's color (Cycles' diffuse color pass, so no lighting) into one image per
object, at 512 to 8K, and wires it in. **Bake From Shader** (default) starts at the
shader that defines the material: it looks past nodes between it and the Material
Output that only pass a shader along, such as an atmosphere group, which aren't
baked and stay wired in. **Bake From Material Output** bakes and replaces
everything plugged into the output instead.
- A shader with a color input (Principled Base Color, or Color): the image
  replaces what fed that input, on every output using it (EEVEE and Cycles
  outputs included). Metallic doesn't darken the bake.
- A Mix Shader, node group or similar: the image goes into a new Principled BSDF
  that becomes the surface on every output.
- A color plugged straight into a shader input (an atmosphere group's, say): that
  color is baked and the image takes its place.

The replaced nodes stay in the material, unplugged, or with **Delete Old Nodes**
are deleted (only those feeding nothing else; such objects can't be re-baked). Images are saved to `baked_textures/` next to the .blend (or
packed if it's unsaved). Then it starts painting the active object.
- **UVs**: by default each object gets its own **EV Bake UV** map, used only
  by the baked image and packed tight at one texel density (**Pack Search**:
  seconds per object spent packing it tighter), so overlapping or tiled UVs don't
  break the bake. Existing UV maps stay as they are and still drive everything
  else; painting uses the bake map. **Existing UVs** bakes
  onto the active UV map instead, for objects whose UVs are already clean.
- **Samples** (Auto): one Cycles sample per pixel is exact for plain procedural
  nodes, but nodes that trace rays (Ambient Occlusion, Bevel) give speckled noise
  at one sample, so materials with them bake at 64 samples (slower: about a minute
  for a big terrain at 4K). Set a number to override it. The bake matches a Cycles
  render of the material; EEVEE computes Ambient Occlusion (and Pointiness)
  differently, so Material Preview can look a little different.
- A material another object also uses gets copied for the baked object, so the
  other object keeps its look.
- **Already Baked**: objects already baked are skipped by default.
  - **Transfer** keeps the baked image, painting included, and bakes it onto a
    new UV layout and/or the chosen resolution, reading it through its old UVs.
    It needs no procedural nodes, so it works after **Delete Old Nodes** too.
  - **Re-bake** bakes from the procedural nodes again and replaces the image,
    painting included.
  - Either lays out **EV Bake UV** anew (with **Pack Search** seconds spent
    packing it tighter); turn off **New UV Layout** to change only the size.
- **Bake To Palette**: for big objects with few colors (terrain, rocks), a tiny
  palette image (a few hundred pixels across) instead of a texture. The color is
  sampled at every face corner, grouped into **Colors** palette colors, and each
  face's UVs on its own **EV Palette UV** map are moved onto its color, as game
  palette atlases do. With **Gradients**, a face can also blend between two
  palette colors along a gradient strip, wherever that fits clearly better.
  **Clean Up** smooths away specks. Recolor a strip in the image to recolor every
  face using it. Detail smaller than a face is lost, and it isn't for painting.
  **Transfer** turns an existing baked texture into a palette, or a palette back
  into a texture.

In Texture Paint mode (3D View or Image Editor):

- **Import Photoshop Brushes**: File → Import → Photoshop Brushes (.abr), or the
  **EV Paint** sidebar tab. Each preset becomes a brush asset with its tip image,
  shown in the brush shelf. **Save To** keeps them in the current file or writes
  them to an asset library (its `Photoshop Brushes` folder, `Photoshop/<set>`
  catalog) so every file has them.
  - Carried over: diameter, spacing, angle, roundness, flip, hardness (round tips),
    opacity, flow, blend mode, pen pressure on size (with Minimum Diameter) and
    opacity/flow, angle jitter, angle following the stroke, scattering, color jitter.
  - Not carried over (Blender has no equivalent): size/roundness/count jitter,
    dual brush, texture patterns, wet edges, noise, build-up, tilt, fade. Each
    brush lists what it lost in its asset description, also shown in the sidebar.
  - Brush sizes only differ per brush with **Same Size for All Brushes** off
    (sidebar), Blender's unified size setting.
- **Color panel**: H/S/B sliders, foreground/background swatches (click the
  background swatch to swap) and a hue ring around a saturation/brightness
  triangle. By default it sits in the **Color** panel at the top of the sidebar's
  EV Paint tab, sized to the sidebar, so it collapses and hides with that panel.
  Set it to **Floating** (in that panel or Preferences) to put it over the canvas:
  drag its title bar to move it, click its arrow to collapse it. Esc or
  right-click while dragging undoes the change. F6 shows/hides it.
- **Hotkeys** (Image Paint keymap, editable in Preferences → Painting): Alt-click
  sample color, E eraser (the active brush erasing to transparency), B brush,
  1–9/0 opacity 10–100%, F6 color panel, Cmd-drag orbit in the 3D View (Blender
  otherwise takes Cmd-click as "paint inverted" there). Blender already has
  `[`/`]` for size and X to swap colors.

### Moving from Custom Utilities / ev_pies
- The extension id changed (`custom_blender_utils` → `ev_toolkit`), so Blender sees
  a new addon: disable the old “Custom Utilities” entry if it still shows, enable
  “EV Toolkit”, and set your pie layouts and tool defaults again.
- Disable or remove the old “Custom Pie Menus” (ev_pies) addon. Its pies are all
  here, and it also replaced Blender's own Select Active Camera operator.

### Preferences
Edit → Preferences → Add-ons → EV Toolkit. Five tabs:

- **Pie Menus**: every pie, grouped by the modes its hotkey works in. Each row
  shows the pie's hotkey and an on/off switch per mode (e.g. turn the G/R/S
  pies off to get Blender's plain transform keys back); expand it for the
  layout, a 3×3 grid matching the pie. Pick any addon action (or Empty) for
  each of the eight directions; the same action can go in several pies. Per
  pie: hotkey (key, modifiers, on/off, restore, using Blender's keymap editor,
  so changes save with your keymap), Icons on/off, Reset (default layout) and
  Clear. A collapsible box shows Blender's own pie
  settings (radius, thresholds, timeouts); those affect every pie in Blender.
- **Interface**: show or hide the Utilities and Collections header menus, the
  Copy Render Settings button in Render Properties, and Send to Stage in the
  Outliner's collection menu.
- **Tools**: the options tools start with: Measure (decimal places, copy to
  clipboard), Geometry Nodes (paste excludes active, import attaches to active,
  export folder), Copy Render Settings (include output), Scale Proxy (height,
  uniform scale, cameras & lights, follow viewport, keep proxy).
- **Collections**: the options collection tools start with (Decompose depth
  and levels, Replace with Instance pivot and top-level, Reset Anchor anchor) and
  the Collection Stage: scene name, Update/Send options, and the layout a new
  stage starts with (each stage then keeps its own layout).
- **Painting**: color panel on/off, placement (sidebar or floating), floating size,
  collapse and position reset; the asset library
  Import Photoshop Brushes saves to by default; the Texture Paint hotkeys.

Tool options set here are where each run starts; the redo panel still changes
them for that run. (Before 0.4.0 these options remembered the last run instead.)

### Collection Tools
All of these work on collection instances (empties instancing a collection).
Source collections are never modified; copies get their own object data
(materials stay shared).

- **Edit / Close Collection**: link and isolate the active instance's collection
  for editing; run again to close. Works on collections excluded from the view
  layer (e.g. after Replace with Instance): they are shown while editing and
  excluded again on close.
- **Duplicate Collection**: copy the active instance's collection (child
  collections, objects, data) under a new name, e.g. `ladder` → `ladder-metal`,
  and switch the selected instances of it to the copy. Other instances keep the
  original. Internal references (parenting, modifier/GN object inputs,
  constraints, drivers) point at the copies.
- **Decompose Collection**: replace the selected instances with editable copies
  of their contents at exactly the same world transforms (including instance
  offset, nested instances, and non-uniform instance scale). Parts land in the
  instance's collections and keep the instance's parent. “Depth” (redo panel)
  sets how far it goes into nested collection instances: **Top Level** expands
  only the selected instances (instances inside stay instances), **Levels**
  expands a set number of levels (1 = top level only, 2 = one level of nesting
  below, ...), and **Fully Recursive** expands everything.
- **Merge Collections**: merge the collections of 2+ selected instances into one
  new collection instanced by the active instance; the other instances are
  removed and nothing moves visually.
- **Replace with Instance**: select any object in a collection (e.g. one block of
  a wall). The collection is excluded from the view layer (unloaded, but kept in
  the outliner) and replaced by an instance in exactly the same place, created
  in the collection's parent. Redo panel: Pivot (bottom center, bounds center,
  active object, 3D cursor, or current instance offset) and Top-Level
  Collection (replace the outermost collection instead of the direct one). If
  the collection is already instanced elsewhere, its instance offset is kept so
  those instances don't move.
- **Reset Collection Anchor**: select an instance; its collection's anchor point
  (instance offset) moves to the bottom center of the collection's contents.
  Every instance of the collection in the file (any scene, nested or parented) is
  shifted to compensate, so nothing moves. Redo panel: Anchor (bottom center,
  bounds center, 3D cursor, or the collection origin). Instances with animated
  transforms or linked from a library are reported, since they can't be
  compensated.
- **Apply Collection Transform**: select a rotated and/or scaled instance; its
  rotation and scale are applied to the collection itself, about the
  collection's anchor, so the instance ends up with no rotation and a scale of
  1. Every instance of the collection (and of its child collections) in the
  file is counter-rotated/scaled, so none of them moves in any scene. Redo
  panel: Rotation, Scale. It refuses (and says why) rather than move
  something: objects shared with or parented to objects outside the
  collection, animated or constrained top-level objects, or an instance whose
  scale differs non-uniformly from the selected one while rotated
  differently (it would need shear; parented instances absorb it in their
  parent inverse). Objects needing shear get it baked into their own data
  when it isn't shared. Only collection-instance empties are compensated:
  Geometry Nodes Collection Info, particles, and other files linking the
  collection are not.
- **Move Selected to Collection**: filter collections by name, pick the target,
  confirm.

### Collection Stage
A scene (“Collection Stage”) where every asset collection sits in its own spot,
side by side on the ground, with a name label in front. Go there to tweak
collections in place; every instance of them updates.

How collections are placed: a collection's objects are shared by every scene
that uses it, so a collection is put in its spot by moving its contents **and**
its instance offset by the same amount. Instances draw relative to the instance
offset, so instances in every scene, and in other files that link the
collection, do not move.

- **Build / Update Collection Stage** (Collections menu): creates the stage on
  first run, then adds every asset collection not on it yet (collections that
  are instanced anywhere or marked as assets). Collections already on the stage
  stay where they are; new ones are added in rows below. Dialog options:
  - Relayout All: repack every collection (e.g. after edits made them overlap;
    overlaps are reported).
  - Instance Direct Uses: where a collection is shown directly (not instanced)
    in another scene, it is replaced there by an instance in the same place, as
    with Replace with Instance, so it doesn't move. Off: such collections are
    skipped.
  - Layout: spacing, grid snap (collections only move by whole grid steps, so
    modular parts stay grid-aligned), row width, order (name or size), labels.
    These are saved with the stage and used by Send to Stage.
  - Group By: **None**, or **Scene**: one block per scene, side by side with a
    scene-name header (when labels are on), holding the collections only that
    scene uses (linked, instanced, or nested inside something it uses).
    Collections used by several scenes go in a **Shared** block, unused ones in
    **Unused**. Grouping applies to the collections an update places, so use
    Relayout All to regroup the whole stage; Send to Stage ignores it.
  - Packing: **Rows** (strict rows, each as deep as its deepest collection) or
    **Bounding Box** (each collection's bounding box is packed into the gaps rows
    would leave, e.g. beside a long collection; Order: Size packs tightest).
- **Send to Stage** (Collections menu and pie, Outliner collection right-click):
  puts the selection's collections (the collection of a selected instance, or
  the collection holding a selected object) in a free spot. Run it on a
  collection you just built: it moves to the stage and is replaced by an
  instance where you built it. Collections already on the stage are moved to a
  free spot. Redo panel: Top-Level Collection, Anchor (instance offset for
  collections nothing instances yet; instanced ones always keep theirs), Open
  Stage.
- **Go to Stage / Back from Stage**: switch between the stage and the scene you
  came from.

Collections nested in a stage collection ride along with it. A collection is
skipped (and reported) when its contents can't be moved as one block: an object
also in a collection outside it, an object parented to one outside it, an
animated location on a top-level object, a child collection shown on its own
in another scene, or a library-linked collection. Edit Collection on an instance
now shows the collection at its stage spot.

### Select & Transform Pies
- **Move / Rotate / Scale** (`G` / `R` / `S`, Object Mode and mesh Edit Mode):
  X, Y and Z constrain to that axis; the top slot transforms freely. These
  replace Blender's G/R/S keys while their hotkeys are on.
- **Select Linked** (`D`, Object Mode): Material, Object Data, Children
  (recursive), Same Type, Same Color, Active Camera, Same Light Type and
  Instanced Collection. Options that don't apply to the active object (no
  materials, not a light, not a collection instance) are hidden, keeping
  their slot.
- **Select Loops** (`D`, mesh Edit Mode): Edge Loops and Edge Rings from the
  selected edges, Select Less, Select More.

All of these are ordinary actions too: put any of them in any pie slot.

### Transformations Clipboard
- Copy from selected: Utilities → “Copy Transformations”.
- Paste to selected: Utilities → “Paste Transformations”.
- Clear clipboard: Utilities → “Clear Transformations”.

### Copy Render Settings to All Scenes
Render Properties → button under the render engine (also in the Utilities menu).
Copies everything in the Render tab — engine, EEVEE/Cycles/Workbench settings,
light paths, film, motion blur, simplify, performance, bake, Freestyle, Grease
Pencil and color management — to every other scene. Level Link settings are not
copied. Enable “Include Output Properties” to also copy resolution, frame rate,
output path, file format and metadata.

## Notes

- Requires Blender 4.5+.
- Operators are undoable where applicable.
