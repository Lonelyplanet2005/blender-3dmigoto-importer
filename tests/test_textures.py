"""Regression checks for texture discovery (fake-bpy harness, no Blender needed)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

addon = harness.load_addon()

MODS = r'C:\Users\14623\Desktop\mod'
FAILED = []


def check(name, cond, detail=''):
    if cond:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        FAILED.append(name)


def basenames(cat):
    return [os.path.basename(t['path']) for t in cat['list']]


def test_classify():
    cases = {
        'normal_D.dds': 'diffuse',
        'burst_N.dds': 'normal',
        'shared_L.dds': 'lightmap',
        'ResourceCustomSharedL': 'lightmap',
        'ResourceCustomNormalD': 'diffuse',
        'CitlaliBodyDiffuse.dds': 'diffuse',
        'CitlaliBodyNormalMap.dds': 'normal',
        'CitlaliBodyLightMap.dds': 'lightmap',
        'SparxieBodyADiffuse.dds': 'diffuse',
        'SparxieBodyA': 'unknown',
        '023ab80.dds': 'unknown',
        'Components-3 t=201c995e.dds': 'unknown',
    }
    for name, want in cases.items():
        got = addon.classify_texture(name)
        check(f'classify {name} -> {want}', got == want, f'got {got}')


def test_denia_interface():
    ini = os.path.join(MODS, r'鸣潮\Denia Bunnygirl 3.5 Fix\Denia interface\mod.ini')
    cat = addon.build_texture_catalog(ini)
    check('denia root climbs to mod folder',
          os.path.basename(cat['mod_root']) == 'Denia Bunnygirl 3.5 Fix', cat['mod_root'])
    check('denia img.ini consulted',
          any(p.lower().endswith('img.ini') for p in cat['ini_files']))
    names = basenames(cat)
    dds = [n for n in names if n.lower().endswith('.dds')]
    # 14 DDS in the whole mod folder + the 2 INI-referenced jpg replacements
    check('denia lists every DDS in the mod folder', len(dds) == 14, len(dds))
    check('denia lists INI-referenced jpg replacements', len(names) == 16, names)
    check('denia has no unreferenced png/jpg',
          not any(n.lower().endswith('.png') for n in names))
    check('denia component 3 mapped',
          bool(cat['components'].get(3)) and 'Components-3' in os.path.basename(cat['components'][3][0]))


def test_denia_liber():
    ini = os.path.join(MODS, r'鸣潮\Denia Bunnygirl 3.5 Fix\Denia liber\mod.ini')
    cat = addon.build_texture_catalog(ini)
    names = basenames(cat)
    check('denia liber sees the shared texture set', len(names) == 16, names)


def test_citlali():
    ini = os.path.join(MODS, r'原神\Citlali Wedding Dress Mod  - Toggle Version\Citlali.ini')
    cat = addon.build_texture_catalog(ini)
    names = basenames(cat)
    check('citlali finds model textures', 'CitlaliBodyDiffuse.dds' in names)
    check('citlali drops res_gui png', not any(n.lower().endswith('.png') for n in names))
    check('citlali list not empty', len(names) > 5, len(names))


def test_sparxie():
    ini = os.path.join(MODS, r'星铁\SparxieCasual2\resources\Sparxie.ini')
    cat = addon.build_texture_catalog(ini)
    check('sparxie root is mod folder',
          os.path.basename(cat['mod_root']) == 'SparxieCasual2', cat['mod_root'])
    check('sparxie nested textures/head found',
          any('textures/head' in t['category'].lower() for t in cat['list']), [t['category'] for t in cat['list']])
    check('sparxie toggles excluded',
          not any('toggle' in t['path'].lower() for t in cat['list']))


def test_danya():
    ini = os.path.join(MODS, r'鸣潮\达尼娅\mod.ini')
    cat = addon.build_texture_catalog(ini)
    dcs, _ = addon.parse_ini_full(ini)
    sec = {}
    for dc in dcs:
        sec.setdefault(dc['section'], addon.choose_section_texture(dc, cat))
    first = sec.get('TextureOverrideUIComponent0')
    check('danya UIComponent0 gets diffuse not lightmap',
          bool(first) and os.path.basename(first).lower() == 'normal_d.dds', first)
    check('danya lists its DDS set',
          sum(1 for p in cat['paths'] if p.lower().endswith('.dds')) >= 40,
          len(cat['paths']))


def test_no_gui_anywhere():
    bad = []
    for game in os.listdir(MODS):
        gdir = os.path.join(MODS, game)
        if not os.path.isdir(gdir):
            continue
        for mod in os.listdir(gdir):
            mdir = os.path.join(gdir, mod)
            if not os.path.isdir(mdir):
                continue
            for root, dirs, files in os.walk(mdir):
                if root.replace(mdir, '').count(os.sep) >= 2:
                    dirs[:] = []
                for f in files:
                    if not f.lower().endswith('.ini'):
                        continue
                    ini = os.path.join(root, f)
                    try:
                        dcs, _ = addon.parse_ini_full(ini)
                        if not dcs:
                            continue
                        cat = addon.build_texture_catalog(ini)
                    except Exception as e:  # noqa: BLE001
                        bad.append((ini, 'exception', str(e)))
                        continue
                    referenced = {os.path.normcase(os.path.abspath(r['path']))
                                  for r in cat['resources'] if r['path']}
                    for t in cat['list']:
                        key = os.path.normcase(os.path.abspath(t['path']))
                        in_tex_dir = any(part in ('textures', 'texture', 'tex')
                                         for part in t['path'].replace('\\', '/').lower().split('/')[:-1])
                        if not t['path'].lower().endswith('.dds') and \
                                key not in referenced and not in_tex_dir:
                            # Non-DDS is only tolerated when the INI references
                            # it, or when it lives inside a Textures folder.
                            bad.append((ini, 'stray non-dds', t['path']))
                        if addon.is_gui_texture(t['path']):
                            bad.append((ini, 'gui', t['path']))
    check('no GUI / unreferenced non-DDS image in any list', not bad, bad[:5])


def test_mod_roots():
    base = os.path.join(MODS, '鸣潮', 'Denia Bunnygirl 3.5 Fix')
    check('liber shares the mod root',
          os.path.normcase(addon.detect_mod_root(os.path.join(base, 'Denia liber'))) ==
          os.path.normcase(base))
    check('interface climbs to shared root',
          os.path.normcase(addon.detect_mod_root(os.path.join(base, 'Denia interface'))) ==
          os.path.normcase(base))

    nahida = os.path.join(MODS, '原神', 'Nahida baby doll witch')
    variant = os.path.join(nahida, 'Nahida baby doll witch ver0')
    check('variant folder stays its own root',
          os.path.normcase(addon.detect_mod_root(variant)) == os.path.normcase(variant))

    sparxie = os.path.join(MODS, '星铁', 'SparxieCasual2')
    check('resources folder climbs to mod root',
          os.path.normcase(addon.detect_mod_root(os.path.join(sparxie, 'resources'))) ==
          os.path.normcase(sparxie))


def test_type_classification():
    cases = {
        'SparxieBodyALightMap.dds': 'lightmap',
        'CitlaliBodyDiffuse.dds': 'diffuse',
        'CitlaliBodyNormalMap.dds': 'normal',
        'normal_D.dds': 'diffuse',
        'burst_N.dds': 'normal',
        'shared_L.dds': 'lightmap',
        'ResourceCustomNormalD': 'diffuse',
        'ResourceCustomSharedL': 'lightmap',
        'SparxieBodyA': None,
        '023ab80.dds': None,
        'Components-3 t=201c995e.dds': None,
    }
    for name, want in cases.items():
        got = addon.type_from_name(name)
        check(f'type name {name} -> {want}', got == want, f'got {got}')

    check('type folder lightmap',
          addon.type_from_folder(r'X:\m\textures\lightmap\Base.dds') == 'lightmap')
    check('type folder head ignored',
          addon.type_from_folder(r'X:\m\textures\head\Base.dds') is None)

    t, src, conf = addon.classify_texture_ex('CitlaliBodyLightMap.dds')
    check('classify ex lightmap', (t, src) == ('lightmap', 'name'), (t, src, conf))
    t, src, conf = addon.classify_texture_ex('hash1234.dds',
                                             r'X:\m\textures\normalmap\hash1234.dds')
    check('classify ex folder fallback', (t, src) == ('normal', 'folder'), (t, src))

    # pixel / header probe on real files
    light = os.path.join(MODS, r'原神\Citlali Wedding Dress Mod  - Toggle Version\CitlaliBodyLightMap.dds')
    normal = os.path.join(MODS, r'原神\Citlali Wedding Dress Mod  - Toggle Version\CitlaliBodyNormalMap.dds')
    if os.path.isfile(light) and os.path.isfile(normal):
        pl = addon.probe_texture_type(light)
        pn = addon.probe_texture_type(normal)
        check('probe lightmap', pl and pl['type'] == 'lightmap', pl)
        check('probe normal', pn and pn['type'] == 'normal', pn)


def test_catalog_types():
    ini = os.path.join(MODS, r'鸣潮\Denia Bunnygirl 3.5 Fix\Denia interface\mod.ini')
    cat = addon.build_texture_catalog(ini)
    check('every listed texture has a type',
          all(t.get('type') for t in cat['list']), [t.get('type') for t in cat['list']])
    counts = cat['type_counts']
    check('denia recognises light maps', counts.get('lightmap', 0) >= 2, counts)
    check('denia recognises diffuse', counts.get('diffuse', 0) >= 8, counts)
    check('type_by_path is populated', len(cat['type_by_path']) == len(cat['list']))

    ini2 = os.path.join(MODS, r'星铁\SparxieCasual2\resources\Sparxie.ini')
    cat2 = addon.build_texture_catalog(ini2)
    check('sparxie light maps from resource names',
          cat2['type_counts'].get('lightmap', 0) == 2, cat2['type_counts'])


def test_section_texture_map():
    def section_map(ini):
        cat = addon.build_texture_catalog(ini)
        dcs, _ = addon.parse_ini_full(ini)
        return addon.build_section_texture_map(dcs, cat), cat

    denia = os.path.join(MODS, r'鸣潮\Denia Bunnygirl 3.5 Fix\Denia interface\mod.ini')
    m, cat = section_map(denia)
    comp3 = m.get('TextureOverrideComponent3', {})
    diffuse = os.path.basename(comp3.get('diffuse', ''))
    check('denia comp3 gets a diffuse, not the light map',
          diffuse and diffuse != 'Components-3 t=201c995e.dds', diffuse)
    check('denia comp3 keeps its light map',
          os.path.basename(comp3.get('lightmap', '')) == 'Components-3 t=201c995e.dds', comp3)
    comp4 = m.get('TextureOverrideComponent4', {})
    check('denia comp4 never uses the flat placeholder as diffuse',
          not comp4.get('diffuse'), comp4)

    sparxie = os.path.join(MODS, r'星铁\SparxieCasual2\resources\Sparxie.ini')
    m, cat = section_map(sparxie)
    head = m.get('TextureOverrideSparxieHeadA', {})
    check('sparxie head uses head texture',
          os.path.basename(head.get('diffuse', '')) == 'Base.dds', head)
    body = m.get('TextureOverrideSparxieBodyB', {})
    check('sparxie body uses body diffuse',
          os.path.basename(body.get('diffuse', '')) == 'SparxieBodyADiffuse.dds', body)
    check('sparxie body light map attached',
          os.path.basename(body.get('lightmap', '')) == 'SparxieBodyALightMap.dds', body)

    citlali = os.path.join(MODS, r'原神\Citlali Wedding Dress Mod  - Toggle Version\Citlali.ini')
    m, cat = section_map(citlali)
    head = m.get('TextureOverrideCitlaliHead', {})
    check('citlali head uses head diffuse',
          os.path.basename(head.get('diffuse', '')) == 'CitlaliHeadDiffuse.dds', head)
    for tex_type, want in (('normal', 'CitlaliHeadNormalMap.dds'),
                           ('lightmap', 'CitlaliHeadLightMap.dds')):
        check(f'citlali head {tex_type}',
              os.path.basename(head.get(tex_type, '')) == want, head)


if __name__ == '__main__':
    test_classify()
    test_type_classification()
    test_catalog_types()
    test_section_texture_map()
    test_denia_interface()
    test_denia_liber()
    test_citlali()
    test_sparxie()
    test_danya()
    test_mod_roots()
    test_no_gui_anywhere()
    print()
    if FAILED:
        print(f'{len(FAILED)} FAILED: {FAILED}')
        sys.exit(1)
    print('all texture tests passed')
