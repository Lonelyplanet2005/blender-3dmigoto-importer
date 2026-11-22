"""Headless Blender smoke test: import real mods and report textures.

Run:  blender.exe -b --factory-startup -P tests/blender_smoke.py
"""
import os
import sys

import addon_utils
import bpy

addon_utils.enable('io_import_3dmigoto', default_set=False, handle_error=False)

MODS = r'C:\Users\14623\Desktop\mod'
CASES = [
    os.path.join(MODS, '鸣潮', 'Denia Bunnygirl 3.5 Fix', 'Denia interface', 'mod.ini'),
    os.path.join(MODS, '星铁', 'SparxieCasual2', 'resources', 'Sparxie.ini'),
    os.path.join(MODS, '原神', 'Citlali Wedding Dress Mod  - Toggle Version', 'Citlali.ini'),
    os.path.join(MODS, '鸣潮', '达尼娅', 'mod.ini'),
]

failures = []

for ini in CASES:
    print('\n' + '=' * 70)
    print('IMPORT', ini)
    before = set(bpy.data.collections.keys())
    try:
        result = bpy.ops.import_scene.migoto_model(filepath=ini)
    except Exception as exc:  # noqa: BLE001
        failures.append((ini, 'exception', repr(exc)))
        print('IMPORT FAILED:', exc)
        continue

    new_cols = [c for c in bpy.data.collections if c.name not in before]
    print('RESULT', result, 'collections', [c.name for c in new_cols])
    for coll in new_cols:
        objs = list(coll.objects)
        print(f'  collection {coll.name}: {len(objs)} objects, '
              f'tex list {len(str(coll.get("migoto_tex_files", "")).splitlines())}')
        if not objs:
            failures.append((ini, 'no objects', coll.name))
        textured = 0
        for obj in objs:
            mat = obj.active_material
            if not mat or not mat.use_nodes:
                continue
            imgs = [n.image.name for n in mat.node_tree.nodes
                    if n.type == 'TEX_IMAGE' and n.image]
            if imgs:
                textured += 1
        print(f'  objects with texture: {textured}/{len(objs)}')
        if objs and textured == 0:
            failures.append((ini, 'no textured objects', coll.name))
        for obj in objs[:3]:
            print('   -', obj.name, obj.get('migoto_section'),
                  os.path.basename(obj.get('migoto_default_tex', '') or ''))

# object-level property round-trip used by Auto Fill
print('\n' + '-' * 70)
meshes = [o for o in bpy.data.objects if o.type == 'MESH']
print('total mesh objects', len(meshes),
      'with section prop', sum(1 for o in meshes if o.get('migoto_section')))

# --- Load Textures operator -------------------------------------------------
print('\n' + '-' * 70)
sparxie_obj = next((o for o in bpy.data.objects
                    if o.type == 'MESH' and o.get('migoto_section') and
                    o.users_collection and 'migoto_ini_dir' in o.users_collection[0]), None)
if sparxie_obj:
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    sparxie_obj.select_set(True)
    bpy.context.view_layer.objects.active = sparxie_obj
    try:
        res = bpy.ops.migoto.load_textures()
        tex_items = list(bpy.context.scene.migoto_textures)
        counts = {}
        for it in tex_items:
            counts[it.tex_type] = counts.get(it.tex_type, 0) + 1
        print('LOAD_TEXTURES', res, 'items', len(tex_items), 'types', counts,
              'categories', sorted({i.category for i in tex_items}))
        if not tex_items:
            failures.append(('load_textures', 'empty list', sparxie_obj.name))
        if any(not i.filepath.lower().endswith('.dds') and
               not i.filepath.lower().endswith(('.jpg', '.png')) for i in tex_items):
            failures.append(('load_textures', 'odd file', sparxie_obj.name))
        if any(not i.tex_type for i in tex_items):
            failures.append(('load_textures', 'untyped item', sparxie_obj.name))
        state = bpy.context.scene.migoto_tex_state
        print('TYPE_FILTER', state.type_filter)
        state.type_filter = 'lightmap'
        print('TYPE_FILTER set to', state.type_filter)
        state.type_filter = 'all'
    except Exception as exc:  # noqa: BLE001
        failures.append(('load_textures', 'exception', repr(exc)))
        print('LOAD_TEXTURES FAILED', exc)

    # --- Auto Fill Textures -------------------------------------------------
    mat = sparxie_obj.active_material
    if mat and mat.use_nodes:
        removed = 0
        for node in list(mat.node_tree.nodes):
            if node.type == 'TEX_IMAGE':
                node.image = None
                removed += 1
        try:
            res = bpy.ops.migoto.auto_fill_textures()
            imgs = [n.image for n in mat.node_tree.nodes
                    if n.type == 'TEX_IMAGE' and n.image]
            print('AUTO_FILL', res, 'cleared', removed, 'restored', len(imgs),
                  os.path.basename(bpy.path.abspath(imgs[0].filepath)) if imgs else None)
            if not imgs:
                failures.append(('auto_fill', 'no image restored', sparxie_obj.name))
        except Exception as exc:  # noqa: BLE001
            failures.append(('auto_fill', 'exception', repr(exc)))
            print('AUTO_FILL FAILED', exc)

# --- Registered UI / operators ---------------------------------------------
expected_types = ['MIGOTO_PT_panel', 'MIGOTO_PT_texture_manager', 'MIGOTO_UL_texture_list',
                  'MIGOTO_OT_load_textures', 'MIGOTO_OT_auto_fill_textures']
missing = [n for n in expected_types if not hasattr(bpy.types, n)]
print('REGISTERED_TYPES missing:', missing)
if missing:
    failures.append(('register', 'missing types', missing))

print('\nSMOKE RESULT:', 'FAIL' if failures else 'OK')
for f in failures:
    print('  FAIL', f)
sys.exit(1 if failures else 0)
