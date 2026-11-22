"""Headless test: load standard MMD skeleton + click-bind a vertex group."""
import os

import addon_utils
import bpy

addon_utils.enable('io_import_3dmigoto', default_set=False, handle_error=False)

PMX = r'E:\素材\MMD\mmd骨架\标准骨架pmx\标准骨架.pmx'
INI = r'C:\Users\14623\Desktop\mod\星铁\SparxieCasual2\resources\Sparxie.ini'

fail = []

bpy.ops.import_scene.migoto_model(filepath=INI)
meshes = [o for o in bpy.data.objects if o.type == 'MESH' and o.vertex_groups]
if not meshes:
    fail.append('no imported mesh with vertex groups')
    print('FAIL', fail[-1])
else:
    body = max(meshes, key=lambda o: len(o.data.vertices))
    print('MESH', body.name, 'verts', len(body.data.vertices), 'groups', len(body.vertex_groups))
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    body.select_set(True)
    bpy.context.view_layer.objects.active = body

    # skeleton from PMX (the authoritative MMD skeleton)
    res = bpy.ops.migoto.load_skeleton_file(filepath=PMX, fit_to_mesh=True)
    arm = next((o for o in bpy.data.objects
                if o.type == 'ARMATURE' and o.name.startswith('MMD')), None)
    print('SKELETON', res, arm.name if arm else None,
          len(arm.data.bones) if arm else 0,
          'loc', tuple(round(v, 3) for v in arm.location) if arm else None)
    if not arm or len(arm.data.bones) < 80:
        fail.append('skeleton not created')

    import io_import_3dmigoto as addon
    pmx_bones = addon.parse_pmx_bones(PMX)
    print('PMX_BONES', len(pmx_bones))

    # mesh size vs skeleton size
    zs = [b.head_local.z for b in arm.data.bones] + [b.tail_local.z for b in arm.data.bones]
    ys = [b.head_local.y for b in arm.data.bones] + [b.tail_local.y for b in arm.data.bones]
    print('SKELETON up range Y %.3f..%.3f  Z %.3f..%.3f' % (min(ys), max(ys), min(zs), max(zs)))

    # bind a vertex group to 上半身
    arm.data.bones.active = arm.data.bones.get('上半身')
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    body.select_set(True)
    arm.select_set(True)
    bpy.context.view_layer.objects.active = arm

    group = body.vertex_groups[0].name
    before = len(body.vertex_groups)
    res = bpy.ops.migoto.bind_group_to_bone(group_name=group)
    after = len(body.vertex_groups)
    print('BIND', res, group, '->', '上半身', 'groups', before, '->', after)
    if body.vertex_groups.get('上半身') is None:
        fail.append('bind did not create 上半身 group')
    if len(body.vertex_groups) != before:
        print('NOTE group count changed (merge into existing?)')
    mods = [m for m in body.modifiers if m.type == 'ARMATURE']
    print('MODIFIERS', [(m.name, m.object.name if m.object else None) for m in mods])
    print('MAP', body.get('migoto_bone_map'))
    if not mods:
        fail.append('no armature modifier')

print('\nRESULT:', 'FAIL' if fail else 'OK')
for f in fail:
    print(' FAIL', f)
