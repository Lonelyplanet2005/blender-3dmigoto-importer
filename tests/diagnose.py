"""Diagnose texture discovery for one INI (mirrors io_import_3dmigoto._run logic)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

addon = harness.load_addon()


def diagnose(ini_path):
    ini_dir = os.path.dirname(ini_path)
    draw_calls, resources = addon.parse_ini_full(ini_path)
    catalog = addon.build_texture_catalog(ini_path, mod_root=addon.detect_mod_root(ini_dir))

    sec_tex = {}
    for dc in draw_calls:
        sec = dc.get('section', '')
        if sec in sec_tex:
            continue
        sec_tex[sec] = addon.choose_section_texture(dc, catalog)

    assign = addon.build_texture_assignment_map(
        ini_path, ini_dir, resources,
        addon.resolve_resources(ini_dir, resources), draw_calls, catalog=catalog)

    return {
        'ini': ini_path,
        'draw_calls': len(draw_calls),
        'catalog': catalog,
        'sec_tex': sec_tex,
        'assign': assign,
    }


def summarize(r):
    c = r['catalog']
    print(f"\n=== {os.path.basename(r['ini'])}  ({os.path.dirname(r['ini'])})")
    print(f"  draw_calls={r['draw_calls']}  ini_files={[os.path.basename(p) for p in c['ini_files']]}")
    print(f"  refs={len(c['resources'])} missing={sum(1 for x in c['resources'] if not x['path'])}")
    print(f"  components={sorted(c['components'].keys())}  hashes={len(c['by_hash'])}")
    bad = [t for t in c['list'] if not t['path'].lower().endswith('.dds')]
    print(f"  list={len(c['list'])}  non-dds-in-list={len(bad)}")
    for t in c['list'][:6]:
        print(f"    [{t['category']}] {os.path.basename(t['path'])}")
    filled = [s for s, t in r['sec_tex'].items() if t]
    print(f"  sections textured: {len(filled)} / {len(r['sec_tex'])}")
    for s, t in list(r['sec_tex'].items())[:6]:
        print(f"    {s} -> {os.path.basename(t) if t else 'NONE'}")
    print(f"  special-assign sections: {len(r['assign'])}")


if __name__ == '__main__':
    for p in sys.argv[1:]:
        summarize(diagnose(p))
