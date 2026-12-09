Sketchfab Link -> Grid (Dang)      sketchfab_link_grid.py  (install: Preferences > Add-ons > Install from Disk, or the .zip)

Blender sidebar (N) > "Sketchfab Grid":
  1. Storage folder  - every model gets its own sub-folder.
  2. Model links     - Add / Paste (several links at once are split into rows).
  3. Grid settings   - spacing, columns, size (by Height or Largest side), equal cells, auto upright, face front,
                       clean normals, grey Solid view (off = Material Preview with textures).
  Generate models    - SketchDump downloads+converts each link, the add-on imports it, stands it upright, faces it
                       to the front (-Y), puts its empty at the middle of the footprint on the ground (z=0) and
                       lays everything on a straight grid.
  Tidy existing models / Re-grid - repair models already in the scene.
  Fix selected model - rotate buttons + "Remember": saved in ~/.config/sketchfab_grid/orientations.json and reused
                       the next time that model is imported.

Each link card shows warnings (missing parts, not on ground, cannot stand, clean-up failed). No warning = all checks passed.

SketchDump (Workflow AI/SketchDump, also ~/.local/share/sketchdump) repairs what osgconv gets wrong:
  * shared parts (4 wheels = 1 mesh referenced 4x) are expanded so none go missing
  * wrong node rotations are replaced by the exact matrices from file.osgjs; sheared parts are baked into the mesh
  * wireframe junk, specks, flipped faces/normals are cleaned in Blender; raw osgconv output is kept in raw/
  * it prints "all N part(s) present" or "WARNING: only X of N parts reached the glTF"
Never call bpy.ops.ed.undo() from a script (it crashes Blender 5.3).

Rigged models (characters with a skeleton / animation): SketchDump bakes the DEFAULT pose into the mesh and removes the
skeleton and every animation clip (no bone gizmos, no actions). A small model_hint.json next to the model tells the add-on
it is a character, so it is stood upright; models with eye meshes are turned to face the front by their eyes.
Models generated with an older version still contain the rig - delete them and generate again.

v1.5.0 - panel sections: (top) Generate / Tidy scene / Re-arrange all / status; 1 Links & storage; 2 Grid & size (box, spacing,
columns, empty size - all live); 3 Orientation & look (collapsed); 4 Fix selected model (collapsed).
Each model's empty is at the middle of its WHOLE bounding box on the ground; the invisible box is centred on it, so models
fill the box. Every empty is drawn at the same on-screen size (Empty size). Live updates are plain arithmetic on a cached box
per model (~0.4 ms for 20 models); the rest of any lag is Blender redrawing a heavy viewport (Solid view is lighter than
Material Preview while you drag).

v1.8.0 - no custom "fix" tools. If a model is turned the wrong way, select it and use Blender's own keys (R, X, 90 ...), then press
Re-arrange grid: the add-on keeps your rotation, grounds the model, puts its empty at the middle-down and refits it to the box.

v1.9.0 - "Rotate selected model": pick X / Y / Z, then Left 90 (-90), 180 or Right 90 (+90); the model is re-grounded, its empty returns to the
middle-down and it is refitted to the box. "Repair & stand up all" is ~3x faster (first press) and ~8x faster when run again (meshes already cleaned are
skipped). Slider changes (spacing, columns, box, empty size) are applied immediately (no throttling).

v1.9.1 - Rotate buttons now change ONLY the selected model(s): each stays in its own grid spot, nothing else is moved (in Height / Largest-side
mode the grid cell depends on the widest/deepest model, so re-laying out everything after one rotation used to shift the other models).
Press "Re-arrange grid" if you want the whole grid re-spaced for the new footprint.

v1.9.2 - Rotate buttons are a pure rotation: the model keeps its exact size (no re-fit). In Height mode every model remembers its standing height
(sfg_h), so a model lying on its side is not blown up by the Size slider or "Re-arrange grid" later.
