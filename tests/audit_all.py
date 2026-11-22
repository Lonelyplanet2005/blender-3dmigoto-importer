"""Audit every mod folder: texture list quality per INI."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

addon = harness.load_addon()

MODS = r'C:\Users\14623\Desktop\mod'


def inis_for(mod_dir):
    out = []
    for root, dirs, files in os.walk(mod_dir):
        depth = root.replace(mod_dir, '').count(os.sep)
        if depth >= 2:
            dirs[:] = []
        for f in files:
            if f.lower().endswith('.ini'):
                out.append(os.path.join(root, f))
    return out


def main():
    rows = []
    for game in sorted(os.listdir(MODS)):
        gdir = os.path.join(MODS, game)
        if not os.path.isdir(gdir):
            continue
        for mod in sorted(os.listdir(gdir)):
            mdir = os.path.join(gdir, mod)
            if not os.path.isdir(mdir):
                continue
            for ini in inis_for(mdir):
                try:
                    dcs, resources = addon.parse_ini_full(ini)
                    if not dcs:
                        continue
                    cat = addon.build_texture_catalog(ini)
                except Exception as e:
                    rows.append((game, mod, ini, 'ERROR', str(e)[:60]))
                    continue
                listed = cat['list']
                non_dds = [t for t in listed if not t['path'].lower().endswith('.dds')]
                gui = [t for t in listed if addon.is_gui_texture(t['path'])]
                sec_map = addon.build_section_texture_map(dcs, cat)
                textured = sum(1 for dc in dcs
                               if (sec_map.get(dc.get('section')) or {}).get('diffuse'))
                missing = [r for r in cat['resources'] if not r['path']]
                rows.append((game, mod, os.path.relpath(ini, mdir), len(listed),
                             len(non_dds), len(gui), f'{textured}/{len(dcs)}',
                             len(cat['resources']), len(missing)))

    print(f"{'game':6} {'mod':42} {'ini':26} {'list':>5} {'nonDDS':>6} {'gui':>4} {'textured':>9} {'refs':>5} {'miss':>4}")
    for r in rows:
        if r[3] == 'ERROR':
            print('ERROR', r)
            continue
        print(f'{r[0]:6} {r[1][:42]:42} {r[2][:26]:26} {r[3]:>5} {r[4]:>6} {r[5]:>4} {r[6]:>9} {r[7]:>5} {r[8]:>4}')


if __name__ == '__main__':
    main()
