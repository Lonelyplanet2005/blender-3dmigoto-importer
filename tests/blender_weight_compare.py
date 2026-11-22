"""Compare vertex groups / weights across games."""
import addon_utils
import bpy

addon_utils.enable('io_import_3dmigoto', default_set=False, handle_error=False)

CASES = [
    ('WW_Danya', r'C:\Users\14623\Desktop\mod\鸣潮\达尼娅\mod.ini'),
    ('WW_Anke', r'C:\Users\14623\Desktop\mod\鸣潮\韩网作者-安可-粉色泳衣\1\mod.ini'),
    ('WW_Denia', r'C:\Users\14623\Desktop\mod\鸣潮\Denia Bunnygirl 3.5 Fix\Deniafield\mod.ini'),
    ('EF_Zhuang', r'C:\Users\14623\Desktop\mod\终末地\Zhuangfangyi Summer Collection 1.1\zhuangfangyi.ini'),
    ('EF_Arcane', r'C:\Users\14623\Desktop\mod\终末地\ArcaneThiccModv2\ArcaneThiccMod\mod.ini'),
    ('SR_Sparxie', r'C:\Users\14623\Desktop\mod\星铁\SparxieCasual2\resources\Sparxie.ini'),
    ('GI_Citlali', r'C:\Users\14623\Desktop\mod\原神\Citlali Wedding Dress Mod  - Toggle Version\Citlali.ini'),
]

for label, ini in CASES:
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    for coll in list(bpy.data.collections):
        bpy.data.collections.remove(coll)
    try:
        bpy.ops.import_scene.migoto_model(filepath=ini)
    except Exception as exc:  # noqa: BLE001
        print('FAIL', label, exc)
        continue
    meshes = [o for o in bpy.data.objects if o.type == 'MESH' and o.vertex_groups]
    names = set()
    maxg = 0
    infl = {}
    for o in meshes:
        gnames = {g.name for g in o.vertex_groups}
        names.update(gnames)
        maxg = max(maxg, len(o.vertex_groups))
        for v in o.data.vertices:
            n = len([g for g in v.groups if g.weight > 0.001])
            infl[n] = infl.get(n, 0) + 1
    nums = []
    for n in names:
        if n.startswith('Bone_'):
            try:
                nums.append(int(n.split('_')[1]))
            except ValueError:
                pass
    print('%-11s meshes=%2d groups=%3d max_per_mesh=%2d idx[%s..%s] infl=%s' % (
        label, len(meshes), len(names), maxg,
        min(nums) if nums else '-', max(nums) if nums else '-',
        dict(sorted(infl.items())[:5])))
