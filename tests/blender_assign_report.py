"""Report what textures each material gets after a default import."""
import os
import sys

import addon_utils
import bpy

addon_utils.enable('io_import_3dmigoto', default_set=False, handle_error=False)

MODS = r'C:\Users\14623\Desktop\mod'
CASES = [
    ('Denia interface', os.path.join(MODS, '鸣潮', 'Denia Bunnygirl 3.5 Fix', 'Denia interface', 'mod.ini')),
    ('Sparxie', os.path.join(MODS, '星铁', 'SparxieCasual2', 'resources', 'Sparxie.ini')),
    ('Citlali', os.path.join(MODS, '原神', 'Citlali Wedding Dress Mod  - Toggle Version', 'Citlali.ini')),
    ('Danya', os.path.join(MODS, '鸣潮', '达尼娅', 'mod.ini')),
    ('Phoebe', os.path.join(MODS, '鸣潮', 'Phoebe - Magical Girl v1.1', 'mod-自动生成.ini')),
    ('Aria', os.path.join(MODS, '绝区零', 'AriaSukumizu', 'resources', 'Aria.ini')),
]

for label, ini in CASES:
    print('\n' + '=' * 78)
    print('CASE', label)
    if not os.path.isfile(ini):
        print('  missing', ini)
        continue
    try:
        bpy.ops.import_scene.migoto_model(filepath=ini)
    except Exception as exc:  # noqa: BLE001
        print('  IMPORT FAILED', exc)
        continue
    seen = set()
    for obj in sorted(bpy.data.objects, key=lambda o: o.name):
        if obj.type != 'MESH' or not obj.active_material:
            continue
        mat = obj.active_material
        if mat.name in seen:
            continue
        seen.add(mat.name)
        imgs = []
        for n in mat.node_tree.nodes:
            if n.type == 'TEX_IMAGE':
                label_ = n.label or ''
                f = os.path.basename(bpy.path.abspath(n.image.filepath)) if n.image else '(none)'
                imgs.append(f'{label_}={f}')
        print(f'  {obj.get("migoto_section") or obj.name:34} | {mat.name[-40:]:40} | ' +
              ('; '.join(imgs) if imgs else 'NO TEXTURE'))
