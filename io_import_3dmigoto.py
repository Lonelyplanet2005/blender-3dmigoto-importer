"""
3Dmigoto/XXMI Model Importer for Blender v3.30.2
=================================================
Import game mod models (.ini + .buf + .ib + .dds) into Blender.

Usage:
  Blender → Edit → Preferences → Add-ons → Install → Select this file
  Then: File → Import → 3Dmigoto Model (.ini)
"""

bl_info = {
    "name": "3Dmigoto/XXMI Model Importer",
    "author": "Lonelyplanet_",
    "version": (3, 30, 2),
    "blender": (3, 0, 0),
    "location": "File > Import > 3Dmigoto Model (.ini)",
    "description": "Import 3Dmigoto/XXMI game mod models (Genshin/StarRail/ZZZ/WutheringWaves/Endfield)",
    "doc_url": "https://github.com/Lonelyplanet2005/blender-3dmigoto-importer",
    "tracker_url": "https://github.com/Lonelyplanet2005/blender-3dmigoto-importer/issues",
    "category": "Import-Export",
}

import bpy
import bpy.utils.previews
import bmesh
import struct
import os
import math
import json
import re
from bpy_extras.io_utils import ImportHelper
from bpy.props import StringProperty, BoolProperty

# Module-level preview storage
_preview_collections = {}


# ============================================================
# Binary Readers
# ============================================================

def read_positions(filepath, stride=40, mirror_x=False, mirror_y=False, mirror_z=False, rot_x=0, rot_y=0, rot_z=0, scale=1.0):
    """Read XYZ positions with optional rotation and mirror. Uses NumPy for speed."""
    import math
    import numpy as np
    with open(filepath, 'rb') as f:
        data = f.read()
    n = len(data) // stride
    floats_per_vert = stride // 4

    # Parse all vertices at once, extract XYZ columns
    all_data = np.frombuffer(data, dtype=np.float32).reshape(n, floats_per_vert)
    positions = all_data[:, :3].copy()  # shape (n, 3)

    # Apply mirror
    mirror = np.array([
        -1.0 if mirror_x else 1.0,
        -1.0 if mirror_y else 1.0,
        -1.0 if mirror_z else 1.0
    ], dtype=np.float32)
    positions *= mirror

    # Apply scale
    if scale != 1.0:
        positions *= np.float32(scale)

    # Apply rotation if needed (Euler XYZ: R = Rz @ Ry @ Rx)
    if rot_x != 0 or rot_y != 0 or rot_z != 0:
        cx, sx = math.cos(rot_x), math.sin(rot_x)
        cy, sy = math.cos(rot_y), math.sin(rot_y)
        cz, sz = math.cos(rot_z), math.sin(rot_z)
        rot = np.array([
            [cz*cy, cz*sy*sx - sz*cx, cz*sy*cx + sz*sx],
            [sz*cy, sz*sy*sx + cz*cx, sz*sy*cx - cz*sx],
            [-sy,   cy*sx,            cy*cx]
        ], dtype=np.float32)
        positions = positions @ rot.T

    return [tuple(v) for v in positions]



def read_uvs(filepath, stride, hf_offset=None, uv_format="auto",
             positions=None, indices=None, allow_tiled=False):
    """Read UVs. Auto-detect format (half-float / uint16 UNORM / float32) and
    offset per buffer; the mesh (positions + indices) is used to verify which
    candidate keeps a consistent texel density."""
    with open(filepath, 'rb') as f:
        data = f.read()
    n = len(data) // stride

    if hf_offset is not None:
        return [(u, 1.0 - v) for u, v in (struct.unpack_from('<ee', data, i * stride + hf_offset) for i in range(n))]

    # Manual format selection
    if uv_format != 'auto':
        fmt_map = {'hf0': ('hf',0), 'hf4': ('hf',4), 'u16_0': ('u16',0), 'u16_2': ('u16',2), 'u16_4': ('u16',4), 'u16_12': ('u16',12), 'f32_4': ('f32',4), 'f32_0': ('f32',0)}
        # Endfield split UV: U@0, V@4 (non-contiguous uint16)
        if uv_format == 'u16_split':
            print(f"  [Migoto] UV: manual format=u16_split (U@0, V@4)")
            out = []
            for i in range(n):
                try:
                    u = struct.unpack_from('<H', data, i * stride)[0] / 65535.0
                    v = struct.unpack_from('<H', data, i * stride + 4)[0] / 65535.0
                    out.append((u, 1.0 - v))
                except Exception:
                    out.append((0.0, 0.0))
            return out
        # Endfield VB2 UV: U@0, V@2 (uint16, skip first 9 degenerate vertices)
        if uv_format == 'ef_vb2':
            print(f"  [Migoto] UV: manual format=ef_vb2 (U@0, V@2, skip 9)")
            out = []
            for i in range(n):
                try:
                    if i < 9:
                        out.append((0.0, 0.0))
                    else:
                        u = struct.unpack_from('<H', data, i * stride)[0] / 65535.0
                        v = struct.unpack_from('<H', data, i * stride + 2)[0] / 65535.0
                        out.append((u, 1.0 - v))
                except Exception:
                    out.append((0.0, 0.0))
            return out
        if uv_format in fmt_map:
            fmt, off = fmt_map[uv_format]
            print(f"  [Migoto] UV: manual format={fmt}, offset={off}")
            out = []
            for i in range(n):
                try:
                    if off + 4 > stride:
                        out.append((0.0, 0.0))
                        continue
                    if fmt == 'hf':
                        u, v = struct.unpack_from('<ee', data, i * stride + off)
                    elif fmt == 'u16':
                        u16, v16 = struct.unpack_from('<HH', data, i * stride + off)
                        u, v = u16 / 65535.0, v16 / 65535.0
                    else:
                        u, v = struct.unpack_from('<2f', data, i * stride + off)
                    out.append((u, 1.0 - v))
                except Exception:
                    out.append((0.0, 0.0))
            return out

    # ------------------------------------------------------------
    # Auto-detect
    # ------------------------------------------------------------
    # Mods mix encodings (Sparxie: Body = float32 @4, Hair/Head = half @4), so
    # every texture-buffer is decided on its own. Candidates are first filtered
    # by validity and UV spread, then ranked by how well the resulting UV
    # triangles match the 3D triangle areas (texel density must stay constant);
    # without mesh data we fall back to spatial coherence.
    import math
    zero_len = 0
    for i in range(min(200, n)):
        for j in range(stride // 4):
            try:
                if struct.unpack_from('<f', data, i * stride + j * 4)[0] != 0.0:
                    break
            except Exception:
                break
        else:
            zero_len += 1
    if n >= 10 and zero_len >= min(200, n) * 0.95:
        # Buffer is untouched padding (Endfield LOD/unused streams): no UVs.
        print(f"  [Migoto] UV: stride={stride} buffer is all zeros, skipped")
        return []

    candidates = []
    for offset in range(0, stride - 3, 4):
        candidates.append(('hf', offset))
    for offset in range(0, min(stride, 16), 2):
        candidates.append(('u16', offset))
    for offset in range(0, stride - 7, 4):
        candidates.append(('f32', offset))
    # Non-contiguous UVs (U at one short, V two shorts later). Some Star Rail
    # mods are built this way, so every stride gets a chance, not just 12.
    for off in range(0, stride - 5, 2):
        candidates.append(('u16_split', off))

    def _read_pair(fmt, off, i):
        if fmt == 'hf':
            return struct.unpack_from('<ee', data, i * stride + off)
        if fmt == 'u16':
            u16, v16 = struct.unpack_from('<HH', data, i * stride + off)
            return u16 / 65535.0, v16 / 65535.0
        if fmt == 'u16_split':
            u = struct.unpack_from('<H', data, i * stride + off)[0] / 65535.0
            v = struct.unpack_from('<H', data, i * stride + off + 4)[0] / 65535.0
            return u, v
        return struct.unpack_from('<2f', data, i * stride + off)

    sample = min(4000, n)
    stats = []
    for fmt, off in candidates:
        if off + (8 if fmt == 'f32' else 4) > stride:
            continue
        valid = 0
        u_min = v_min = 2.0
        u_max = v_max = -1.0
        u_sum = v_sum = 0.0
        u2_sum = v2_sum = 0.0
        dist = 0.0
        cnt = 0
        prev = None
        for i in range(sample):
            try:
                u, v = _read_pair(fmt, off, i)
            except Exception:
                prev = None
                continue
            if not (math.isfinite(u) and math.isfinite(v)):
                prev = None
                continue
            if allow_tiled:
                in_range = -4.0 <= u <= 4.0 and -4.0 <= v <= 4.0
            else:
                in_range = 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0
            if in_range:
                valid += 1
                u_sum += u
                v_sum += v
                u2_sum += u * u
                v2_sum += v * v
                u_min = min(u_min, u); u_max = max(u_max, u)
                v_min = min(v_min, v); v_max = max(v_max, v)
                if prev is not None:
                    dist += abs(u - prev[0]) + abs(v - prev[1])
                    cnt += 1
                prev = (u, v)
            else:
                prev = None
        u_std = math.sqrt(max(u2_sum / valid - (u_sum / valid) ** 2, 0.0)) if valid else 0.0
        v_std = math.sqrt(max(v2_sum / valid - (v_sum / valid) ** 2, 0.0)) if valid else 0.0
        stats.append({'fmt': fmt, 'off': off, 'valid': valid,
                      'span': min(u_max - u_min, v_max - v_min) if valid else 0.0,
                      'span_u': (u_max - u_min) if valid else 0.0,
                      'span_v': (v_max - v_min) if valid else 0.0,
                      'std_u': u_std, 'std_v': v_std,
                      'coh': dist / cnt if cnt else 9.0})

    def _eligible(s):
        # A real UV set spreads over both axes. A candidate whose U (or V)
        # collapses into a narrow slot is reading two different fields, and
        # one with almost no standard deviation is a constant slot.
        if (s['valid'] < sample * 0.8 or s['span'] < 0.02 or
                s.get('span_u', 0.0) < 0.05 or s.get('span_v', 0.0) < 0.05):
            return False
        # Split encodings read U at one slot and V another, so one of the two
        # spreads can be tiny; they are still valid if it stays > 1%.
        if s['fmt'] == 'u16_split':
            return s.get('span_u', 0.0) >= 0.01 and s.get('span_v', 0.0) >= 0.01
        return s.get('std_u', 0.0) >= 0.02 and s.get('std_v', 0.0) >= 0.02
    def _fit_score(fmt, off, samples):
        """How well a candidate explains the mesh: corr * min(1, 1/slope)."""
        xs = [s[0] for s in samples]
        ys = [s[1] for s in samples]
        m = len(xs)
        mx = sum(xs) / m
        my = sum(ys) / m
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        if sxx <= 0 or syy <= 0:
            return None
        corr = sxy / math.sqrt(sxx * syy)
        slope = sxy / sxx
        if slope <= 0:
            return 0.0
        return round(corr * min(1.0, 1.0 / slope), 4)

    def _samples_for(fmt, off, indices_seq, max_tris=1500):
        samples = []
        limited = list(indices_seq[:max_tris * 3])
        seq_n = len(limited)
        pos_len = len(positions)
        for k in range(seq_n // 3):
            a, b, c = limited[3 * k], limited[3 * k + 1], limited[3 * k + 2]
            if max(a, b, c) >= n or max(a, b, c) >= pos_len:
                continue
            try:
                u1, v1 = _read_pair(fmt, off, a)
                u2, v2 = _read_pair(fmt, off, b)
                u3, v3 = _read_pair(fmt, off, c)
            except Exception:
                continue
            ax, ay, az = positions[a]
            bx, by, bz = positions[b]
            cx, cy, cz = positions[c]
            ux, uy, uz = bx - ax, by - ay, bz - az
            vx, vy, vz = cx - ax, cy - ay, cz - az
            area3 = 0.5 * math.sqrt((uy * vz - uz * vy) ** 2 +
                                    (uz * vx - ux * vz) ** 2 +
                                    (ux * vy - uy * vx) ** 2)
            area2 = 0.5 * abs((u2 - u1) * (v3 - v1) - (u3 - u1) * (v2 - v1))
            if area3 > 1e-12 and area2 > 1e-12 and math.isfinite(area2):
                samples.append((math.log(area3), math.log(area2)))
        return samples if len(samples) >= 50 else None

    def _area_correlation(fmt, off, max_tris=4000):
        if not positions or not indices:
            return None
        samples = _samples_for(fmt, off, indices, max_tris)
        return _fit_score(fmt, off, samples) if samples else None

    eligible = [s for s in stats if _eligible(s)]
    best = None
    if eligible and positions and indices:
        # Two rulers: the caller's index buffer, plus the buffer's own vertex
        # order (works even when the IB belongs to another mesh, which is
        # common in mods with per-toggle draw ranges). The highest score wins.
        sequential = list(range(0, min(n, 6000)))
        for s in eligible:
            candidates_fit = []
            ib_samples = _samples_for(s['fmt'], s['off'], indices)
            if ib_samples:
                candidates_fit.append(_fit_score(s['fmt'], s['off'], ib_samples))
            seq_samples = _samples_for(s['fmt'], s['off'], sequential)
            if seq_samples:
                seq_fit = _fit_score(s['fmt'], s['off'], seq_samples)
                # Only trust the vertex-order ruler when it has enough real
                # triangles (a handful of samples explains nothing).
                if seq_fit is not None and len(seq_samples) >= 500:
                    candidates_fit.append(seq_fit)
            candidates_fit = [c for c in candidates_fit if c is not None]
            if candidates_fit:
                s['corr'] = max(candidates_fit)
        scored = [s for s in eligible if s.get('corr') is not None]
        if scored:
            best_corr = max(s['corr'] for s in scored)
            if best_corr >= 0.25:
                # Several formats can explain a buffer (UV0 vs UV1 at another
                # offset); prefer UV0 (lowest offset) and float encodings.
                close = [s for s in scored if s['corr'] >= best_corr - 0.06]
                close.sort(key=lambda s: (s['off'],
                                          0 if s['fmt'] in ('hf', 'f32') else 1))
                best = close[0]
        if best is None:
            # Weak but consistent slope: still usable when nothing better.
            spread_scored = sorted(
                [s for s in scored if s.get('corr', 0) > 0.1],
                key=lambda s: (s['off'],
                               0 if s['fmt'] in ('hf', 'f32') else 1))
            if spread_scored:
                best = spread_scored[0]
        if best is None:
            # Worst case: pick the most spread-out candidate instead of a
            # slot that is really a constant attribute.
            spread = sorted(eligible,
                            key=lambda s: -(s.get('std_u', 0) * s.get('std_v', 0)))
            if spread:
                best = spread[0]
    if best is not None and best.get('std_u', 1.0) < 0.02:
        best = None  # "UV" collapsed into a vertical line: wrong field
    if best is None:
        pool = eligible or stats
        if not pool:
            pool = [{'fmt': 'hf', 'off': 0, 'valid': 0, 'span': 0.0, 'coh': 9.0,
                     'std_u': 1.0}]
        pool = sorted(pool, key=lambda s: s['coh'])
        best = pool[0]
        # Prefer contiguous encodings (the common case) over the split one
        tied = [s for s in pool if s['coh'] <= best['coh'] * 1.05]
        normal = [s for s in tied if s['fmt'] != 'u16_split']
        if normal:
            best = normal[0]
    best_fmt, best_off = best['fmt'], best['off']
    if best.get('corr') is not None:
        print(f"  [Migoto] UV: stride={stride}, format={best_fmt}, offset={best_off} "
              f"(area-corr={best['corr']:.2f}, {best['valid']}/{sample} valid)")
    else:
        print(f"  [Migoto] UV: stride={stride}, format={best_fmt}, offset={best_off} "
              f"({best['valid']}/{sample} valid)")

    out = []
    zero_or_nan = 0
    for i in range(n):
        try:
            u, v = _read_pair(best_fmt, best_off, i)
        except Exception:
            u, v = 0.0, 0.0
        if not (math.isfinite(u) and math.isfinite(v)):
            u, v = 0.0, 0.0
        if abs(u) < 1e-6 and abs(v) < 1e-6:
            zero_or_nan += 1
        out.append((u, 1.0 - v))
    if n and zero_or_nan / n > 0.9:
        print(f"  [Migoto] UV: chosen slot is empty ({zero_or_nan}/{n} zeros), no UVs")
        return []
    return out


def read_indices(filepath, format=''):
    """Read index buffer. Supports R16_UINT (2-byte) and R32_UINT (4-byte) indices."""
    with open(filepath, 'rb') as f:
        data = f.read()
    fmt_lower = format.lower()
    if 'r16' in fmt_lower:
        return list(struct.unpack(f'<{len(data)//2}H', data))
    elif 'r32' in fmt_lower:
        return list(struct.unpack(f'<{len(data)//4}I', data))
    else:
        if len(data) % 4 != 0:
            return list(struct.unpack(f'<{len(data)//2}H', data))
        indices32 = list(struct.unpack(f'<{len(data)//4}I', data))
        if len(indices32) > 0 and max(indices32) > 10000000:
            return list(struct.unpack(f'<{len(data)//2}H', data))
        return indices32


def _find_ef_blend_resource(ib_name, resolved):
    """Endfield: the component's dedicated "*-Blend.buf" resource."""
    def norm(text):
        t = (text or '').lower().replace('resource', '').replace('_', '')
        for suffix in ('aib', 'bib', 'index', 'ib', 'cs', 'position', 'texcoord', 'blend'):
            if t.endswith(suffix) and len(t) > len(suffix):
                t = t[:-len(suffix)]
                break
        return t

    want = norm(ib_name)
    if not want:
        return None
    best = None
    for rname in resolved:
        low = rname.lower()
        if 'blend' not in low or 'remap' in low:
            continue
        if norm(rname) == want:
            return rname
        if best is None:
            best = rname
    return best


class _WeightNormalizer:
    """Turns raw blend bytes into (bone, weight) lists for one component.

    Endfield stores 2-4 uint16 weights that sum to 65535 followed by uint16
    bone indices (local ids inside the component's merged-skeleton range),
    or a single uint16 bone index when the vertex is rigidly bound.
    """

    def __init__(self, vertex_groups=4):
        self.count = max(2, min(4, vertex_groups))

    def parse(self, bone_vals, weight_vals=None):
        if weight_vals is None:
            # rigid binding: the first valid index is the bone
            for b in bone_vals[:self.count]:
                if 0 <= b < 4096:
                    return [(b, 1.0)]
            return []
        # Pair each bone with its ORIGINAL weight slot.  Deleting zero
        # indices before pairing (as the old code did) shifted every weight
        # after a zero slot onto the wrong bone.  Bone 0 is the root bone.
        pairs = []
        for i, b in enumerate(bone_vals[:self.count]):
            if b < 0 or b >= 4096:
                continue
            raw = weight_vals[i] if i < len(weight_vals) else 0
            if raw > 0:
                pairs.append((b, raw))
        if not pairs:
            for b in bone_vals[:self.count]:
                if 0 <= b < 4096:
                    return [(b, 1.0)]
            return []
        total = sum(w for _, w in pairs)
        return [(b, w / total) for b, w in pairs]


def read_ww_blend_weights(filepath, stride=16):
    """Wuthering Waves R8_UINT blend buffer.

    stride 8 / 16: first half = uint8 bone indices, second half = uint8
    weights (0-255).  Bone 0 is the root bone and is valid.
    """
    if not filepath or not os.path.exists(filepath):
        return []
    with open(filepath, 'rb') as f:
        data = f.read()
    if stride < 2:
        return []
    n = len(data) // stride
    half = stride // 2
    out = []
    for i in range(n):
        off = i * stride
        pairs = []
        for j in range(half):
            b = data[off + j]
            w = data[off + half + j] / 255.0
            if w > 0.001:
                pairs.append((b, w))
        total = sum(w for _, w in pairs)
        if total > 0:
            pairs = [(b, w / total) for b, w in pairs]
        out.append(pairs)
    return out


def read_ef_blend_weights(filepath, stride, byte_offset=0, vertex_groups=4):
    """Endfield blend buffer.

    Layouts handled:
      * 16-byte record: weights u16 x3 + pad, bone u16 x4 at +8
      * 16-byte record: weights u16 x1, bone u16 x2 at +4
      * 8-byte record:  weights u16 x1..2 and bone u16 x1..2 (small parts)
    Bones are local ids; callers add the component's vertex-group offset.
    Returns [(bone, weight), ...] per vertex, weights normalised to 1.
    """
    if not filepath or not os.path.exists(filepath):
        return []
    with open(filepath, 'rb') as f:
        data = f.read()
    n = len(data) // stride
    if n == 0:
        return []
    norm = _WeightNormalizer(vertex_groups)

    def u16(pos):
        return struct.unpack_from('<H', data, pos)[0]

    def _bone_at(base, offset, k):
        pos = base + offset + k * 2
        return u16(pos) if pos + 2 <= len(data) else 0

    def _weights_at(base, offset, k):
        pos = base + offset + k * 2
        return u16(pos) if pos + 2 <= len(data) else 0

    result = []
    if stride >= 16:
        # 4-influence form: weights at +0 (sum 65535), bones at +8
        result = []
        for i in range(n):
            base = i * stride + byte_offset
            if base + 16 > len(data):
                result.append([])
                continue
            bvals = [_bone_at(base, 8, k) for k in range(4)]
            wvals = [_weights_at(base, 0, k) for k in range(4)]
            result.append(norm.parse(bvals, wvals))
        nonempty = sum(1 for v in result if v)
        if nonempty >= n * 0.05:
            print(f"  [Migoto] Blend EF: stride={stride}, 4 influences "
                  f"(weights@0, bones@8), {nonempty}/{n} weighted")
            return result

        # rigid/2-influence form: weight at +4 (0..1024), bones at +4/+6
        result = []
        for i in range(n):
            base = i * stride + byte_offset
            bvals = [_bone_at(base, 4, 0), _bone_at(base, 4, 1)]
            weight = _weights_at(base, 4, 0) / 1024.0 if base + 6 <= len(data) else 1.0
            bvals = [b for b in bvals if b]
            if len(bvals) >= 2 and weight < 0.999:
                result.append(norm.parse(bvals[:2], [weight * 1024, (1 - weight) * 1024]))
            elif bvals:
                result.append([(bvals[0], 1.0)])
            else:
                result.append([])
        nonempty = sum(1 for v in result if v)
        print(f"  [Migoto] Blend EF: stride={stride}, rigid/2 influences, "
              f"{nonempty}/{n} weighted")
        return result

    # 8-byte record (tiny components): single uint16 bone index at +0, or
    # weights at +0 and bones at +4
    for i in range(n):
        base = i * stride + byte_offset
        if base + 8 > len(data):
            result.append([])
            continue
        w = [_weights_at(base, 0, k) for k in range(4)]
        b = [_weights_at(base, 4, k) for k in range(2)]
        if any(b) and sum(w[:2]) == 65535:
            result.append(norm.parse(b, w))
        else:
            result.append(norm.parse([w[0]]))
    nonempty = sum(1 for v in result if v)
    print(f"  [Migoto] Blend EF: stride={stride}, compact, {nonempty}/{n} weighted")
    return result


def read_blend_weights(filepath, stride=32, byte_offset=0):
    """Read blend weights from buffer.
    Supports multiple formats:
    - float32 weights + uint32 bone indices (stride 32+, XXMI/Genshin/StarRail/ZZZ)
    - R8_UINT: uint8 bone indices + uint8 weights (stride 8 or 16, Wuthering Waves vb4)
    - uint8 bone indices only (stride 4, Endfield VB1 after UV data)
    byte_offset: skip N bytes at the start of each vertex's stride (for EF UV+blend in same buffer)
    Returns list of [(bone_idx, weight), ...] per vertex.
    """
    if not filepath or not os.path.exists(filepath):
        return []
    with open(filepath, 'rb') as f:
        data = f.read()
    # Effective stride is the full stride, but we read from byte_offset within each stride
    n = len(data) // stride
    if n == 0:
        return []

    # Detect R8_UINT format (Wuthering Waves: stride 8 or 16, all uint8)
    # Heuristic: small stride (<=16) with no valid float32 weights at offset 0
    is_r8_format = False
    if stride <= 16:
        # Check if first 4 bytes look like valid float32 data
        # If they're uint8 bone indices (0-200), interpreting as float32 gives
        # denormalized or extremely tiny values that are never real position/weight data
        sample_valid = 0
        sample_tiny = 0
        for i in range(min(100, n)):
            try:
                raw = struct.unpack_from('<I', data, i * stride + byte_offset)[0]
                w0 = struct.unpack_from('<f', data, i * stride + byte_offset)[0]
                if 0.0 <= w0 <= 1.0:
                    sample_valid += 1
                # Check for denormalized floats (exponent=0, mantissa!=0)
                exp = (raw >> 23) & 0xFF
                mant = raw & 0x007FFFFF
                if exp == 0 and mant != 0:
                    sample_tiny += 1
                # Also check for extremely small normalized floats (exp 1-10)
                # These are < ~1e-30, never real blend weights
                elif 1 <= exp <= 10:
                    sample_tiny += 1
            except Exception:
                pass
        # If many values are tiny floats, it's uint8/uint16 data misread as float32
        if sample_tiny > 20 or sample_valid < 30:
            is_r8_format = True

    if is_r8_format:
        # Try multiple interpretations and pick the best one
        blend_bytes = stride - byte_offset

        # Format A: R8_UINT (bone indices + weights as uint8 pairs)
        half = blend_bytes // 2
        result_a = []
        non_empty_a = 0
        for i in range(n):
            offset = i * stride + byte_offset
            vert_weights = []
            for j in range(half):
                if offset + j >= len(data):
                    break
                bone_idx = data[offset + j]
                w_offset = offset + half + j
                if w_offset >= len(data):
                    break
                weight = data[w_offset] / 255.0
                if weight > 0.001 and bone_idx > 0:
                    vert_weights.append((bone_idx, weight))
            if vert_weights:
                non_empty_a += 1
            result_a.append(vert_weights)

        # Format B: uint8 bone indices only (equal weights)
        result_b = []
        non_empty_b = 0
        for i in range(n):
            offset = i * stride + byte_offset
            vert_weights = []
            for j in range(blend_bytes):
                if offset + j >= len(data):
                    break
                bone_idx = data[offset + j]
                if bone_idx > 0:
                    vert_weights.append((bone_idx, 1.0 / max(blend_bytes, 1)))
            if vert_weights:
                non_empty_b += 1
            result_b.append(vert_weights)

        # Format C: uint16 bone indices only (equal weights)
        result_c = []
        non_empty_c = 0
        num_bones_c = blend_bytes // 2
        if num_bones_c >= 1:
            for i in range(n):
                offset = i * stride + byte_offset
                vert_weights = []
                for j in range(num_bones_c):
                    b_off = offset + j * 2
                    if b_off + 2 > len(data):
                        break
                    bone_idx = struct.unpack_from('<H', data, b_off)[0]
                    if bone_idx > 0:
                        vert_weights.append((bone_idx, 1.0 / max(num_bones_c, 1)))
                if vert_weights:
                    non_empty_c += 1
                result_c.append(vert_weights)

        # Pick the best format: most non-empty vertices wins
        best = max([(non_empty_a, 'R8_UINT', result_a),
                     (non_empty_b, 'uint8 bone-only', result_b),
                     (non_empty_c, 'uint16 bone-only', result_c)], key=lambda x: x[0])
        print(f"  [Migoto] Blend R8_UINT: stride={stride}, offset={byte_offset}, blend_bytes={blend_bytes}")
        print(f"    R8_UINT: {non_empty_a}/{n}, uint8 bone-only: {non_empty_b}/{n}, uint16 bone-only: {non_empty_c}/{n}")
        print(f"    Selected: {best[1]} ({best[0]}/{n} non-empty)")
        return best[2]

    # Special case: small blend data (4-8 bytes) that didn't trigger R8_UINT
    # Try reading as uint8 bone indices with equal weights (EF VB0 offset 12)
    blend_bytes = stride - byte_offset
    if 1 <= blend_bytes <= 8:
        result = []
        non_empty = 0
        for i in range(n):
            offset = i * stride + byte_offset
            vert_weights = []
            for j in range(blend_bytes):
                if offset + j >= len(data):
                    break
                bone_idx = data[offset + j]
                if bone_idx > 0:
                    vert_weights.append((bone_idx, 1.0 / blend_bytes))
            if vert_weights:
                non_empty += 1
            result.append(vert_weights)
        if non_empty > n * 0.01:  # At least 1% non-empty
            print(f"  [Migoto] Blend uint8 bone-only (fallback): stride={stride}, offset={byte_offset}, blend_bytes={blend_bytes}, verts={n}, non_empty={non_empty}")
            return result
        # Also try uint16 bone indices (2 bones × 2 bytes)
        if blend_bytes >= 4:
            result = []
            non_empty = 0
            num_bones = blend_bytes // 2
            for i in range(n):
                offset = i * stride + byte_offset
                vert_weights = []
                for j in range(num_bones):
                    b_off = offset + j * 2
                    if b_off + 2 > len(data):
                        break
                    bone_idx = struct.unpack_from('<H', data, b_off)[0]
                    if bone_idx > 0:
                        vert_weights.append((bone_idx, 1.0 / num_bones))
                if vert_weights:
                    non_empty += 1
                result.append(vert_weights)
            if non_empty > n * 0.01:
                print(f"  [Migoto] Blend uint16 bone-only (fallback): stride={stride}, offset={byte_offset}, num_bones={num_bones}, verts={n}, non_empty={non_empty}")
                return result

    # Original float32 weight format (stride >= 32).  Check the complete
    # consecutive bone-index run for every possible offset.  Counting only
    # one column and requiring it to be nonzero picked offset 20 on the hair
    # buffer: real bone 0 at offset 16 was skipped, the other three bones
    # shifted into the wrong weight slots, and the next record's float bits
    # were read as a fourth bone.  Root bone 0 is valid, while float bits are
    # not valid bone indices, so score every slot (zero allowed).
    sample_n = min(n, 500)
    bone_offset = 16
    best_score = None
    for off in range(16, min(stride - 3, 28), 4):
        slots = min(4, (stride - off) // 4)
        if slots <= 0:
            continue
        good = 0
        bad = 0
        for i in range(sample_n):
            vals = struct.unpack_from('<%dI' % slots, data, i * stride + off)
            for v in vals:
                if v == 0:
                    continue
                if v < 4096:
                    good += 1
                else:
                    bad += 1
        # Prefer a full four-slot run when two offsets are otherwise valid.
        score = good - bad * 8 + (1 if slots == 4 else 0)
        if best_score is None or score > best_score:
            best_score = score
            bone_offset = off

    result = []
    for i in range(n):
        if i * stride + 16 > len(data):
            result.append([])
            continue
        weights = struct.unpack_from('<4f', data, i * stride)
        # Read up to 4 bone indices starting at detected offset
        max_bones = min(4, (stride - bone_offset) // 4, (len(data) - i * stride - bone_offset) // 4)
        bones = []
        for j in range(max_bones):
            try:
                b = struct.unpack_from('<I', data, i * stride + bone_offset + j * 4)[0]
                bones.append(b)
            except Exception:
                bones.append(0)

        vert_weights = []
        for w, b in zip(weights, bones):
            # Bone 0 is the root bone in GIMI exports, not an empty slot.
            # Dropping it made every root-bound hair vertex unweighted and
            # removed the root contribution from body/head vertices.
            if w > 0.001:
                vert_weights.append((b, w))
        result.append(vert_weights)
    return result


# ============================================================
# INI Parser
# ============================================================

def _resolve_lookup(resolved, name):
    """Case-insensitive resource name lookup."""
    if not name:
        return None
    if name in resolved:
        return resolved[name]
    name_lower = name.lower()
    for k, v in resolved.items():
        if k.lower() == name_lower:
            return v
    return None


def parse_ini_toggles(ini_path):
    """Parse global persist variables from INI as toggle definitions.
    Returns list of {'name': str, 'var': str, 'default': int, 'max': int}
    """
    toggles = []
    seen = set()
    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            s = line.strip()
            if not s.startswith('global persist'):
                continue
            m = re.match(r'global\s+persist\s+\$(\w+)\s*=\s*(-?\d+)', s)
            if not m:
                continue
            var_name = m.group(1)
            default = int(m.group(2))
            if var_name in seen:
                continue
            seen.add(var_name)
            if var_name in ('mx', 'my', 'menu', 'page'):
                continue
            display = var_name.replace('_', ' ').title()
            display_map = {
                'Top': '上衣 / Top', 'Skirt': '裙子 / Skirt', 'Hair': '发型 / Hair',
                'Body': '身体 / Body', 'Ears': '耳朵 / Ears', 'Tail': '尾巴 / Tail',
                'Neck': '颈部 / Neck', 'Mask': '面罩 / Mask', 'Sleeves': '袖子 / Sleeves',
                'Booba': '胸部 / Chest', 'Hat': '帽子 / Hat', 'Socks': '袜子 / Socks',
                'Sandal': '凉鞋 / Sandal', 'Obi': '腰带 / Obi', 'Color': '颜色 / Color',
                'Nails': '指甲 / Nails', 'Blush': '腮红 / Blush', 'Lips': '嘴唇 / Lips',
                'Shibari': '束缚 / Shibari', 'Pube': '体毛 / Body Hair',
                'Ofudatop': '御札上 / Ofuda Top', 'Ofudabottom': '御札下 / Ofuda Bottom',
                'Obiribbon': '腰带 ribbon / Obi Ribbon',
                'Wombtattoo': '腹部纹身 / Womb Tattoo',
                'Legaccessories': '腿部配件 / Leg Accessories',
                'Evachoker': '项圈 / Choker', 'Evabowtie': '领结 / Bowtie',
                'Evajacket': '夹克 / Jacket', 'Evaboots': '靴子 / Boots',
                'Evathighstrap': '大腿带 / Thigh Strap', 'Evaears': '兽耳 / Animal Ears',
                'Evalabubu': '拉布布 / Labubu',
            }
            display = display_map.get(var_name.capitalize(), display)
            toggles.append({
                'name': display,
                'var': var_name,
                'default': default,
                'max': 1,
            })

    # Scan draw calls to find multi-value variables
    in_condition = None
    var_values = {}  # var -> set of values
    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            s = line.strip()
            if s.startswith('if ') or s.startswith('elif '):
                cond = s.split(' ', 1)[1]
                for vm in re.finditer(r'\$(\w+)\s*==\s*(\d+)', cond):
                    var_values.setdefault(vm.group(1), set()).add(int(vm.group(2)))
                for vm in re.finditer(r'\$(\w+)\s*!=\s*(\d+)', cond):
                    var_values.setdefault(vm.group(1), set()).add(int(vm.group(2)))

    # Update max for multi-value variables
    for t in toggles:
        if t['var'] in var_values:
            vals = var_values[t['var']]
            t['max'] = max(max(vals), 1)

    return toggles


def parse_condition(cond_str):
    """Parse a condition string like '$top == 1 && $socks != 0' into structured data.
    Returns list of (var_name, operator, value) tuples.
    """
    if not cond_str:
        return []
    parts = []
    for clause in re.split(r'&&|\|\|', cond_str):
        clause = clause.strip()
        m = re.match(r'\$(\w+)\s*(==|!=|>=|<=|>|<)\s*(-?\d+)', clause)
        if m:
            parts.append((m.group(1), m.group(2), int(m.group(3))))
    return parts


def evaluate_condition(cond_parts, toggle_values):
    """Evaluate parsed condition parts against current toggle values.
    Returns True if condition is met (object should be visible).
    """
    if not cond_parts:
        return True  # No condition = always visible
    for var, op, val in cond_parts:
        current = toggle_values.get(var, 0)
        if op == '==' and current != val:
            return False
        elif op == '!=' and current == val:
            return False
        elif op == '>' and current <= val:
            return False
        elif op == '<' and current >= val:
            return False
        elif op == '>=' and current < val:
            return False
        elif op == '<=' and current > val:
            return False
    return True


def parse_ini_toggles_from_content(ini_content):
    """Parse toggles from INI content string (for already-read files)."""
    toggles = []
    seen = set()
    for line in ini_content.split('\n'):
        s = line.strip()
        if not s.startswith('global persist'):
            continue
        m = re.match(r'global\s+persist\s+\$(\w+)\s*=\s*(-?\d+)', s)
        if not m:
            continue
        var_name = m.group(1)
        default = int(m.group(2))
        if var_name in seen:
            continue
        seen.add(var_name)
        if var_name in ('mx', 'my', 'menu', 'page'):
            continue
        display = var_name.replace('_', ' ').title()
        toggles.append({'name': display, 'var': var_name, 'default': default, 'max': 1})
    return toggles


def build_component_texture_map(ini_path, ini_dir, resolved):
    """Parse INI to build section -> texture mapping.
    Handles both WWMI (this = ResourceXXX) and 3Dmigoto (ps-t0 = ResourceXXX) formats."""
    import re as _re

    resource_files = {}
    section_tex_refs = {}  # section_name -> [resource_names]
    current_section = None

    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            s = line.strip()
            if s.startswith('[') and s.endswith(']'):
                current_section = s[1:-1]
                continue
            if '=' not in s or not current_section:
                continue
            key, val = s.split('=', 1)
            key, val = key.strip(), val.strip()

            if key == 'filename' and current_section.startswith('Resource'):
                resource_files[current_section] = val

            # WWMI format: this = ResourceTextureN
            if key == 'this' and val.startswith('Resource'):
                if current_section not in section_tex_refs:
                    section_tex_refs[current_section] = []
                section_tex_refs[current_section].append(val)

            # 3Dmigoto format: ps-t0 = ResourceXXX (diffuse)
            if key == 'ps-t0' and val.startswith('Resource'):
                if current_section not in section_tex_refs:
                    section_tex_refs[current_section] = []
                section_tex_refs[current_section].append(val)

    # Build section -> texture paths
    section_textures = {}
    for section, res_names in section_tex_refs.items():
        for res_name in res_names:
            # Try resolved lookup
            res_data = _resolve_lookup(resolved, res_name)
            if res_data and res_data.get('path') and os.path.exists(res_data['path']):
                if section not in section_textures:
                    section_textures[section] = []
                section_textures[section].append(res_data['path'])
                continue

            # Try resource filename
            fname = resource_files.get(res_name, '')
            if fname:
                fp = os.path.join(ini_dir, fname)
                if os.path.exists(fp):
                    if section not in section_textures:
                        section_textures[section] = []
                    section_textures[section].append(fp)
                    continue

            # Try to find by resource name in file system
            clean_name = res_name.replace('Resource', '')
            for f in os.listdir(ini_dir):
                if clean_name.lower() in f.lower() and f.lower().endswith(('.dds', '.png')):
                    fp = os.path.join(ini_dir, f)
                    if section not in section_textures:
                        section_textures[section] = []
                    section_textures[section].append(fp)
                    break

    # Also build component-based mapping (for WWMI format)
    comp_textures = {}
    for section, texs in section_tex_refs.items():
        for res_name in texs:
            fname = resource_files.get(res_name, '')
            if not fname:
                continue
            match = _re.search(r'Components-([0-9-]+)', fname)
            if match:
                for comp_str in match.group(1).split('-'):
                    try:
                        comp_num = int(comp_str)
                        if comp_num not in comp_textures:
                            comp_textures[comp_num] = []
                        res_data = _resolve_lookup(resolved, res_name)
                        if res_data and res_data.get('path'):
                            comp_textures[comp_num].append(res_data['path'])
                    except Exception:
                        pass

    # Merge: for sections with Component in name, use comp_textures
    for section in list(section_textures.keys()):
        match = _re.search(r'Component(\d+)', section)
        if match:
            comp_num = int(match.group(1))
            if comp_num in comp_textures and comp_textures[comp_num]:
                section_textures[section] = comp_textures[comp_num]

    return section_textures


def _infer_missing_ib_resource(section_name, resources):
    """GIMI split draws sometimes omit ``ib`` on the section matching index 0.

    The exporter still writes ``Resource<Section>IB`` next to the INI.  Only
    use it when the names match exactly; this is deliberately not a search by
    `match_first_index` or by hash (several components share a draw hash).
    """
    if not section_name.lower().startswith('textureoverride'):
        return None
    stem = section_name[len('TextureOverride'):]
    if not stem:
        return None
    wanted = ('resource' + stem + 'ib').lower()
    matches = [name for name in resources if name.lower() == wanted]
    return matches[0] if len(matches) == 1 else None


def _infer_component_streams(ib_name, resources):
    """Return Position/Texcoord/Blend resources named for one GIMI component.

    Genshin-style overrides use different hashes for a vertex buffer and its
    index buffer, so hashes cannot pair them.  Resource names can:
    ``ResourceBladeBodyAIB`` belongs to ``ResourceBladeBodyPosition``,
    ``ResourceBladeBodyTexcoord`` and ``ResourceBladeBodyBlend``.  Matching a
    whole component stem avoids the old fallback which, for this INI, attached
    the first VB group (Hair) to every other mesh.
    """
    def _norm(text):
        return re.sub(r'[_\-\s]+', '', text).lower()

    if not ib_name:
        return {}
    ib_tail = ib_name[8:] if ib_name.lower().startswith('resource') else ib_name
    if ib_tail.lower().endswith('ib'):
        ib_tail = ib_tail[:-2]
    ib_stem = _norm(ib_tail)
    if not ib_stem:
        return {}

    role_suffixes = (
        ('position', ('position',)),
        ('texcoord', ('texcoord', 'texcoords', 'uv')),
        ('blend', ('blend', 'blendweights', 'weights')),
    )
    best = {}
    for resource_name, rdata in resources.items():
        if not resource_name.lower().startswith('resource'):
            continue
        tail = _norm(resource_name[8:])
        for role, suffixes in role_suffixes:
            suffix = next((s for s in suffixes if tail.endswith(s)), None)
            if not suffix or len(tail) == len(suffix):
                continue
            base = tail[:-len(suffix)]
            if base == ib_stem:
                score = 100000 + len(base)
            elif ib_stem.startswith(base):
                score = 10000 + len(base)
            elif base.startswith(ib_stem):
                score = 1000 + len(base)
            else:
                continue
            # Position / Texcoord without a declared stride are not streams.
            if role in ('position', 'texcoord') and not rdata.get('stride'):
                continue
            if score > best.get(role, (0, None))[0]:
                best[role] = (score, resource_name)
            break
    return {role: value[1] for role, value in best.items()}


def _unique_hash_resource(hash_vb_global, key):
    """A resource is only a safe global fallback when there is exactly one."""
    names = {entry.get(key) for entry in hash_vb_global.values() if entry.get(key)}
    return next(iter(names)) if len(names) == 1 else None


def parse_ini_full(ini_path):
    """Parse INI with section/IB/run resolution."""
    sections = {}
    resources = {}
    current_section = None
    current_condition = None

    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        lines = f.readlines()

    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith('[') and s.endswith(']'):
            current_section = s[1:-1]
            if current_section not in sections:
                sections[current_section] = {'ib': None, 'vb0': None, 'vb1': None, 'vb2': None, 'vbs': {}, 'draws': [], 'runs': [], 'textures': {}, 'hash': None, 'match_first_index': None, 'handling': None}
            continue
        if not current_section:
            continue

        # Track if/elif/else/endif for variant grouping
        if s.startswith('if '):
            current_condition = s[3:].strip()
        elif s.startswith('elif '):
            current_condition = s[5:].strip()
        elif s == 'else':
            current_condition = 'else'
        elif s == 'endif':
            current_condition = None

        if '=' not in s and not s.lstrip().startswith('drawindexed') and not s.lstrip().startswith('draw '):
            continue
        key, val = s.split('=', 1)
        key, val = key.strip(), val.strip()

        if current_section.startswith('Resource'):
            if current_section not in resources:
                resources[current_section] = {}
            if key == 'filename':
                resources[current_section]['filename'] = val
            elif key == 'stride':
                try: resources[current_section]['stride'] = int(val)
                except Exception: pass
            elif key == 'format':
                resources[current_section]['format'] = val
            elif key == 'type':
                resources[current_section]['type'] = val

        # Strip 'ref ' prefix (Endfield format: ib = ref Resource_...)
        def _strip_ref(v):
            return v[4:].strip() if v.lower().startswith('ref ') else v

        # Conditional: only take first assignment per slot (LOD0 before LOD1)
        in_conditional = current_condition is not None
        def _first_assign(slot):
            return sections[current_section].get(slot) is None

        if key == 'ib':
            if not in_conditional or _first_assign('ib'):
                sections[current_section]['ib'] = _strip_ref(val) if val.lower() != 'null' else None
        if key == 'vb0':
            if not in_conditional or _first_assign('vb0'):
                sections[current_section]['vb0'] = _strip_ref(val)
        if key == 'vb1':
            if not in_conditional or _first_assign('vb1'):
                sections[current_section]['vb1'] = _strip_ref(val)
        if key == 'vb2':
            if not in_conditional or _first_assign('vb2'):
                sections[current_section]['vb2'] = _strip_ref(val)
        # Capture additional VB slots (vb3, vb4, vb5, etc.) for blend buffers
        vb_match = re.match(r'^vb(\d+)$', key)
        if vb_match:
            vb_idx = int(vb_match.group(1))
            if vb_idx >= 3:
                vb_key = f'vb{vb_idx}'
                if not in_conditional or vb_key not in sections[current_section]['vbs']:
                    sections[current_section]['vbs'][vb_key] = _strip_ref(val)
        # Also capture vs-t slot syntax (3Dmigoto vertex buffer slots)
        # vs-t0 = vb0, vs-t1 = vb1, vs-t2 = vb2, vs-t3+ = additional
        vs_match = re.match(r'^vs-t(\d+)$', key)
        if vs_match:
            vs_idx = int(vs_match.group(1))
            vs_val = _strip_ref(val)
            if vs_val and vs_val.lower().startswith('resource'):
                if vs_idx == 0 and (not in_conditional or _first_assign('vb0')):
                    sections[current_section]['vb0'] = vs_val
                elif vs_idx == 1 and (not in_conditional or _first_assign('vb1')):
                    sections[current_section]['vb1'] = vs_val
                elif vs_idx == 2 and (not in_conditional or _first_assign('vb2')):
                    sections[current_section]['vb2'] = vs_val
                elif vs_idx >= 3:
                    vb_key = f'vb{vs_idx}'
                    if not in_conditional or vb_key not in sections[current_section]['vbs']:
                        sections[current_section]['vbs'][vb_key] = vs_val
        if key == 'run':
            sections[current_section]['runs'].append(_strip_ref(val))
        if key == 'hash':
            sections[current_section]['hash'] = val.lower()
        if key == 'handling':
            sections[current_section]['handling'] = val.lower()
        if key == 'match_first_index':
            try: sections[current_section]['match_first_index'] = int(val)
            except Exception: pass

        # Capture texture references (multiple formats)
        tex_val = val[4:].strip() if val.lower().startswith('ref ') else val
        if key.startswith('ps-t') and tex_val.lower().startswith('resource'):
            slot = key.split('=')[0].strip()
            sections[current_section]['textures'][slot] = tex_val
        elif key == 'this' and tex_val.lower().startswith('resource'):
            sections[current_section]['textures']['this'] = tex_val
        elif 'diffuse' in key.lower() and val.lower().startswith('ref '):
            sections[current_section]['textures']['diffuse'] = tex_val
        elif 'normalmap' in key.lower() and val.lower().startswith('ref '):
            sections[current_section]['textures']['normal'] = tex_val
        elif 'lightmap' in key.lower() and val.lower().startswith('ref '):
            sections[current_section]['textures']['lightmap'] = tex_val

        # Draw calls: match drawindexed or draw, even with leading whitespace
        stripped = s.lstrip()
        if stripped.startswith('drawindexed') or stripped.startswith('draw '):
            parts = stripped.split('=', 1)
            if len(parts) == 2:
                args = [x.strip() for x in parts[1].split(',')]
                is_indexed = stripped.startswith('drawindexed')
                is_instanced = stripped.startswith('drawindexedinstanced')

                # Handle 'drawindexed = auto' (XXMI format)
                if is_indexed and args[0].lower() == 'auto':
                    name = current_section
                    for j in range(i - 1, max(i - 5, -1), -1):
                        cl = lines[j].strip()
                        if cl.startswith(';'):
                            c = cl[1:].strip()
                            if c and not c.startswith('=') and not c.startswith('draw'):
                                name = c
                                break
                    variant = current_condition if current_condition and current_condition != 'else' else None
                    sections[current_section]['draws'].append({
                        'name': name, 'section': current_section,
                        'type': 'drawindexed_auto',
                        'condition': variant,
                    })
                    continue

                # Safely parse integer args
                def safe_int(val):
                    try: return int(val)
                    except (ValueError, TypeError): return None

                if is_instanced:
                    # drawindexedinstanced = count, INSTANCE_COUNT, start, base, FIRST_INSTANCE
                    count = safe_int(args[0]) or 0
                    start = safe_int(args[2]) if len(args) > 2 else 0
                    base = safe_int(args[3]) if len(args) > 3 else 0
                else:
                    count = safe_int(args[0]) or 0
                    start = safe_int(args[1]) if len(args) > 1 else 0
                    base = safe_int(args[2]) if len(args) > 2 else 0

                if start is None: start = 0
                if base is None: base = 0

                name = current_section
                for j in range(i - 1, max(i - 5, -1), -1):
                    cl = lines[j].strip()
                    if cl.startswith(';'):
                        c = cl[1:].strip()
                        if c and not c.startswith('=') and not c.startswith('draw'):
                            name = c
                            break

                variant = current_condition if current_condition and current_condition != 'else' else None

                # Skip zero-count draw calls (placeholders)
                if is_indexed and count == 0:
                    continue

                if is_indexed:
                    sections[current_section]['draws'].append({
                        'name': name, 'section': current_section,
                        'index_count': count, 'start_index': start,
                        'base_vertex': base, 'type': 'drawindexed',
                        'condition': variant,
                    })
                else:
                    sections[current_section]['draws'].append({
                        'name': name, 'section': current_section,
                        'vertex_count': count, 'start_vertex': start,
                        'type': 'draw',
                        'condition': variant,
                    })

    # First pass: collect IB/VB from all sections (including command lists)
    section_res = {}  # section_name -> {ib, vb0, vb1, vb2, vbs}
    for sec_name, sec_data in sections.items():
        section_res[sec_name] = {
            'ib': sec_data['ib'],
            'vb0': sec_data['vb0'],
            'vb1': sec_data['vb1'],
            'vb2': sec_data.get('vb2'),
            'vbs': sec_data.get('vbs', {}),
        }

    # Second pass: resolve run = chains (command list -> caller)
    caller_ctx = {}
    for sec_name, sec_data in sections.items():
        ctx = {
            'ib': sec_data['ib'],
            'vb0': sec_data['vb0'],
            'vb1': sec_data['vb1'],
            'vb2': sec_data.get('vb2'),
            'vbs': sec_data.get('vbs', {}).copy(),
            'textures': sec_data['textures'].copy(),
        }
        for run_target in sec_data['runs']:
            if run_target in sections:
                # Inherit IB/VB from the command list
                cmd_res = section_res.get(run_target, {})
                if cmd_res.get('ib') and not ctx.get('ib'):
                    ctx['ib'] = cmd_res['ib']
                if cmd_res.get('vb0') and not ctx.get('vb0'):
                    ctx['vb0'] = cmd_res['vb0']
                if cmd_res.get('vb1') and not ctx.get('vb1'):
                    ctx['vb1'] = cmd_res['vb1']
                if cmd_res.get('vb2') and not ctx.get('vb2'):
                    ctx['vb2'] = cmd_res['vb2']
                # Inherit additional VB slots (vb3+)
                for vbk, vbv in cmd_res.get('vbs', {}).items():
                    if vbv and vbk not in ctx.get('vbs', {}):
                        ctx.setdefault('vbs', {})[vbk] = vbv
        # Store context for THIS section (not the target)
        caller_ctx[sec_name] = ctx

    # Build final draw calls
    draw_calls = []

    # Global VB collection: map hash -> {vb0, vb1, vb2, vbs}
    hash_vb_global = {}
    for sec_name, sec_data in sections.items():
        h = sec_data.get('hash')
        if not h: continue
        if h not in hash_vb_global:
            hash_vb_global[h] = {'vb0': None, 'vb1': None, 'vb2': None, 'vbs': {}}
        ctx = caller_ctx.get(sec_name, {})
        v0 = sec_data['vb0'] or ctx.get('vb0')
        v1 = sec_data['vb1'] or ctx.get('vb1')
        v2 = sec_data.get('vb2') or ctx.get('vb2')
        if v0 and not hash_vb_global[h]['vb0']: hash_vb_global[h]['vb0'] = v0
        if v1 and not hash_vb_global[h]['vb1']: hash_vb_global[h]['vb1'] = v1
        if v2 and not hash_vb_global[h]['vb2']: hash_vb_global[h]['vb2'] = v2
        # Merge additional VB slots
        for vbk, vbv in sec_data.get('vbs', {}).items():
            if vbv and vbk not in hash_vb_global[h]['vbs']:
                hash_vb_global[h]['vbs'][vbk] = vbv
        for vbk, vbv in ctx.get('vbs', {}).items():
            if vbv and vbk not in hash_vb_global[h]['vbs']:
                hash_vb_global[h]['vbs'][vbk] = vbv

    # Flow 1: Sections with explicit draw calls
    for sec_name, sec_data in sections.items():
        explicit_draws = [d for d in sec_data['draws'] if d['type'] in ('drawindexed', 'draw')]
        if not explicit_draws:
            continue

        ctx = caller_ctx.get(sec_name, {})
        eff_ib = sec_data['ib'] if sec_data['ib'] is not None else ctx.get('ib')
        eff_vb0 = sec_data['vb0'] if sec_data['vb0'] is not None else ctx.get('vb0')
        eff_vb1 = sec_data['vb1'] if sec_data['vb1'] is not None else ctx.get('vb1')
        eff_vb2 = sec_data.get('vb2') or ctx.get('vb2')
        eff_tex = {**ctx.get('textures', {}), **sec_data['textures']}

        # Try hash-based VB lookup
        h = sec_data.get('hash')
        if h and h in hash_vb_global:
            if not eff_vb0 and hash_vb_global[h]['vb0']: eff_vb0 = hash_vb_global[h]['vb0']
            if not eff_vb1 and hash_vb_global[h]['vb1']: eff_vb1 = hash_vb_global[h]['vb1']
            if not eff_vb2 and hash_vb_global[h]['vb2']: eff_vb2 = hash_vb_global[h]['vb2']

        # Merge additional VB slots from section and context
        eff_vbs = {}
        eff_vbs.update(ctx.get('vbs', {}))
        eff_vbs.update(sec_data.get('vbs', {}))
        if h and h in hash_vb_global:
            for vbk, vbv in hash_vb_global[h].get('vbs', {}).items():
                if vbv and vbk not in eff_vbs:
                    eff_vbs[vbk] = vbv

        for dc in explicit_draws:
            dc['ib_resource'] = eff_ib
            dc['vb0_resource'] = eff_vb0
            dc['vb1_resource'] = eff_vb1
            dc['vb2_resource'] = eff_vb2
            dc['vbs'] = eff_vbs.copy()
            dc['hash'] = (dc.get('hash') or sec_data.get('hash') or '').lower()
            dc['textures'] = eff_tex.copy()
            if 'condition' not in dc:
                dc['condition'] = None
            draw_calls.append(dc)

    # Flow 2: match_first_index sections (XXMI/ZZMI/WWMI/EFMI)
    hash_groups = {}
    for sec_name, sec_data in sections.items():
        h = sec_data.get('hash')
        if h:
            if h not in hash_groups: hash_groups[h] = []
            hash_groups[h].append(sec_name)

    for hash_val, sec_names in hash_groups.items():
        auto_sections = []
        for sn in sec_names:
            sd = sections[sn]
            if any(d['type'] in ('drawindexed', 'draw') for d in sd['draws']):
                continue
            if sd.get('handling') == 'skip':
                continue
            if sd.get('match_first_index') is not None and not sd.get('ib'):
                inferred_ib = _infer_missing_ib_resource(sn, resources)
                if inferred_ib:
                    sd['ib'] = inferred_ib
                    print(f"  [Migoto] IB: {sn} uses packaged {inferred_ib} "
                          f"(not assigned explicitly in INI)")
            if sd.get('match_first_index') is not None and sd.get('ib'):
                auto_sections.append(sn)

        if not auto_sections:
            continue

        # Get VB for this hash group
        hb = hash_vb_global.get(hash_val, {})
        vb0 = hb.get('vb0')
        vb1 = hb.get('vb1')
        vb2 = hb.get('vb2')
        group_vbs = hb.get('vbs', {}).copy()

        # Different VB/IB hashes in GIMI mean a group often has no streams at
        # all here.  Pair by the component stem first, then allow the global
        # fallback only when it is unambiguous.  Never pick "the first VB in
        # the INI": that attached Hair to Head and Body in multi-part mods.
        for sn in auto_sections:
            ib_name = sections[sn].get('ib')
            inferred = _infer_component_streams(ib_name, resources)
            if not vb0 and inferred.get('position'):
                vb0 = inferred['position']
            if not vb1 and inferred.get('texcoord'):
                vb1 = inferred['texcoord']
            if not vb2 and inferred.get('blend'):
                vb2 = inferred['blend']
        if not vb0:
            vb0 = _unique_hash_resource(hash_vb_global, 'vb0')
        if not vb1:
            vb1 = _unique_hash_resource(hash_vb_global, 'vb1')
        if not vb2:
            vb2 = _unique_hash_resource(hash_vb_global, 'vb2')

        # Collect textures
        hash_tex = {}
        for sn in sec_names:
            sd = sections[sn]
            ctx = caller_ctx.get(sn, {})
            hash_tex.update(ctx.get('textures', {}))
            hash_tex.update(sd['textures'])

        auto_sections.sort(key=lambda sn: sections[sn]['match_first_index'])

        for sn in auto_sections:
            sd = sections[sn]
            # Get index count from IB file size
            index_count = 0
            ib_res_name = sd['ib']
            if ib_res_name in resources and 'filename' in resources[ib_res_name]:
                ib_path = os.path.join(os.path.dirname(ini_path), resources[ib_res_name]['filename'])
                if os.path.exists(ib_path):
                    index_count = os.path.getsize(ib_path) // 4
            if index_count <= 0:
                continue

            dc = {
                'name': sn, 'section': sn, 'type': 'drawindexed',
                'index_count': index_count, 'start_index': 0, 'base_vertex': 0,
                'ib_resource': sd['ib'],
                'vb0_resource': vb0, 'vb1_resource': vb1, 'vb2_resource': vb2,
                'vbs': group_vbs.copy(),
                'hash': hash_val,
                'textures': {**hash_tex, **sd['textures']},
                'condition': None,
            }
            draw_calls.append(dc)

    return draw_calls, resources


# ============================================================
# Buffer Resolution
# ============================================================

def resolve_resources(ini_dir, resources):
    """Resolve all resource files by full relative path, with fallback to filename search."""
    all_files_rel = {}
    all_files_name = {}
    for root, dirs, files in os.walk(ini_dir):
        # Limit scan depth to 3 levels for performance
        depth = root.replace(ini_dir, '').count(os.sep)
        if depth > 3:
            dirs.clear()
            continue
        for f in files:
            fp = os.path.join(root, f)
            rel = os.path.relpath(fp, ini_dir).replace('\\', '/')
            all_files_rel[rel.lower()] = fp
            all_files_rel[rel] = fp
            if f not in all_files_name:
                all_files_name[f] = fp

    print(f"  [Migoto] resolve_resources: {len(set(all_files_rel.values()))} files in {ini_dir}")
    # Show all .buf files found
    for f in sorted(all_files_name.keys()):
        if f.endswith('.buf'):
            print(f"    Found: {f}")

    resolved = {}
    for rname, rdata in resources.items():
        if 'filename' not in rdata:
            continue

        fname = rdata['filename'].replace('\\', '/')
        fp = None

        candidate = os.path.join(ini_dir, fname)
        if os.path.exists(candidate):
            fp = candidate
        elif fname in all_files_rel:
            fp = all_files_rel[fname]
        elif fname.lower() in all_files_rel:
            fp = all_files_rel[fname.lower()]
        elif os.path.basename(fname) in all_files_name:
            fp = all_files_name[os.path.basename(fname)]
        else:
            basename_lower = os.path.basename(fname).lower()
            for af_name, af_path in all_files_name.items():
                if af_name.lower() == basename_lower:
                    fp = af_path
                    break

        if fp and os.path.exists(fp):
            resolved[rname] = {
                'path': fp,
                'stride': rdata.get('stride', 0),
                'format': rdata.get('format', ''),
                'type': rdata.get('type', ''),
            }
        else:
            # Debug: show what we tried
            if 'Buffer' in rname or 'Index' in rname:
                print(f"    NOT FOUND: {rname} -> {fname}")
                print(f"      Tried: {candidate}")
                # Suggest possible causes
                basename = os.path.basename(fname)
                similar = [f for f in all_files_name if basename.lower() in f.lower() or f.lower() in basename.lower()]
                if similar:
                    print(f"      Similar files found: {similar[:3]}")
                elif not os.path.isdir(ini_dir):
                    print(f"      Directory does not exist: {ini_dir}")

    # Log all resolved resources for debugging
    print(f"  [Migoto] Resolved resources ({len(resolved)}):")
    for rname, rdata in sorted(resolved.items()):
        print(f"    {rname}: stride={rdata['stride']}, format={rdata['format']}, type={rdata['type']}")

    return resolved


def _uvs_degenerate(uvs):
    """True when a UV set carries no usable variation (all zero / one line)."""
    if not uvs:
        return True
    us = [u for u, _v in uvs]
    vs = [v for _u, v in uvs]
    return (max(us) - min(us)) < 1e-4 or (max(vs) - min(vs)) < 1e-4


def _find_alt_texcoord_stream(used_res, resolved, base=''):
    """Another Texcoord resource of the same component (e.g. _Texcoord_LOD1)."""
    used = (used_res or '').lower()
    candidates = []
    for rname in resolved:
        low = rname.lower()
        if 'texcoord' not in low or low == used:
            continue
        candidates.append(rname)
    if not candidates:
        return None

    def _prefix(name):
        n = name.replace('Resource', '').lower()
        for suffix in ('texcoord_lod1', 'texcoord', 'lod1', 'cs'):
            n = n.replace(suffix, '')
        return n

    want = _prefix(used_res or '')
    scored = []
    for name in candidates:
        pre = _prefix(name)
        score = 0
        if want and (pre.startswith(want) or want.startswith(pre)):
            score += 2
        scored.append((score, name))
    scored.sort(key=lambda t: -t[0])
    return scored[0][1] if scored else candidates[0]


def read_ef_component_offsets(ini_path):
    """Endfield: merged-skeleton vertex-group offset per component.

    EF stores per-component local bone ids; the addon has to add the
    component's offset ("Pool_MergedSkeleton_Component_VertexGroupOffsets")
    to get the global bone id used by the merged skeleton.
    """
    import re as _re
    offsets = {}
    remaps = {}
    component = 0
    try:
        with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
            for raw in f:
                line = raw.strip()
                if not line.startswith('$'):
                    continue
                m = _re.match(r'\$(\w+)(?:\[([^\]]+)\])?\s*=\s*(.+)', line)
                if not m:
                    continue
                var, idx_expr, value = m.group(1), m.group(2) or '', m.group(3).strip()
                if var == 'component_id':
                    try:
                        component = int(value)
                    except ValueError:
                        pass
                elif var == 'Pool_MergedSkeleton_Component_VertexGroupOffsets':
                    try:
                        offsets[component] = int(value)
                    except ValueError:
                        pass
                elif var == 'Pool_MergedSkeleton_Component_LodRemaps':
                    m2 = _re.match(r'\$\w+\*\$\w+\+(\d+)', idx_expr)
                    level = int(m2.group(1)) if m2 else 0
                    if level == 0 and value.lower() != 'null':
                        remaps[component] = value.split('ref')[-1].strip()
    except OSError:
        pass
    return offsets, remaps


def read_ef_remap(filepath):
    """uint16 remap table (LOD1 blend remap) or None."""
    try:
        with open(filepath, 'rb') as f:
            data = f.read()
    except OSError:
        return None
    if not data or len(data) % 2:
        return None
    return list(struct.unpack('<%dH' % (len(data) // 2), data))


def ef_component_bone_offset(ib_name, ini_path, resolved, offsets, remaps):
    """Bone-id offset for one Endfield IB.

    The INI's *global* "$component_id" counter walks through every draw
    CommandList in file order, but the per-component tables set their own
    "$component_id" starting at 0. Reading both together is therefore
    unreliable; Endfield bone ids are only consistent within one component
    (verified: every component's indices already stay inside its own
    VertexGroupOffsets..+Counts range), so we keep them as-is and just apply
    the component's LOD1 remap when one is defined.
    """
    return 0, None


def _ef_component_bone_offset_unused(ib_name, ini_path, resolved, offsets, remaps):
    """(kept for reference) offset lookup by INI component block."""
    import re as _re
    component = None
    try:
        with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
            current_comp = None
            for raw in f:
                s = raw.strip()
                if s.startswith(';') or not s:
                    continue
                m = _re.match(r'\$component_id\s*=\s*(\d+)', s)
                if m:
                    current_comp = int(m.group(1))
                    continue
                m2 = _re.match(r'^(?:fb|ib)\s*=\s*(?:ref\s*)?(\S+)', s)
                if m2 and m2.group(1).lower() == (ib_name or '').lower() and current_comp is not None:
                    component = current_comp
                    break
    except OSError:
        return 0, None
    if component is None or component not in offsets:
        return 0, None
    remap_name = remaps.get(component)
    table = None
    if remap_name and remap_name in resolved:
        table = read_ef_remap(resolved[remap_name]['path'])
    return offsets[component], table


def _apmi_prepare_draw_calls(draw_calls, resolved):
    """Map APMI draw calls to the static geometry/attribute/weight resources.

    APMI World:   ResourceIndicesNNN -> ResourceVerticesNNN / AttributesNNN / WeightsNNN
    APMI-Tools:   Resource_<id>_Index -> Resource_<id>_Rest / _UV / _Skin
    APMI v1:      ResourcePart00A_IB / ResourcePart01IB -> *_Position / *_Blend / *_VB1
    """
    out = []
    seen_v1 = set()
    for dc in draw_calls:
        ib = dc.get('ib_resource') or ''
        m = re.match(r'^ResourceIndices([0-9A-Za-z]+)$', ib)
        if m:
            cid = m.group(1)
            pv = 'ResourceVertices' + cid
            pa = 'ResourceAttributes' + cid
            pw = 'ResourceWeights' + cid
            if _resolve_lookup(resolved, pv) and _resolve_lookup(resolved, pa):
                dc['vb0_resource'] = pv
                dc['vb1_resource'] = pa
                dc['blend_resource'] = pw if _resolve_lookup(resolved, pw) else None
                dc['apmi_mode'] = 'world'
                dc['vbs'] = {}
                out.append(dc)
            continue

        m = re.match(r'^Resource_([0-9a-fA-F]+_[0-9]+_[0-9]+)_(?:Index|Saved_ib)$', ib)
        if m:
            cid = m.group(1)
            prefix = 'Resource_' + cid + '_'
            pv, pa, pw = prefix + 'Rest', prefix + 'UV', prefix + 'Skin'
            if _resolve_lookup(resolved, pv) and _resolve_lookup(resolved, pa):
                dc['ib_resource'] = prefix + 'Index'
                dc['vb0_resource'] = pv
                dc['vb1_resource'] = pa
                dc['blend_resource'] = pw if _resolve_lookup(resolved, pw) else None
                dc['apmi_mode'] = 'tools'
                dc['vbs'] = {}
                out.append(dc)
            continue

        if ib.startswith('ResourcePart') and ib.upper().endswith('IB'):
            prefix = ib[len('Resource'):]
            prefix = prefix[:-2].rstrip('_')
            pnorm = re.sub(r'[^a-z0-9]', '', ('Resource' + prefix).lower())

            def _pick(words):
                for rn in resolved:
                    rn_norm = re.sub(r'[^a-z0-9]', '', rn.lower())
                    if rn_norm.startswith(pnorm) and any(w in rn_norm[len(pnorm):] for w in words):
                        return rn
                return None

            pv = _pick(('position',))
            pa = _pick(('vb1', 'texcoord', 'attribute', 'uv'))
            pw = _pick(('blend', 'weight'))
            if pv and pa:
                v1_key = (ib, dc.get('index_count'), dc.get('start_index'), dc.get('base_vertex'))
                if v1_key in seen_v1:
                    continue
                seen_v1.add(v1_key)
                dc['vb0_resource'] = pv
                dc['vb1_resource'] = pa
                dc['blend_resource'] = pw
                dc['apmi_mode'] = 'v1'
                dc['vbs'] = {}
                out.append(dc)
            continue
    return out


def read_apmi_world_weights(filepath):
    """APMI World 64-byte weight layout: 8 float weights + 8 uint32 bones."""
    if not filepath or not os.path.exists(filepath):
        return []
    with open(filepath, 'rb') as f:
        data = f.read()
    n = len(data) // 64
    out = []
    for i in range(n):
        off = i * 64
        weights = struct.unpack_from('<8f', data, off)
        bones = struct.unpack_from('<8I', data, off + 32)
        out.append([(b, w) for b, w in zip(bones, weights) if w > 0.0001])
    return out


def read_apmi_tools_weights(filepath, vertex_count):
    """APMI-Tools skin layout: 32-byte blocks of 4 float weights + 4 uint bones."""
    if not filepath or not os.path.exists(filepath):
        return []
    with open(filepath, 'rb') as f:
        data = f.read()
    if vertex_count <= 0:
        return []
    blocks = max(1, (len(data) // vertex_count) // 32)
    stride = blocks * 32
    n = min(vertex_count, len(data) // stride)
    out = []
    for i in range(n):
        vw = []
        for b in range(blocks):
            off = i * stride + b * 32
            weights = struct.unpack_from('<4f', data, off)
            bones = struct.unpack_from('<4I', data, off + 16)
            vw.extend((bone, w) for bone, w in zip(bones, weights) if w > 0.0001)
        out.append(vw)
    return out


def load_mesh_data(resolved, draw_calls, mirror_x=False, mirror_y=False, mirror_z=False, rot_x=0, rot_y=0, rot_z=0, uv_format="auto", game_format="auto", scale=1.0, ini_path=''):
    """Load vertex/UV/index data per IB."""
    # Find unique IBs and their associated VB resources
    ib_set = set()
    ib_vb_map = {}  # ib_name -> {vb0, vb1, vb2, vbs} from draw calls
    for dc in draw_calls:
        ib = dc.get('ib_resource')
        if ib:
            ib_set.add(ib)
            if ib not in ib_vb_map:
                ib_vb_map[ib] = {
                    'vb0': dc.get('vb0_resource'),
                    'vb1': dc.get('vb1_resource'),
                    'vb2': dc.get('vb2_resource'),
                    'vbs': dc.get('vbs', {}),
                }

    mesh_data = {}

    apmi_dc_map = {}
    if game_format == 'apmi':
        for _dc in draw_calls:
            _ib = _dc.get('ib_resource')
            if _ib and _dc.get('apmi_mode'):
                apmi_dc_map[_ib] = _dc

    # Endfield: per-component bone id offsets + LOD remap tables
    ef_offsets, ef_remaps = ({}, {})
    if game_format == 'ef' and ini_path:
        ef_offsets, ef_remaps = read_ef_component_offsets(ini_path)

    for ib_name in ib_set:
        if not _resolve_lookup(resolved, ib_name):
            continue

        indices = read_indices(resolved[ib_name]['path'], resolved[ib_name].get('format', ''))

        # Try explicit VB resources from draw calls first (WWMI format)
        vb_info = ib_vb_map.get(ib_name, {})
        pos_res = vb_info.get('vb0')
        # Any slot named "*texcoord*" wins (Endfield puts UVs in vb1, WWMI in
        # vb2), then the usual vb2/vb1 fallback.
        uv_res = None
        for slot in sorted(vb_info.get('vbs', {}).keys()) + ['vb1', 'vb2', 'vb0']:
            cand = vb_info.get('vbs', {}).get(slot) or vb_info.get(slot)
            if cand and 'texcoord' in cand.lower():
                uv_res = cand
                break
        if not uv_res:
            uv_res = vb_info.get('vb2') or vb_info.get('vb1')  # WWMI uses vb2 for texcoord

        apmi_dc = apmi_dc_map.get(ib_name)
        if apmi_dc is not None:
            pos_res = apmi_dc.get('vb0_resource') or pos_res
            uv_res = apmi_dc.get('vb1_resource') or uv_res

        # Verify UV resource is actually a texcoord buffer, not a blend buffer
        # (In XXMI format, both Blend and Texcoord can be on vb1 with different hashes)
        if uv_res and _resolve_lookup(resolved, uv_res):
            r_check = _resolve_lookup(resolved, uv_res)
            stride = r_check.get('stride', 0)
            name_lower = (uv_res or '').lower()
            is_blend = ('blend' in name_lower or 'weight' in name_lower or
                       stride in (32, 48, 64, 96, 128))
            if is_blend:
                # Search for actual texcoord resource with same component prefix
                ib_clean = ib_name.replace('Resource', '').replace('_', '').lower()
                for rname in resolved:
                    rl = rname.lower()
                    if 'texcoord' in rl or 'texcoord' in rl:
                        # Check if same component (e.g. both "Head")
                        r_clean = rname.replace('Resource', '').replace('Texcoord', '').replace('_', '').lower()
                        if ib_clean.startswith(r_clean) or r_clean.startswith(ib_clean.replace('ib', '').replace('aib', '')):
                            uv_res = rname
                            break
                # Fallback: just find any texcoord resource
                if is_blend:
                    for rname in resolved:
                        if 'texcoord' in rname.lower():
                            uv_res = rname
                            break

        # Fall back to hash/prefix matching (3Dmigoto format)
        if not pos_res or pos_res not in resolved:
            # Haruspex/3dmigoto mods name resources "<Mesh>Position" and IBs
            # "<Mesh>A.ib" / "<Mesh>B.ib"; strip the component suffix (A/B) and
            # the IB marker so "PearlBIB" resolves to "PearlPosition".
            ib_clean = ib_name.replace('Resource', '').replace('_', '')
            import re as _re
            hash_match = _re.search(r'[0-9a-f]{8}', ib_clean.lower())
            if hash_match:
                ib_hash = hash_match.group()
            else:
                ib_hash = ib_clean
                for suffix in ['Component1', 'Component2', 'Component3', 'CS']:
                    ib_hash = ib_hash.replace(suffix, '')
                for suffix in ('BIB', 'AIB', 'IB'):
                    if ib_hash.upper().endswith(suffix) and len(ib_hash) > len(suffix):
                        ib_hash = ib_hash[:-len(suffix)]
                        break
                ib_hash = ib_hash.lower()

            def _find_sibling_streams(prefix):
                """Position/Texcoord resources sharing the IB prefix."""
                pos_found = uv_found = None
                lower_prefix = prefix.lower()
                for rname in resolved:
                    rlower = rname.lower().replace('_', '')
                    if 'position' not in rlower and 'texcoord' not in rlower:
                        continue
                    r_clean = rname.replace('Resource', '').replace('Position', '') \
                        .replace('Texcoord', '').replace('CS', '').replace('_', '').lower()
                    if r_clean.startswith(lower_prefix):
                        if 'position' in rlower and pos_found is None:
                            pos_found = rname
                        elif 'texcoord' in rlower and uv_found is None:
                            uv_found = rname
                return pos_found, uv_found

            def _guess_pos_stride(rname):
                r = _resolve_lookup(resolved, rname)
                return r.get('stride', 0) if r else 0

            found_pos, found_uv = _find_sibling_streams(ib_hash)
            if found_pos and _guess_pos_stride(found_pos) in (12, 16, 24, 28, 32, 40, 48, 52, 64):
                pos_res = found_pos
                uv_res = found_uv

            if not (pos_res and uv_res):
                pos_res = None
                uv_res = None
                mesh_parts = ['head', 'body', 'dress', 'hair', 'face', 'arm', 'leg', 'foot', 'hand', 'tail', 'hat', 'skirt', 'heel']

                # Try matching with progressively shorter prefixes
                search_key = ib_hash
                for _ in range(3):
                    for rname in resolved:
                        rlower = rname.lower().replace('_', '')
                        if 'position' in rlower or 'texcoord' in rlower:
                            # Extract the component prefix from resource name
                            r_clean = rname.replace('Resource', '').replace('Position', '').replace('Texcoord', '').replace('CS', '').replace('_', '').lower()
                            # Check if IB prefix matches resource prefix
                            if search_key and r_clean.startswith(search_key):
                                if 'position' in rlower:
                                    pos_res = rname
                                else:
                                    uv_res = rname
                    if pos_res and uv_res:
                        break
                    # Strip mesh part and retry
                    for part in sorted(mesh_parts, key=len, reverse=True):
                        if search_key.endswith(part) and len(search_key) > len(part):
                            search_key = search_key[:-len(part)]
                            break
                    else:
                        break

        positions = []
        if pos_res and _resolve_lookup(resolved, pos_res):
            r = _resolve_lookup(resolved, pos_res)
            positions = read_positions(r['path'], r.get('stride') or 40, mirror_x=mirror_x, mirror_y=mirror_y, mirror_z=mirror_z, rot_x=rot_x, rot_y=rot_y, rot_z=rot_z, scale=scale)

        uvs = []
        if uv_res and _resolve_lookup(resolved, uv_res):
            r = _resolve_lookup(resolved, uv_res)
            # Game-specific UV format override
            effective_uv_fmt = uv_format
            if game_format == 'ww':
                # Wuthering Waves: UV is in TexCoord buffer, stride 16, half-float @0
                if r and r['stride'] == 16:
                    effective_uv_fmt = 'hf0'
            # Endfield has no fixed layout: components use stride 8/12/20 with
            # float32 UVs or non-contiguous uint16 pairs, so let the detector
            # decide (it is now mesh-aware and robust for stride<=12).
            if game_format == 'ef':
                # EFIME tools store the raw float32 pair; still fall back if
                # that layout is checked out (some tool versions differ).
                uvs = read_uvs(r['path'], r['stride'], uv_format='f32_0',
                               positions=positions, indices=indices)
                if not uvs or _uvs_degenerate(uvs):
                    uvs = read_uvs(r['path'], r['stride'], uv_format='auto',
                                   positions=positions, indices=indices)
            else:
                uvs = read_uvs(r['path'], r['stride'], uv_format=effective_uv_fmt,
                               positions=positions, indices=indices,
                               allow_tiled=(game_format == 'apmi'))
            if not uvs or _uvs_degenerate(uvs):
                alt = _find_alt_texcoord_stream(uv_res, resolved)
                if alt:
                    alt_r = _resolve_lookup(resolved, alt)
                    print(f"  [Migoto] UV: '{uv_res}' gave bad UVs, retrying with {alt}")
                    alt_uvs = read_uvs(alt_r['path'], alt_r['stride'],
                                       uv_format='auto', positions=positions,
                                       indices=indices,
                                       allow_tiled=(game_format == 'apmi'))
                    if alt_uvs and not _uvs_degenerate(alt_uvs):
                        uvs = alt_uvs
                        uv_res = alt

        # Read blend weights
        # Strategy: look for blend buffer by name first (most reliable), then by slot
        blend_res = None
        blend_offset = 0  # byte offset within stride for blend data (EF has UV+blend in same buffer)
        blend_stride_override = 0  # override stride for blend portion only
        if apmi_dc is not None:
            blend_res = apmi_dc.get('blend_resource')

        # Special case: Endfield blend data
        # EF components have a dedicated "*-Blend.buf" (uint16 weights +
        # uint16 bone indices). Prefer it over poking at the vertex streams.
        ef_blend_named = None
        if game_format == 'ef':
            ef_blend_named = _find_ef_blend_resource(ib_name, resolved)
            if ef_blend_named:
                print(f"  [Migoto] Blend: EF member buffer = {ef_blend_named}")
            elif not blend_res and vb_info.get('vb2') and _resolve_lookup(resolved, vb_info['vb2']):
                # Older EFMI mods have no separate *Blend resource: slot vb2
                # (R16G16B16A16_UNORM / stride 16) is the weight + bone buffer.
                blend_res = vb_info['vb2']
                print(f"  [Migoto] Blend: EF VB2 weight buffer = {blend_res}")

        # EF uses VB0/VB1/VB2 with varying strides per component.
        # No explicit blend buffer in INI - must find it by analyzing binary data.
        # Strategy: check each VB's "extra" bytes (NOT at offset 0 which is position/UV)
        if game_format == 'ef' and not blend_res and not ef_blend_named:
            best_blend = None
            best_score = 0
            for vb_key in ['vb0', 'vb1', 'vb2']:
                vb_res = vb_info.get(vb_key)
                if not vb_res or not _resolve_lookup(resolved, vb_res):
                    continue
                r = _resolve_lookup(resolved, vb_res)
                s = r.get('stride', 0)
                if s < 4:
                    continue
                # Skip offset 0 (position data) - only check "extra" bytes
                # VB0: position is 12 bytes, so start at offset 12
                # VB1: UV is 8 bytes, so start at offset 8
                # VB2: start at offset 0 (might be all blend data)
                min_offset = 0
                if vb_key == 'vb0':
                    min_offset = 12  # skip position float32×3
                elif vb_key == 'vb1':
                    min_offset = 8   # skip UV float32×2
                for offset in range(min_offset, s, 4):  # step by 4 for float32 alignment
                    if offset >= s:
                        continue
                    blend_bytes = s - offset
                    if blend_bytes < 2:
                        continue
                    # Quick test: read first 200 vertices and score how "blend-like" the data is
                    try:
                        with open(r['path'], 'rb') as tf:
                            test_data = tf.read()
                        test_n = min(200, len(test_data) // s)
                        bone_like = 0
                        has_variety = set()
                        for ti in range(test_n):
                            toff = ti * s + offset
                            vert_has_bone = False
                            for tj in range(min(blend_bytes, 8)):  # check up to 8 bytes
                                if toff + tj >= len(test_data):
                                    break
                                b = test_data[toff + tj]
                                if 0 < b <= 200:
                                    vert_has_bone = True
                                    has_variety.add(b)
                            if vert_has_bone:
                                bone_like += 1
                        score = bone_like * min(len(has_variety), 50)
                        if score > best_score:
                            best_score = score
                            best_blend = (vb_res, offset, min(blend_bytes, 8))
                            print(f"  [Migoto] Blend: EF candidate {vb_key} offset={offset} bytes={min(blend_bytes,8)} bone_like={bone_like}/{test_n} variety={len(has_variety)} score={score}")
                    except Exception:
                        pass
            if best_blend and best_score > 100:
                blend_res, blend_offset, blend_stride_override = best_blend
                print(f"  [Migoto] Blend: EF selected {blend_res} (offset={blend_offset}, stride={blend_stride_override})")
            else:
                print(f"  [Migoto] Blend: EF no suitable blend buffer found (best_score={best_score})")

        # 1. Check additional VB slots (vb3+) for buffers named 'blend' or 'weight'
        if vb_info.get('vbs'):
            for vb_key in sorted(vb_info['vbs'].keys()):
                vb_res_name = vb_info['vbs'][vb_key]
                if not vb_res_name or not _resolve_lookup(resolved, vb_res_name):
                    continue
                rl = vb_res_name.lower()
                if 'blend' in rl or 'weight' in rl:
                    blend_res = vb_res_name
                    print(f"  [Migoto] Blend: found by name in {vb_key} = {vb_res_name}")
                    break

        # 2. Check vb1/vb2 for blend by name
        if not blend_res:
            for candidate in [vb_info.get('vb2'), vb_info.get('vb1')]:
                if candidate and _resolve_lookup(resolved, candidate):
                    cl = candidate.lower()
                    if 'blend' in cl or 'weight' in cl:
                        blend_res = candidate
                        print(f"  [Migoto] Blend: found by name in vb1/vb2 = {candidate}")
                        break

        # 3. Search all resolved resources for blend by name (XXMI/ZZZ format)
        if not blend_res:
            ib_clean = ib_name.replace('Resource', '').replace('IB', '').replace('AIB', '').replace('BIB', '').replace('_', '').lower()
            for rname in resolved:
                rl = rname.lower()
                if 'blend' in rl:
                    r_clean = rname.replace('Resource', '').replace('Blend', '').replace('CS', '').replace('_', '').lower()
                    if ib_clean.startswith(r_clean) or r_clean.startswith(ib_clean):
                        blend_res = rname
                        print(f"  [Migoto] Blend: found by name matching: {rname}")
                        break
            if not blend_res:
                for rname in resolved:
                    rl = rname.lower()
                    if ('blend' in rl or 'weight' in rl) and 'cs' not in rl:
                        blend_res = rname
                        print(f"  [Migoto] Blend: found by generic fallback: {rname}")
                        break

        # 4. Check additional VB slots by stride (less reliable, only for WW/EF)
        if not blend_res and vb_info.get('vbs'):
            for vb_key in sorted(vb_info['vbs'].keys()):
                vb_res_name = vb_info['vbs'][vb_key]
                if not vb_res_name or not _resolve_lookup(resolved, vb_res_name):
                    continue
                rl = vb_res_name.lower()
                if 'texcoord' in rl or 'position' in rl:
                    continue
                br = _resolve_lookup(resolved, vb_res_name)
                if br:
                    s = br.get('stride', 0)
                    if s in (8, 12, 16, 32, 48, 64):
                        blend_res = vb_res_name
                        print(f"  [Migoto] Blend: found by stride {s} in {vb_key} = {vb_res_name}")
                        break

        # 5. Last resort: for WW/EF, search all resolved resources by stride
        # Skip for EF if special case already found blend in VB1
        if not blend_res and game_format in ('ww', 'ef'):
            used_res = set()
            if pos_res: used_res.add(pos_res)
            if uv_res: used_res.add(uv_res)
            for rname, rdata in resolved.items():
                if rname in used_res:
                    continue
                rl = rname.lower()
                if 'position' in rl or 'texcoord' in rl or 'index' in rl:
                    continue
                s = rdata.get('stride', 0)
                if s in (8, 12, 16, 32, 48, 64):
                    blend_res = rname
                    print(f"  [Migoto] Blend: last resort stride match: {rname} (stride={s})")
                    break

        # 6. If still not found for WW/EF, try to find ANY buffer not yet used
        if not blend_res and game_format in ('ww', 'ef'):
            used_res = set()
            if pos_res: used_res.add(pos_res)
            if uv_res: used_res.add(uv_res)
            for rname in resolved:
                if rname in used_res:
                    continue
                rl = rname.lower()
                if 'index' in rl:
                    continue
                blend_res = rname
                print(f"  [Migoto] Blend: unused resource fallback: {rname}")
                break

        blend_weights = []
        if game_format == 'apmi' and blend_res and _resolve_lookup(resolved, blend_res):
            r = _resolve_lookup(resolved, blend_res)
            mode = apmi_dc.get('apmi_mode') if apmi_dc else None
            if mode == 'world':
                blend_weights = read_apmi_world_weights(r['path'])
            elif mode == 'tools':
                blend_weights = read_apmi_tools_weights(r['path'], len(positions))
            else:
                blend_weights = read_blend_weights(r['path'], r.get('stride') or 32)
            print(f"  [Migoto] Blend: APMI {mode} {blend_res} ({len(blend_weights)} verts)")
        elif game_format == 'ef' and (blend_res or ef_blend_named) and _resolve_lookup(resolved, blend_res or ef_blend_named):
            ef_used = blend_res or ef_blend_named
            r = _resolve_lookup(resolved, ef_used)
            blend_weights = read_ef_blend_weights(r['path'], r.get('stride') or 16)
            if not blend_weights:
                print("  [Migoto] Blend: EF uint16 layout not detected, "
                      "trying generic reader")
                fallback_stride = r.get('stride') or 16
                blend_weights = read_blend_weights(r['path'], fallback_stride)
            if blend_weights:
                non_empty = sum(1 for v in blend_weights if v)
                print(f"  [Migoto] Blend: {ef_used} "
                      f"({len(blend_weights)} verts, {non_empty} weighted)")
        elif blend_res and _resolve_lookup(resolved, blend_res):
            r = _resolve_lookup(resolved, blend_res)
            actual_stride = blend_stride_override if blend_stride_override > 0 else r['stride']
            print(f"  [Migoto] Blend: reading {blend_res} (stride={actual_stride}, offset={blend_offset}, path={r['path']})")
            if game_format == 'ww' and actual_stride in (8, 16):
                blend_weights = read_ww_blend_weights(r['path'], actual_stride)
                print(f"  [Migoto] Blend WW: R8_UINT layout, {actual_stride // 2} influences")
            else:
                blend_weights = read_blend_weights(r['path'], actual_stride, byte_offset=blend_offset)
            if blend_weights:
                print(f"  [Migoto] Blend: {blend_res} ({len(blend_weights)} verts, stride={actual_stride})")
            else:
                print(f"  [Migoto] Blend: {blend_res} returned empty weights!")
        else:
            print(f"  [Migoto] Blend: NOT FOUND for {ib_name} (game_format={game_format})")

        # Endfield: local bone ids -> global merged-skeleton ids
        if game_format == 'ef' and blend_weights:
            offset, remap = ef_component_bone_offset(ib_name, ini_path, resolved,
                                                     ef_offsets, ef_remaps)
            fixed = []
            for vert in blend_weights:
                if not vert:
                    fixed.append(vert)
                    continue
                conv = []
                for bone, weight in vert:
                    gid = bone
                    if remap and 0 <= bone < len(remap):
                        gid = remap[bone]
                    gid += offset
                    conv.append((gid, weight))
                fixed.append(conv)
            blend_weights = fixed
            print(f"  [Migoto] Blend EF: bone ids offset +{offset}"
                  f"{', LOD1 remap applied' if remap else ''}")

        mesh_data[ib_name] = {
            'positions': positions,
            'uvs': uvs,
            'indices': indices,
            'blend_weights': blend_weights,
        }

        print(f"  IB: {ib_name} -> pos={pos_res} ({len(positions)} verts), uv={uv_res} ({len(uvs)} uvs), idx={len(indices)}")

    return mesh_data


# Texture type classification keywords
TEX_TYPE_KEYWORDS = {
    'diffuse': ['diffuse', 'basecolor', 'base_color', 'albedo', 'color'],
    'lightmap': ['lightmap', 'light_map', 'specular', 'spec', 'roughness'],
    'normal': ['normal', 'normalmap', 'normal_map'],
    'shadow': ['shadow', 'ao', 'ambient_occlusion'],
    'fx': ['fx', 'emission', 'emissive', 'glow', 'stockingmap', 'stocking', 'materialmap'],
    'alpha': ['alpha', 'transparency', 'opacity', 'mask'],
}


_TEX_SUFFIX_TYPES = {
    'd': 'diffuse', 'diff': 'diffuse', 'diffuse': 'diffuse', 'albedo': 'diffuse',
    'color': 'diffuse', 'col': 'diffuse', 'basecolor': 'diffuse', 'bc': 'diffuse',
    'n': 'normal', 'nm': 'normal', 'norm': 'normal', 'normal': 'normal',
    'normalmap': 'normal',
    'l': 'lightmap', 'lm': 'lightmap', 'light': 'lightmap', 'lightmap': 'lightmap',
    'm': 'fx', 'materialmap': 'fx',
    'a': 'alpha', 'alpha': 'alpha', 'mask': 'alpha',
}

# 3Dmigoto convention: a single trailing capital letter is the map type
_CAMEL_CODE_TYPES = {'d': 'diffuse', 'n': 'normal', 'l': 'lightmap',
                     'm': 'fx', 'z': 'shadow'}


def classify_texture(filepath_or_name):
    """Classify texture type from filename or resource name.

    Suffix tokens win over substring keywords: "normal_D.dds" is a Diffuse of
    the normal form, not a NormalMap, and "ResourceCustomSharedL" is a LightMap.
    """
    name = os.path.basename(filepath_or_name or '')
    if not name:
        return 'unknown'
    stem = os.path.splitext(name)[0]

    # Separator-delimited suffix ("Body normal.dds", "shared_L.dds")
    sep_tokens = [t.lower() for t in re.split(r'[^A-Za-z0-9]+', stem) if t]
    if len(sep_tokens) > 1:
        suffix_type = _TEX_SUFFIX_TYPES.get(sep_tokens[-1])
        if suffix_type:
            return suffix_type

    # CamelCase single-letter code ("ResourceCustomNormalD")
    camel_tokens = [t for t in re.split(r'[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])', stem) if t]
    if len(camel_tokens) > 1 and len(camel_tokens[-1]) == 1:
        code_type = _CAMEL_CODE_TYPES.get(camel_tokens[-1].lower())
        if code_type:
            return code_type

    name_lower = name.lower()
    for tex_type, keywords in TEX_TYPE_KEYWORDS.items():
        for kw in keywords:
            if kw in name_lower:
                return tex_type
    return 'unknown'


# ============================================================
# Texture function classification (diffuse / normal / lightmap / ...)
# ============================================================
# Evidence sources, strongest first:
#   1. resource name declared by the INI   (ResourceBodyD, ResourceMakeup.Lips)
#   2. file name                            (CitlaliBodyLightMap.dds, shared_L.dds)
#   3. parent folder                        (textures/lightmap/Base.dds)
#   4. DDS header format + pixel statistics (for hash-named files)
# Each source votes with a weight, the winning type is returned together with
# the source that decided it, so the UI can show "LIGHT" plus a confidence.

_TEX_TYPE_LABELS = {
    'diffuse': '基础 DIFFUSE',
    'normal': '法线 NORMAL',
    'lightmap': '光照 LIGHT',
    'materialmap': '材质/通道 MASK',
    'fx': '特效 FX',
    'alpha': '透明 ALPHA',
    'outline': '描边 OUTLINE',
    'shadow': '阴影 AO',
    'unknown': '未分类',
}

_TEX_TYPE_SHORT = {
    'diffuse': 'DIFF',
    'normal': 'NORM',
    'lightmap': 'LIGHT',
    'materialmap': 'MASK',
    'fx': 'FX',
    'alpha': 'ALPHA',
    'outline': 'OUTLINE',
    'shadow': 'AO',
    'unknown': '?',
}

# order used when two types score the same
_TEX_TYPE_ORDER = ['diffuse', 'normal', 'lightmap', 'materialmap', 'fx', 'alpha',
                   'outline', 'shadow', 'unknown']

# multi-character words, matched against whole tokens
_TEX_TYPE_WORDS = {
    'diffuse': {'diffuse', 'diff', 'basecolor', 'albedo', 'color', 'colour',
                'basecolor', 'bc', 'base'},
    'normal': {'normal', 'normalmap', 'nm', 'norm', 'nrm'},
    'lightmap': {'lightmap', 'light', 'lm'},
    'materialmap': {'materialmap', 'material', 'mask', 'channel', 'masks'},
    'fx': {'fx', 'emissive', 'emission', 'glow', 'wenginefx', 'wengine',
           'stockings', 'stockingmap', 'matcap'},
    'alpha': {'alpha', 'opacity', 'transparency', 'trans'},
    'outline': {'outline', 'outlinehair', 'edge'},
    'shadow': {'ao', 'shadow', 'ambientocclusion'},
}

# DDS compression tags are not semantic texture types.  Names such as
# "01-2-BC7_UNORM_SRGB" used to produce a "bc" token which matched the
# diffuse abbreviation "bc" and hid a BC5 normal map.
_TEX_FORMAT_TOKENS = {
    'bc', 'bc1', 'bc2', 'bc3', 'bc4', 'bc5', 'bc6', 'bc7',
    'dxt', 'dxt1', 'dxt2', 'dxt3', 'dxt4', 'dxt5',
    'unorm', 'snorm', 'srgb', 'linear',
}

# suffix codes (last token only)
_TEX_CODE_TYPES = {
    'd': 'diffuse', 'diff': 'diffuse', 'bc': 'diffuse',
    'n': 'normal', 'nm': 'normal',
    'l': 'lightmap', 'lm': 'lightmap',
    'm': 'materialmap', 'mm': 'materialmap',
    'a': 'alpha', 'ao': 'shadow', 'z': 'shadow',
}

# folder names that give away the map type
_TEX_DIR_TYPES = {
    'lightmap': 'lightmap', 'lightmaps': 'lightmap',
    'normalmap': 'normal', 'normalmaps': 'normal', 'normal': 'normal',
    'materialmap': 'materialmap', 'materialmaps': 'materialmap',
    'mask': 'materialmap', 'masks': 'materialmap',
    'diffuse': 'diffuse', 'albedo': 'diffuse', 'basecolor': 'diffuse',
    'alpha': 'alpha', 'opacity': 'alpha',
    'fx': 'fx', 'emissive': 'fx', 'wenginefx': 'fx',
    'outline': 'outline',
}

_TEX_TYPE_CACHE = None
_TEX_TYPE_CACHE_VERSION = 3
_TEX_TYPE_DIRTY = False


def _split_name_tokens(text):
    """Split a file / resource name into lowercase tokens (camelCase aware).

    "SparxieBodyALightMap" -> ['sparxie', 'body', 'a', 'light', 'map']
    """
    base = os.path.splitext(os.path.basename(text or ''))[0]
    tokens = []
    for chunk in re.split(r'[^A-Za-z0-9]+', base):
        for m in re.finditer(r'[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+', chunk):
            tokens.append(m.group(0).lower())
    return tokens


def type_from_name(name):
    """Guess the map type from a file or resource name, or None."""
    if not name:
        return None
    stem = os.path.splitext(os.path.basename(name))[0]
    # separator-delimited suffix ("Body_L", "normal_D", "shared L")
    sep_tokens = [t for t in re.split(r'[^A-Za-z0-9]+', stem) if t]
    if len(sep_tokens) > 1:
        last = sep_tokens[-1].lower()
        if len(last) <= 2 and last in _TEX_CODE_TYPES:
            return _TEX_CODE_TYPES[last]
    # CamelCase trailing code: only the 3Dmigoto letters, never "A"/"B"
    # (SparxieBodyA is a body variant, not an alpha mask)
    camel_tokens = _split_name_tokens(name)
    if len(camel_tokens) > 1 and len(camel_tokens[-1]) == 1:
        code = camel_tokens[-1]
        if code in ('d', 'n', 'l', 'm', 'z'):
            return _TEX_CODE_TYPES[code]
    for tok in camel_tokens:
        if tok in _TEX_FORMAT_TOKENS:
            continue
        for tex_type, words in _TEX_TYPE_WORDS.items():
            if tok in words:
                return tex_type
    return None


def type_from_folder(path):
    """Guess the map type from the parent folder names, or None."""
    if not path:
        return None
    parts = path.replace('\\', '/').split('/')[:-1]
    for part in reversed(parts):
        found = _TEX_DIR_TYPES.get(part.lower())
        if found:
            return found
    return None


def _type_cache_path():
    import tempfile
    temp_dir = os.path.join(tempfile.gettempdir(), 'migoto_tex')
    os.makedirs(temp_dir, exist_ok=True)
    return os.path.join(temp_dir, 'tex_types.json')


def _load_type_cache():
    global _TEX_TYPE_CACHE
    if _TEX_TYPE_CACHE is None:
        _TEX_TYPE_CACHE = {}
        try:
            import json
            with open(_type_cache_path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Old caches were written with a different rule set: drop them.
            if isinstance(data, dict) and data.get('v') == _TEX_TYPE_CACHE_VERSION:
                files = data.get('files')
                if isinstance(files, dict):
                    _TEX_TYPE_CACHE = files
        except Exception:
            _TEX_TYPE_CACHE = {}
    return _TEX_TYPE_CACHE


def _save_type_cache():
    global _TEX_TYPE_DIRTY
    if not _TEX_TYPE_DIRTY:
        return
    try:
        import json
        with open(_type_cache_path(), 'w', encoding='utf-8') as f:
            json.dump({'v': _TEX_TYPE_CACHE_VERSION, 'files': _TEX_TYPE_CACHE or {}}, f)
        _TEX_TYPE_DIRTY = False
    except Exception:
        pass


def _probe_texture_uncached(filepath):
    """Inspect a texture file itself. Returns {'type', 'source', 'conf'} or None."""
    # 1) DDS header (cheap, no pixels needed)
    fmt = check_dds_format(filepath) if filepath.lower().endswith('.dds') else None
    if fmt in (83, 84):  # BC5_UNORM / BC5_SNORM: two-channel = normal map
        return {'type': 'normal', 'source': 'fmt:BC5', 'conf': 0.95}
    if fmt in (61, 49, 80, 81):  # R8 / R8G8 / BC4: single channel = mask
        return {'type': 'alpha', 'source': 'fmt:1ch', 'conf': 0.8}
    color_fmt = fmt in (71, 72, 74, 75, 77, 78, 85, 87, 88, 91, 93, 95, 96,
                        98, 99, 28, 29)

    # 2) pixel statistics on a small downscale
    try:
        from PIL import Image as PILImage
        import numpy as np
        img = PILImage.open(filepath)
        img.load()
        small = img.convert('RGBA').resize((64, 64), PILImage.BILINEAR)
        a = np.asarray(small, dtype=np.float32) / 255.0
        r, g, b, al = a[..., 0], a[..., 1], a[..., 2], a[..., 3]
        rgb = a[..., :3]
        colorfulness = float(np.mean(rgb.max(axis=-1) - rgb.min(axis=-1)))
        blue = float(b.mean() - max(r.mean(), g.mean()))
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        lum_std = float(lum.std())
        alpha_zero = float((al < 0.04).mean())
        q = (rgb * 7).round().astype(np.int16)
        uniq = len({tuple(v) for v in q.reshape(-1, 3)})
    except Exception:
        # Pillow cannot decode every DXGI format; the header still tells us it
        # is a colour format, which is weak evidence for "diffuse".
        if color_fmt:
            return {'type': 'diffuse', 'source': 'fmt:color', 'conf': 0.45}
        return None

    stats = {'alpha_zero': alpha_zero, 'colorfulness': colorfulness,
             'lum_std': lum_std, 'uniq': uniq}
    if blue > 0.35 and colorfulness > 0.35:
        return {'type': 'normal', 'source': 'px:blue', 'conf': 0.8, **stats}
    # Game light maps bake shading into the RG channels (yellow/green look),
    # material masks pack channel data the same way; light maps are far more
    # common in these mod packs, so that is the safer label.
    if colorfulness > 0.35 and blue < -0.35:
        return {'type': 'lightmap', 'source': 'px:channels', 'conf': 0.55, **stats}
    if alpha_zero > 0.9 or uniq <= 3:
        return {'type': 'alpha', 'source': 'px:mask', 'conf': 0.7, **stats}
    if colorfulness < 0.05 and lum_std < 0.05:
        return {'type': 'alpha', 'source': 'px:flat', 'conf': 0.6, **stats}
    return {'type': 'diffuse', 'source': 'px:color', 'conf': 0.5, **stats}


def probe_texture_type(filepath, use_cache=True):
    """Classify a texture from its own bytes (cached by path+size+mtime)."""
    global _TEX_TYPE_DIRTY
    if not filepath or not os.path.isfile(filepath):
        return None
    key = os.path.normcase(os.path.abspath(filepath))
    cache = _load_type_cache() if use_cache else {}
    try:
        st = os.stat(filepath)
        sig = f'{st.st_size}:{int(st.st_mtime)}'
    except OSError:
        return None
    hit = cache.get(key)
    if hit and hit.get('sig') == sig:
        return hit.get('result')
    result = _probe_texture_uncached(filepath)
    if result is not None and use_cache:
        cache[key] = {'sig': sig, 'result': result}
        _TEX_TYPE_DIRTY = True
        _save_type_cache()
    return result


def classify_texture_ex(name, path=None, resource_names=(), probe=False):
    """Classify a texture using all available evidence.

    Returns (type, source, confidence). Sources: 'resource', 'name', 'folder',
    'fmt:BC5', 'px:*', '' when nothing could be decided.
    """
    scores = {}

    def _vote(tex_type, source, weight):
        if not tex_type:
            return
        entry = scores.setdefault(tex_type, {'w': 0.0, 'src': source})
        entry['w'] += weight
        if weight > entry.get('best', 0):
            entry['best'] = weight
            entry['src'] = source

    for res in resource_names or ():
        _vote(type_from_name(res), 'resource', 4.0)
    _vote(type_from_name(name or ''), 'name', 3.0)
    if path:
        _vote(type_from_folder(path), 'folder', 2.5)
        # Only spend time on the pixels when the metadata said nothing
        if probe and not scores:
            info = probe_texture_type(path)
            if info:
                _vote(info['type'], info['source'], 1.5)

    if not scores:
        return 'unknown', '', 0.0

    def _rank(item):
        tex_type, data = item
        order = _TEX_TYPE_ORDER.index(tex_type) if tex_type in _TEX_TYPE_ORDER else 99
        return (data['w'], -order)

    best_type, best = max(scores.items(), key=_rank)
    conf = {4.0: 0.95, 3.0: 0.9, 2.5: 0.8}.get(best['best'], 0.6)
    return best_type, best['src'], conf


def clear_texture_type_cache():
    """Forget every cached texture-type probe (used by tests / tools)."""
    global _TEX_TYPE_CACHE, _TEX_TYPE_DIRTY
    _TEX_TYPE_CACHE = {}
    _TEX_TYPE_DIRTY = True
    _save_type_cache()


# ============================================================
# Texture discovery / catalog
# ============================================================
# A mod folder is rarely flat: the INI may live in "resources/", the model
# textures may live in "Textures/" next to the INI, in the parent folder
# ("Denia interface/mod.ini" + "../Textures" + "../img.ini") or in nested
# sub folders ("textures/head/Base.dds").  The catalog below builds one
# picture of every texture the INI family actually references, resolves the
# real file on disk (case-insensitive, name-only fallback) and produces a
# clean DDS-only list for the UI.

TEXTURE_EXTS = ('.dds', '.png', '.jpg', '.jpeg', '.tga', '.bmp')

# Folder names that hold menu/toggle/UI art, never model textures
_GUI_DIR_NAMES = {
    'toggles', 'toggle', 'res_gui', 'gui', 'ui', 'menu', 'buttonui',
    'buttons', 'icons', 'icon', 'gui_res',
}

# File name fragments that mark menu/UI art
_GUI_NAME_KEYWORDS = (
    'menu', 'slot', 'hover', 'button', 'icon', 'logo', 'preview',
    'background', 'title', 'progress', 'cursor', 'font', 'tooltip',
)

# Folder names that indicate "the INI sits inside a sub folder of the mod"
_SUBFOLDER_HINTS = {
    'resources', 'resource', 'meshes', 'mesh', 'textures', 'texture',
    'tex', 'char', 'chars', 'models', 'model', 'data', 'bin',
}

# Safety cap so a badly chosen mod root (e.g. the Desktop) cannot stall import
_MAX_SCAN_FILES = 40000


def _ext_of(path):
    return os.path.splitext(path)[1].lower()


def is_texture_file(path):
    """True for files with a recognised image extension."""
    return _ext_of(path) in TEXTURE_EXTS


def is_gui_texture(path):
    """True for menu / toggle / UI images (not model textures)."""
    if not path:
        return False
    norm = path.replace('\\', '/').lower()
    parts = norm.split('/')
    if any(p in _GUI_DIR_NAMES for p in parts[:-1]):
        return True
    stem = os.path.splitext(parts[-1])[0]
    return any(kw in stem for kw in _GUI_NAME_KEYWORDS)


def detect_mod_root(ini_dir):
    """Return the mod root folder for an INI directory.

    Climbs one level up when the INI sits in a sub folder (resources/,
    Meshes/, ...) or when the parent folder clearly belongs to the same mod
    (it holds a shared Textures folder or a texture INI such as img.ini).
    That is what lets "Denia interface/mod.ini" see the shared
    "../Textures" plus the sibling "Denia liber/Textures" sets.
    """
    ini_dir = os.path.abspath(ini_dir)
    parent = os.path.dirname(ini_dir)
    if not parent or parent == ini_dir:
        return ini_dir
    try:
        siblings = os.listdir(parent)
    except OSError:
        return ini_dir
    if os.path.basename(ini_dir).lower() in _SUBFOLDER_HINTS:
        return parent
    # The parent counts as the mod root when it carries the mod's shared
    # texture folder or a texture INI (WWMI splits mod.ini / img.ini that way).
    has_tex_dir = any(os.path.isdir(os.path.join(parent, s)) and
                      s.lower() in ('textures', 'texture', 'tex') for s in siblings)
    has_tex_ini = any(os.path.isfile(os.path.join(parent, s)) and
                      s.lower() in ('img.ini', 'textures.ini', 'tex.ini') for s in siblings)
    if has_tex_dir or has_tex_ini:
        return parent
    return ini_dir


def build_file_index(roots, max_depth=4):
    """Index every file under roots: {relative_lower: path} and {name_lower: path}."""
    rel_index = {}
    name_index = {}
    count = 0
    for root in roots:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip('\\/').count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.rstrip('\\/').count(os.sep) - base_depth
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in ('__pycache__', '.git', '.svn')]
            if depth >= max_depth:
                dirnames[:] = []
            for f in filenames:
                fp = os.path.join(dirpath, f)
                rel = os.path.relpath(fp, root).replace('\\', '/').lower()
                rel_index.setdefault(rel, fp)
                name_index.setdefault(f.lower(), fp)
                count += 1
            if count >= _MAX_SCAN_FILES:
                print(f"  [Migoto] File index capped at {count} files under {root}")
                return rel_index, name_index
    return rel_index, name_index


def iter_related_ini_files(ini_path, mod_root=None):
    """The INI itself plus top-level INIs in its folder (and in the parent
    folder when the mod root is one level above).

    Parent-level INIs matter: WWMI mods often split mesh (mod.ini) and
    textures (img.ini) into two files, and the texture one may sit one
    folder above the mesh one.
    """
    ini_path = os.path.abspath(ini_path)
    ini_dir = os.path.dirname(ini_path)
    found = [ini_path]
    dirs = [ini_dir]
    if mod_root:
        mod_root = os.path.abspath(mod_root)
        if os.path.normcase(mod_root) != os.path.normcase(ini_dir):
            dirs.append(mod_root)
    else:
        parent = os.path.dirname(ini_dir)
        if parent and parent != ini_dir:
            dirs.append(parent)
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if not n.lower().endswith('.ini') or n.lower() == 'desktop.ini':
                continue
            fp = os.path.join(d, n)
            if os.path.isfile(fp) and fp not in found:
                found.append(fp)
    return found


def scan_ini_texture_refs(ini_files):
    """Collect texture resource definitions and texture-slot references.

    Returns (entries, sections):
      entries  - [{'resource', 'filename', 'ini', 'dir'}]
      sections - {section_lower: {'hash': h, 'refs': [resource_name, ...]}}
    """
    entries = []
    sections = {}
    for ini in ini_files:
        ini_dir = os.path.dirname(ini)
        current = None
        try:
            with open(ini, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith(';'):
                        continue
                    if s.startswith('[') and s.endswith(']'):
                        current = s[1:-1]
                        sections.setdefault(current.lower(),
                                            {'hash': None, 'refs': []})
                        continue
                    if '=' not in s or not current:
                        continue
                    key, val = s.split('=', 1)
                    key, val = key.strip(), val.strip()
                    info = sections[current.lower()]
                    key_lower = key.lower()
                    if key_lower == 'hash':
                        info['hash'] = val.lower()
                    elif key_lower == 'filename':
                        if current.lower().startswith('resource') and is_texture_file(val):
                            entries.append({
                                'resource': current,
                                'filename': val,
                                'ini': ini,
                                'dir': ini_dir,
                            })
                    elif key_lower == 'this' or key_lower.startswith('ps-t') \
                            or key_lower.startswith('cs-t'):
                        ref = val[4:].strip() if val.lower().startswith('ref ') else val
                        if ref.lower().startswith('resource'):
                            info['refs'].append(ref)
        except OSError:
            continue
    return entries, sections


def resolve_texture_file(filename, ini_dir, mod_root, rel_index, name_index):
    """Resolve an INI texture filename to a real path on disk."""
    if not filename:
        return None
    fn = filename.replace('\\', '/').strip()
    if not fn:
        return None
    for base in (ini_dir, mod_root):
        cand = os.path.normpath(os.path.join(base, fn))
        if os.path.isfile(cand):
            return cand
    low = fn.lower()
    if low in rel_index:
        return rel_index[low]
    base_name = os.path.basename(low)
    if base_name in name_index:
        return name_index[base_name]
    return None


def _module_tokens(text):
    """Split a resource / file name into lowercase word tokens."""
    base = os.path.splitext(os.path.basename(text or ''))[0]
    base = re.sub(r'^resource', '', base, flags=re.IGNORECASE)
    base = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', base)
    drop = {'resource', 'texture', 'tex', 'dds', 'diffuse', 'normalmap',
            'normal', 'lightmap', 'light', 'map', 'skin', 'base', 'the'}
    toks = [t for t in re.split(r'[^a-z0-9]+', base.lower()) if len(t) >= 3]
    return [t for t in toks if t not in drop]


def find_best_texture(path_hint, candidates):
    """Pick the texture whose path best matches a resource/section name."""
    hint_type = classify_texture(path_hint or '')
    hint_tokens = _module_tokens(path_hint)
    if not hint_tokens and hint_type == 'unknown':
        return None
    best, best_score = None, 0
    for fp in candidates:
        rel = fp.replace('\\', '/').lower()
        score = 0
        for tok in hint_tokens:
            if tok in rel:
                score += 2
        if hint_type != 'unknown' and classify_texture(fp) == hint_type:
            score += 3
        if score > best_score:
            best, best_score = fp, score
    return best if best_score >= 2 else None


def build_texture_catalog(ini_path, mod_root=None):
    """Build a complete texture picture for one mod INI family.

    Returned dict keys:
      mod_root   - folder used as the mod root (for relative paths / scans)
      ini_files  - every INI that was consulted
      resources  - [{'resource', 'filename', 'ini', 'dir', 'path'}]
      by_resource- {resource_lower: absolute_path}
      by_hash    - {texture_override_hash: absolute_path}
      components - {component_number: [absolute_path, ...]}
      list       - [{'path', 'category'}] clean texture list for the UI (DDS)
      paths      - [absolute_path, ...] same as list, flat
    """
    ini_path = os.path.abspath(ini_path)
    ini_dir = os.path.dirname(ini_path)
    mod_root = os.path.abspath(mod_root or detect_mod_root(ini_dir))

    roots = [mod_root]
    if os.path.normcase(ini_dir) != os.path.normcase(mod_root):
        roots.append(ini_dir)
    rel_index, name_index = build_file_index(roots)

    ini_files = iter_related_ini_files(ini_path, mod_root)
    entries, sections = scan_ini_texture_refs(ini_files)

    resources = []
    by_resource = {}
    for e in entries:
        rec = dict(e)
        rec['path'] = resolve_texture_file(e['filename'], e['dir'], mod_root,
                                           rel_index, name_index)
        resources.append(rec)
        if rec['path']:
            by_resource.setdefault(e['resource'].lower(), rec['path'])

    # Texture override hash -> replacement texture (diffuse refs ranked first)
    by_hash = {}
    for sec_lower, info in sections.items():
        h = info.get('hash')
        if not h:
            continue
        refs = [(ref, by_resource.get(ref.lower())) for ref in info.get('refs', [])]
        refs = [(ref, fp) for ref, fp in refs if fp]

        def _rank(item):
            t = classify_texture(item[0])
            return 0 if t == 'diffuse' else (2 if t in ('normal', 'lightmap', 'shadow') else 1)
        refs.sort(key=_rank)
        for _ref, fp in refs:
            if h not in by_hash:
                by_hash[h] = fp
            if _rank((_ref, fp)) == 0:
                by_hash[h] = fp
                break

    # Component number -> textures (WWMI/ZZMI name them "Components-3",
    # other authors use "TextureOverrideComponent3")
    components = {}
    for rec in resources:
        fp = rec['path']
        if not fp:
            continue
        low_name = rec['filename'].replace('\\', '/').lower()
        for m in re.finditer(r'components?-([0-9-]+)', low_name):
            for num in m.group(1).split('-'):
                if not num:
                    continue
                bucket = components.setdefault(int(num), [])
                if fp not in bucket:
                    bucket.append(fp)
    for sec_lower, info in sections.items():
        m = re.search(r'component\s*0*(\d+)', sec_lower)
        if not m:
            continue
        bucket = components.setdefault(int(m.group(1)), [])
        resolved_refs = [(ref, by_resource.get(ref.lower())) for ref in info.get('refs', [])]
        resolved_refs = [(ref, fp) for ref, fp in resolved_refs if fp]
        # Diffuse first, then unknown, normal/light maps last
        def _rank(item):
            t = classify_texture(item[0])
            return 0 if t == 'diffuse' else (2 if t in ('normal', 'lightmap', 'shadow') else 1)
        resolved_refs.sort(key=_rank)
        for _ref, fp in resolved_refs:
            if fp not in bucket:
                bucket.append(fp)

    # Drop component numbers that ended up with no texture at all
    components = {num: texs for num, texs in components.items() if texs}

    def _category(fp):
        try:
            rel = os.path.relpath(os.path.dirname(fp), mod_root)
        except ValueError:
            return 'external'
        return 'root' if rel in ('.', '') else rel.replace('\\', '/')

    def _add(target, seen, fp):
        if not fp or not os.path.isfile(fp) or is_gui_texture(fp):
            return
        key = os.path.normcase(os.path.abspath(fp))
        if key in seen:
            return
        seen.add(key)
        target.append({'path': fp, 'category': _category(fp)})

    referenced = []
    seen = set()
    for rec in resources:
        _add(referenced, seen, rec['path'])

    # Every texture file that physically sits in the mod folder tree. This
    # picks up textures the INIs never mention (alternate outfits, sibling
    # parts such as "Denia liber/Textures", unreferenced variants) so the
    # browser shows the complete set instead of only the referenced subset.
    scanned = []
    seen_scan = set()
    scan_count = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip('\\/').count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.rstrip('\\/').count(os.sep) - base_depth
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in ('__pycache__', '.git', 'meshes', 'hlsl')]
            if depth >= 4:
                dirnames[:] = []
            for f in sorted(filenames):
                scan_count += 1
                if is_texture_file(f):
                    _add(scanned, seen_scan, os.path.join(dirpath, f))
            if scan_count >= _MAX_SCAN_FILES:
                print(f"  [Migoto] Texture scan capped at {scan_count} files under {root}")
                break

    def _split(files):
        dds = [t for t in files if _ext_of(t['path']) == '.dds']
        other = [t for t in files if _ext_of(t['path']) != '.dds']
        return dds, other

    def _sortkey(t):
        return (t['category'] != 'root', t['category'].lower(),
                os.path.basename(t['path']).lower())

    def _in_texture_dir(path):
        parts = path.replace('\\', '/').lower().split('/')[:-1]
        return any(p in ('textures', 'texture', 'tex') for p in parts)

    ref_dds, ref_other = _split(referenced)
    scan_dds, scan_other = _split(scanned)
    # Unreferenced images inside a "Textures" folder are still shipped assets
    # (e.g. the author's extra jpg replacements); stray images sitting next to
    # the INI (credits photos, readme screenshots) are ignored.
    scan_other = [t for t in scan_other if _in_texture_dir(t['path'])]

    # Order: INI-referenced DDS -> INI-referenced other formats -> remaining
    # DDS in the folder -> remaining images inside Textures folders.
    groups = [ref_dds, ref_other, scan_dds, scan_other]
    if not any(groups):
        groups = [scan_dds or scan_other]

    listed = []
    seen_final = set()
    for group in groups:
        for t in sorted(group, key=_sortkey):
            key = os.path.normcase(os.path.abspath(t['path']))
            if key in seen_final:
                continue
            seen_final.add(key)
            listed.append(t)

    # ---- texture function classification ----
    res_names_by_path = {}
    for rec in resources:
        if rec['path']:
            key = os.path.normcase(os.path.abspath(rec['path']))
            res_names_by_path.setdefault(key, []).append(rec['resource'])

    import time as _time
    probe_budget = {'count': 0, 'seconds': 0.0,
                    'max_count': 256, 'max_seconds': 8.0}
    type_by_path = {}
    type_counts = {}
    for entry in listed:
        fp = entry['path']
        key = os.path.normcase(os.path.abspath(fp))
        allow_probe = (probe_budget['count'] < probe_budget['max_count'] and
                       probe_budget['seconds'] < probe_budget['max_seconds'])
        started = _time.time()
        tex_type, source, conf = classify_texture_ex(
            os.path.basename(fp), fp, res_names_by_path.get(key, ()),
            probe=allow_probe)
        if allow_probe:
            probe_budget['count'] += 1
            probe_budget['seconds'] += _time.time() - started
        entry['type'] = tex_type
        entry['type_source'] = source
        entry['type_conf'] = conf
        entry['type_label'] = _TEX_TYPE_LABELS.get(tex_type, tex_type)
        entry['type_short'] = _TEX_TYPE_SHORT.get(tex_type, '?')
        type_by_path[key] = tex_type
        type_counts[tex_type] = type_counts.get(tex_type, 0) + 1

    return {
        'ini_path': ini_path,
        'ini_dir': ini_dir,
        'mod_root': mod_root,
        'ini_files': ini_files,
        'resources': resources,
        'by_resource': by_resource,
        'by_hash': by_hash,
        'sections': sections,
        'components': components,
        'list': listed,
        'paths': [t['path'] for t in listed],
        'type_by_path': type_by_path,
        'type_counts': type_counts,
    }


def _texture_type_of_path(path, catalog):
    """Cached functional type for a texture path."""
    key = os.path.normcase(os.path.abspath(path))
    tex_type = catalog.get('type_by_path', {}).get(key)
    if tex_type:
        return tex_type
    tex_type, _src, _conf = classify_texture_ex(
        os.path.basename(path), path, (), probe=False)
    return tex_type


def _component_number(section):
    m = re.search(r'component\s*0*(\d+)', section or '', re.IGNORECASE)
    return int(m.group(1)) if m else None


def _fuzzy_texture_candidates(hint, paths, limit=6):
    """Textures whose names/paths resemble a section name, best first.

    Directory tokens count higher than file-name tokens: "SparxieHeadA" must
    prefer "textures/head/Base.dds" over "SparxieBodyADiffuse.dds".
    """
    hint_type = type_from_name(hint or '')
    tokens = _module_tokens(hint or '')
    if not tokens and not hint_type:
        return []
    scored = []
    for fp in paths:
        rel = fp.replace('\\', '/').lower()
        base = os.path.basename(rel)
        dirs = rel[:-len(base)] if base else rel
        score = 0
        for tok in tokens:
            if tok in dirs:
                score += 3
            elif tok in base:
                score += 2
        if hint_type and type_from_name(fp) == hint_type:
            score += 3
        if score >= 2:
            scored.append((score, fp))
    scored.sort(key=lambda item: -item[0])
    return [fp for _score, fp in scored[:limit]]


def _pick_diffuse(candidates, probe_limit=6):
    """Pick the most plausible base-colour texture among diffuse candidates.

    Opaque images win (a bunny-suit cut-out is a variant, not the default
    look); ties keep the candidate order, which already encodes priority.
    """
    if len(candidates) == 1:
        return candidates[0]
    best = None
    for index, fp in enumerate(candidates):
        score = -0.05 * index
        if index < probe_limit:
            info = probe_texture_type(fp)
            if info:
                alpha_zero = info.get('alpha_zero')
                if alpha_zero is not None:
                    if alpha_zero < 0.2:
                        score += 2.0
                    elif alpha_zero > 0.6:
                        score -= 1.5
        try:
            score += min(os.path.getsize(fp) / 1e8, 0.5)
        except OSError:
            pass
        if best is None or score > best[0]:
            best = (score, fp)
    return best[1] if best else candidates[0]


def _stem_without_type(name):
    """Tokens of a texture name with functional words removed."""
    extra = {'map', 'maps', 'tex', 'texture', 'textures'}
    return {t for t in _split_name_tokens(name)
            if t not in _TEX_CODE_TYPES and t not in extra and
            not any(t in words for words in _TEX_TYPE_WORDS.values())}


def _find_sibling_texture(diffuse_path, tex_type, paths, catalog=None):
    """Find the texture of another type that belongs to the same family.

    "SparxieBodyADiffuse.dds" -> "SparxieBodyALightMap.dds": same folder,
    same name except for the functional words.
    """
    if not diffuse_path:
        return None
    stem = _stem_without_type(os.path.basename(diffuse_path))
    if not stem:
        return None
    folder = os.path.dirname(diffuse_path)
    same_dir, other_dir = [], []
    for fp in paths:
        if os.path.normcase(fp) == os.path.normcase(diffuse_path):
            continue
        if catalog is not None:
            cand_type = _texture_type_of_path(fp, catalog)
        else:
            cand_type = type_from_name(fp)
        if cand_type != tex_type:
            continue
        if _stem_without_type(os.path.basename(fp)) != stem:
            continue
        (same_dir if os.path.normcase(os.path.dirname(fp)) ==
         os.path.normcase(folder) else other_dir).append(fp)
    ordered = same_dir + other_dir
    return ordered[0] if ordered else None


def _named_texture_group(dc, catalog):
    """Maps a draw section to sibling texture overrides by their full name.

    GIMI writes the material separately from the draw, e.g.
      [TextureOverrideBladeBodyB]         match_first_index = 35790
      [TextureOverrideBladeBodyBDiffuse]  this = ResourceBladeBodyBDiffuse
      [TextureOverrideBladeBodyBLightMap] this = ResourceBladeBodyBLightMap
    The B/C suffix is one letter and was ignored by token-based fuzzy
    matching, so every part could receive the A texture.
    """
    sec_lower = (dc.get('section') or '').lower()
    if not sec_lower:
        return []
    paths = []
    by_resource = catalog.get('by_resource', {})
    for sec_name, info in catalog.get('sections', {}).items():
        if not sec_name.startswith(sec_lower) or sec_name == sec_lower:
            continue
        suffix = sec_name[len(sec_lower):]
        if type_from_name(suffix) is None:
            continue
        for ref in info.get('refs', []):
            fp = by_resource.get((ref or '').lower())
            if fp and fp not in paths:
                paths.append(fp)
    return paths


def _section_candidate_groups(dc, catalog):
    """Ordered (kind, paths) candidate groups for one draw call section.

    kind is one of 'explicit', 'component', 'hash', 'fuzzy'.
    """
    groups = []
    by_res = catalog.get('by_resource', {})
    explicit = []
    for ref in (dc.get('textures') or {}).values():
        fp = by_res.get((ref or '').lower())
        if fp and fp not in explicit:
            explicit.append(fp)
    if explicit:
        groups.append(('explicit', explicit))

    named = _named_texture_group(dc, catalog)
    if named:
        groups.append(('named', named))

    comp_num = _component_number(dc.get('section'))
    if comp_num is not None:
        comp = catalog.get('components', {}).get(comp_num)
        if comp:
            groups.append(('component', list(comp)))

    h = (dc.get('hash') or '').lower()
    if h and h in catalog.get('by_hash', {}):
        groups.append(('hash', [catalog['by_hash'][h]]))

    hint = dc.get('section') or dc.get('name') or ''
    fuzzy = _fuzzy_texture_candidates(hint, catalog.get('paths', []))
    if fuzzy:
        groups.append(('fuzzy', fuzzy))
    return groups


def build_section_texture_map(draw_calls, catalog, include_special=True):
    """Map every draw call section to the textures it should use.

    Returns {section: {'diffuse': path, 'normal': path, 'lightmap': path, ...}}
    and stores the candidate pool on each draw call as dc['_all_textures'].

    Priority for each candidate pool: explicit INI slot refs -> named sibling
    texture overrides -> Component-N pool -> texture-override hash -> name
    similarity. The diffuse slot is only
    filled with textures classified as base colour (or unclassifiable ones);
    light/normal/mask/alpha maps are never used as base colour. Special maps
    are taken from the high-confidence pools, or from the sibling texture of
    the chosen diffuse ("...Diffuse.dds" -> "...LightMap.dds").
    """
    result = {}
    explicit_sections = set()
    catalog_paths = catalog.get('paths', [])
    for dc in draw_calls:
        sec = dc.get('section') or ''
        if sec in result:
            continue

        groups = _section_candidate_groups(dc, catalog)
        pools = []
        seen = set()
        typed_groups = []
        for kind, group in groups:
            typed = {}
            for fp in group:
                key = os.path.normcase(os.path.abspath(fp))
                if key in seen:
                    continue
                seen.add(key)
                pools.append(fp)
                typed.setdefault(_texture_type_of_path(fp, catalog), []).append(fp)
            if typed:
                typed_groups.append((typed, kind == 'fuzzy'))

        chosen = {}
        # Diffuse: first candidate group that actually contains base-colour art.
        for typed, is_fuzzy in typed_groups:
            if typed.get('diffuse'):
                # Loose name matches are already ordered best-first: keep that
                # order instead of second-guessing it with pixel heuristics.
                chosen['diffuse'] = (typed['diffuse'][0] if is_fuzzy
                                     else _pick_diffuse(typed['diffuse']))
                break
        if 'diffuse' not in chosen:
            for typed, _fuzzy in typed_groups:
                if typed.get('unknown'):
                    chosen['diffuse'] = typed['unknown'][0]
                    break

        if include_special:
            trusted = [typed for typed, fuzzy in typed_groups if not fuzzy]
            for tex_type in ('normal', 'lightmap', 'materialmap', 'fx',
                             'shadow', 'outline', 'alpha'):
                for typed in trusted:
                    if typed.get(tex_type):
                        chosen[tex_type] = typed[tex_type][0]
                        break
            # Then sibling textures of the chosen diffuse
            for tex_type in ('normal', 'lightmap', 'materialmap', 'fx',
                             'shadow', 'outline'):
                if tex_type in chosen:
                    continue
                sibling = _find_sibling_texture(chosen.get('diffuse'), tex_type,
                                                catalog_paths, catalog)
                if sibling:
                    chosen[tex_type] = sibling

        if chosen:
            result[sec] = chosen
            dc['_all_textures'] = pools
            if any(kind == 'explicit' for kind, _g in groups):
                explicit_sections.add(sec)

    # Hash-group sharing: authors of WWMI/EFMI mods often declare the texture
    # slots on one component of the mesh only (the other components reuse the
    # same material). Share that explicit assignment inside the hash group.
    hash_sections = {}
    for dc in draw_calls:
        h = (dc.get('hash') or '').lower()
        if h:
            sec = dc.get('section') or ''
            if sec not in hash_sections.setdefault(h, []):
                hash_sections[h].append(sec)
    for h, secs in hash_sections.items():
        sources = [s for s in secs if s in explicit_sections and result.get(s)]
        if not sources:
            continue
        source_map = dict(result[sources[0]])
        for sec in secs:
            if sec == sources[0]:
                continue
            if result.get(sec, {}).get('diffuse'):
                continue
            merged = dict(result.get(sec, {}))
            for tex_type, fp in source_map.items():
                merged.setdefault(tex_type, fp)
            result[sec] = merged
    return result


def choose_section_texture(dc, catalog):
    """Best-effort base-colour texture for one draw call section."""
    section_map = build_section_texture_map([dc], catalog, include_special=False)
    return (section_map.get(dc.get('section') or '') or {}).get('diffuse')


def find_all_textures(ini_dir, resources, resolved, search_dirs=None):
    """Find ALL textures from resources, classified by type.
    Returns dict: {resource_name: {'path': ..., 'type': ..., 'filename': ...}}
    """
    if search_dirs is None:
        search_dirs = [ini_dir]

    all_tex = {}

    # From resolved resources
    for rname, rdata in resources.items():
        fname = rdata.get('filename', '')
        if not fname or not is_texture_file(fname):
            continue

        # Get resolved path
        fp = None
        if rname in resolved:
            fp = resolved[rname].get('path')
        elif os.path.exists(os.path.join(ini_dir, fname)):
            fp = os.path.join(ini_dir, fname)
        if not fp or not os.path.exists(fp):
            continue

        tex_type = classify_texture(fname)
        all_tex[rname] = {'path': fp, 'type': tex_type, 'filename': fname}

    return all_tex


def assign_textures_to_material(mat, tex_assignments, name_prefix='', link_alpha=False):
    """Assign multiple texture types to a material's Principled BSDF.
    tex_assignments: dict of {tex_type: filepath}
    link_alpha: connect the alpha map to the BSDF (only for hair cut-outs;
    attaching a stocking/makeup alpha to a body material would make it
    needlessly transparent).
    """
    if not mat or not mat.use_nodes:
        return
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links

    # Find BSDF node
    bsdf = None
    for n in nodes:
        if n.type == 'BSDF_PRINCIPLED':
            bsdf = n
            break
    if not bsdf:
        return

    # Track node positions for layout
    y_offset = -300

    for tex_type, filepath in tex_assignments.items():
        if not filepath or not os.path.exists(filepath):
            continue

        # Alpha is only trusted for alpha masks (and for hair cut-outs that
        # actually carry alpha data). Everywhere else it is turned off so a
        # zero-alpha BC7 texture does not display as "empty"/invisible.
        want_alpha = tex_type == 'alpha' or (link_alpha and tex_type == 'diffuse')
        if want_alpha and tex_type != 'alpha':
            want_alpha = _alpha_usable(filepath)

        # Load image
        img_name = f"{name_prefix}_{tex_type}"
        img = load_dds(filepath, img_name, use_alpha=want_alpha)
        if not img:
            continue

        # Set color space
        if tex_type in ('diffuse', 'fx', 'alpha'):
            img.colorspace_settings.name = 'sRGB'
        else:
            img.colorspace_settings.name = 'Non-Color'

        # Create texture node
        tex_node = nodes.new('ShaderNodeTexImage')
        tex_node.location = (-600, y_offset)
        tex_node.image = img
        tex_node.label = f"{tex_type}: {os.path.basename(filepath)}"

        # Connect to appropriate BSDF input
        if tex_type == 'diffuse':
            links.new(tex_node.outputs['Color'], bsdf.inputs['Base Color'])
            if link_alpha and want_alpha:
                # Hair cards: the cut-out lives in the diffuse alpha channel
                links.new(tex_node.outputs['Alpha'], bsdf.inputs['Alpha'])
                mat.blend_method = 'CLIP'
        elif tex_type == 'normal':
            # Normal map needs a Normal Map node
            nm_node = nodes.new('ShaderNodeNormalMap')
            nm_node.location = (-300, y_offset)
            links.new(tex_node.outputs['Color'], nm_node.inputs['Color'])
            links.new(nm_node.outputs['Normal'], bsdf.inputs['Normal'])
        elif tex_type == 'lightmap':
            # LightMap often used as specular/roughness
            # Try connecting to Specular or Roughness
            if 'Specular IOR Level' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Specular IOR Level'])
            elif 'Specular' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Specular'])
        elif tex_type == 'shadow':
            # Shadow/AO map - mix with diffuse
            pass  # Usually baked into diffuse
        elif tex_type == 'fx':
            # Emission/FX
            if 'Emission Color' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Emission Color'])
            elif 'Emission' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Emission'])
        elif tex_type == 'alpha':
            if link_alpha:
                links.new(tex_node.outputs['Alpha'], bsdf.inputs['Alpha'])
                mat.blend_method = 'CLIP'

        y_offset -= 250


def find_texture_slots_from_ini(ini_path, draw_calls):
    """Parse INI to find texture slot assignments per draw call section.
    Returns: {section_name: {'ps-t0': resource_name, 'ps-t1': resource_name, ...}}
    """
    section_slots = {}
    current_section = None

    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            s = line.strip()
            if s.startswith('[') and s.endswith(']'):
                current_section = s[1:-1]
                continue
            if not current_section or '=' not in s:
                continue
            key, val = s.split('=', 1)
            key, val = key.strip(), val.strip()

            # Capture ps-t* and this = Resource references
            ref_val = val[4:].strip() if val.lower().startswith('ref ') else val
            if key.startswith('ps-t') and ref_val.startswith('Resource'):
                if current_section not in section_slots:
                    section_slots[current_section] = {}
                section_slots[current_section][key] = ref_val
            elif key == 'this' and ref_val.startswith('Resource'):
                if current_section not in section_slots:
                    section_slots[current_section] = {}
                section_slots[current_section]['this'] = ref_val
            elif key.lower().endswith(('diffuse', 'normalmap', 'lightmap')) and \
                    val.lower().startswith('ref '):
                if current_section not in section_slots:
                    section_slots[current_section] = {}
                kind = key.rsplit('\\', 1)[-1].rsplit('/', 1)[-1].lower()
                section_slots[current_section][kind] = ref_val

    return section_slots


def build_texture_assignment_map(ini_path, ini_dir, resources, resolved, draw_calls,
                                 catalog=None):
    """Build texture assignments per draw call.
    Returns: {section_name: {'diffuse': path, 'lightmap': path, 'normal': path, ...}}
    """
    section_slots = find_texture_slots_from_ini(ini_path, draw_calls)
    all_tex = find_all_textures(ini_dir, resources, resolved)

    # Build resource name -> path mapping (catalog first: it also knows the
    # textures declared by sibling INIs such as img.ini)
    res_to_path = {}
    if catalog:
        res_to_path.update(catalog.get('by_resource', {}))
    for rname, rdata in all_tex.items():
        res_to_path.setdefault(rname.lower(), rdata['path'])
        # Also add without 'Resource' prefix
        clean = rname.replace('Resource', '').lower()
        res_to_path.setdefault(clean, rdata['path'])

    def _resolve(ref):
        if not ref:
            return None
        if ref in resolved and resolved[ref].get('path'):
            return resolved[ref]['path']
        low = ref.lower()
        if low in res_to_path:
            return res_to_path[low]
        # "ref ResourceX" leftovers
        if low.startswith('ref '):
            return res_to_path.get(low[4:].strip())
        return None

    result = {}

    for dc in draw_calls:
        sec = dc.get('section', '')
        if sec in result:
            continue

        tex_assign = {}
        slots = section_slots.get(sec, {})

        # Also check draw call's own textures dict
        dc_texs = dc.get('textures', {})
        all_slots = {**slots, **dc_texs}

        for slot_key, res_name in all_slots.items():
            if not res_name:
                continue

            fp = _resolve(res_name)
            if not fp or not os.path.exists(fp):
                continue

            # Classify by resource name, filename and folder
            tex_type, _src, _conf = classify_texture_ex(
                os.path.basename(fp), fp, (res_name,), probe=False)

            if tex_type != 'unknown' and tex_type not in tex_assign:
                tex_assign[tex_type] = fp

        if tex_assign:
            result[sec] = tex_assign

    return result


def _apmi_texture_events(ini_path):
    """Collect ps-t* resources in effect at each APMI draw (textual order)."""
    blocks = {}
    cur = None
    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        for raw in f:
            s = raw.strip()
            if s.startswith('[') and s.endswith(']'):
                cur = s[1:-1]
                blocks.setdefault(cur, [])
            elif cur is not None and s and not s.startswith(';'):
                blocks[cur].append(s)

    events = {}

    def process(sec, state, bag, stack):
        if sec in stack or sec not in blocks:
            return
        for s in blocks[sec]:
            if s.startswith('run') and '=' in s:
                target = s.split('=', 1)[1].strip()
                process(target, state, bag, stack + [sec])
                continue
            if s.startswith('ps-t') and '=' in s:
                key, val = s.split('=', 1)
                key, val = key.strip(), val.strip()
                res = val[4:].strip() if val.lower().startswith('ref ') else val
                if res.startswith('Resource'):
                    state[key] = res
                    if ('saved' not in res.lower() and 'original' not in res.lower()
                            and res not in bag):
                        bag.append(res)
                continue
            low = s.lower()
            if low.startswith('drawindexed') or low.startswith('draw '):
                args = s.split('=', 1)[-1].split(',')
                try:
                    count = int(args[0].strip())
                    start = int(args[1].strip()) if len(args) > 1 else 0
                except Exception:
                    continue
                if count <= 0:
                    continue
                cands = list(dict.fromkeys(list(state.values()) + bag))
                events.setdefault(sec, []).append((count, start, cands))
                bag.clear()

    for sec in list(blocks):
        process(sec, {}, [], [])
    return events


def build_apmi_texture_map(ini_path, draw_calls, catalog, resolved, resources=None):
    """Per-draw {draw_index: {tex_type: path}} for APMI command lists."""
    events = _apmi_texture_events(ini_path)
    counters = {}
    result = {}
    for idx, dc in enumerate(draw_calls):
        if not dc.get('apmi_mode'):
            continue
        sec = dc.get('section') or ''
        evs = events.get(sec, [])
        p = counters.get(sec, 0)
        cands = None
        if p < len(evs) and evs[p][0] == dc.get('index_count') and evs[p][1] == dc.get('start_index'):
            cands = evs[p][2]
            counters[sec] = p + 1
        if cands is None:
            for e in evs:
                if e[0] == dc.get('index_count') and e[1] == dc.get('start_index'):
                    cands = e[2]
                    break
        if not cands:
            continue
        assign = {}
        for res in cands:
            r = _resolve_lookup(resolved, res)
            if not r or not r.get('path') or not os.path.exists(r['path']):
                continue
            fp = r['path']
            if not is_texture_file(fp):
                continue
            tex_type = None
            # Legacy APMI v1 uses the fixed slot order T0=base, T1=normal,
            # T2=material mask (the T2 file is sRGB, so a colour-format probe
            # alone would wrongly call it another diffuse map).
            if dc.get('apmi_mode') == 'v1':
                low = res.lower()
                if low.endswith('texturet0'):
                    tex_type = 'diffuse'
                elif low.endswith('texturet1'):
                    tex_type = 'normal'
                elif low.endswith('texturet2'):
                    tex_type = 'materialmap'
            if tex_type is None:
                tex_type, _src, _conf = classify_texture_ex(
                    os.path.basename(fp), fp, (res,), probe=True)
            if tex_type == 'alpha':
                tex_type = 'materialmap'
            if tex_type != 'unknown' and tex_type not in assign:
                assign[tex_type] = fp
        if assign:
            result[idx] = assign
    return result


def get_temp_png_path(filepath, tag=''):
    """Stable, collision-free temp PNG path for a texture on disk."""
    import tempfile
    import hashlib
    temp_dir = os.path.join(tempfile.gettempdir(), 'migoto_tex')
    os.makedirs(temp_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(filepath))[0]
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', stem).strip('_')[:48] or 'tex'
    key = os.path.normcase(os.path.abspath(filepath))
    digest = hashlib.md5(key.encode('utf-8', 'ignore')).hexdigest()[:8]
    return os.path.join(temp_dir, f'{safe}_{digest}{tag}.png')


def dds_to_png(filepath, tag='', fix_alpha=True):
    """Convert a DDS to a cached PNG and return its path.

    BC7 DDS files often ship with an all-zero alpha channel (mask textures);
    forcing alpha to opaque stops Blender from making the whole mesh transparent.
    """
    from PIL import Image as PILImage
    png_path = get_temp_png_path(filepath, tag)
    if os.path.exists(png_path) and os.path.getsize(png_path) > 0:
        return png_path
    pil_img = PILImage.open(filepath)
    if fix_alpha and pil_img.mode == 'RGBA':
        r, g, b, a = pil_img.split()
        a_data = list(a.getdata())
        zero_ratio = sum(1 for v in a_data if v < 10) / max(len(a_data), 1)
        if zero_ratio > 0.3:
            a = PILImage.new('L', pil_img.size, 255)
            pil_img = PILImage.merge('RGBA', (r, g, b, a))
            print(f"  [Migoto] Fixed alpha ({zero_ratio:.0%} was zero): {os.path.basename(filepath)}")
    elif pil_img.mode == 'RGB':
        pil_img = pil_img.convert('RGBA')
    pil_img.save(png_path)
    return png_path


def preview_png(filepath, tag='_prev'):
    """Opaque PNG copy of a texture for the UI preview / list icons.

    The in-panel preview must look like the UV editor does: colors of the RGB
    channels, regardless of whether the mod left the alpha channel empty.
    """
    from PIL import Image as PILImage
    png_path = get_temp_png_path(filepath, tag)
    if os.path.exists(png_path) and os.path.getsize(png_path) > 0:
        return png_path
    img = PILImage.open(filepath)
    img = img.convert('RGBA')
    r, g, b, _a = img.split()
    opaque = PILImage.new('L', img.size, 255)
    PILImage.merge('RGBA', (r, g, b, opaque)).save(png_path)
    return png_path


def check_dds_format(filepath):
    """Check DDS format. Returns DX10 format code or None."""
    try:
        with open(filepath, 'rb') as f:
            header = f.read(132)
        if len(header) < 132 or header[:4] != b'DDS ':
            return None
        fourcc = header[84:88]
        if fourcc == b'DX10':
            return struct.unpack_from('<I', header, 128)[0]
        return None
    except Exception:
        return None


def _alpha_usable(filepath):
    """True when the texture's alpha channel actually carries content.

    Many BC7 mod textures ship an all-zero alpha channel (head Base.dds,
    makeup overlays, ...). Using that alpha would make the mesh invisible and
    makes the image look "empty" in the image editor, so those are displayed
    with alpha ignored.
    """
    try:
        info = probe_texture_type(filepath)
        if info:
            zero = info.get('alpha_zero')
            if zero is not None:
                return zero < 0.9
    except Exception:
        pass
    return True


def load_dds(filepath, name, fix_alpha=False, use_alpha=False):
    """Load a texture into Blender.

    DDS files are loaded natively so the image keeps the real file path from
    the mod folder (no temp PNG in the blend). Only when the alpha channel has
    to be trusted (hair cut-outs) or Blender cannot decode the format do we
    fall back to a PNG conversion with the zero-alpha fix.
    use_alpha=False installs the image with alpha ignored, which fixes the
    "texture looks fully transparent" problem of zero-alpha BC7 files.
    """
    if not filepath:
        return None
    if not os.path.exists(filepath):
        return None

    existing = bpy.data.images.get(name)
    if existing is not None:
        try:
            if os.path.normcase(bpy.path.abspath(existing.filepath)) == \
                    os.path.normcase(os.path.abspath(filepath)):
                return existing
        except Exception:
            return existing

    is_diffuse = 'Diffuse' in name or 'diffuse' in name or 'Base' in name

    def _finish(img):
        img.name = name
        try:
            img.alpha_mode = 'STRAIGHT' if use_alpha else 'NONE'
        except Exception:
            pass
        return img

    # For non-DDS files, load directly
    if not filepath.lower().endswith('.dds'):
        try:
            return _finish(bpy.data.images.load(filepath))
        except Exception:
            return None

    # Native DDS loader (keeps the original file reference)
    if not fix_alpha:
        try:
            img = bpy.data.images.load(filepath)
            img = _finish(img)
            img.colorspace_settings.name = 'sRGB' if is_diffuse else 'Non-Color'
            if img.size[0] == 0 or img.size[1] == 0:
                bpy.data.images.remove(img)
                raise Exception('Empty image')
            return img
        except Exception as e:
            print(f"  [Migoto] Blender DDS load failed: {os.path.basename(filepath)}: {e}")

    # Fallback: convert DDS to PNG via Pillow (fixes BC7 zero-alpha textures)
    try:
        dds_fmt = check_dds_format(filepath)
        tag = '_bc7' if dds_fmt in (98, 99, 95, 83, 84) else '_fb'
        png_path = dds_to_png(filepath, tag=tag)
        img = bpy.data.images.load(png_path)
        img = _finish(img)
        img.colorspace_settings.name = 'sRGB' if is_diffuse else 'Non-Color'
        return img
    except Exception as e:
        print(f"  [Migoto] DDS conversion failed: {os.path.basename(filepath)}: {e}")
        return None


# ============================================================
# Material & Mesh
# ============================================================

def make_material(name, diffuse=None, alpha=False, tex_assignments=None):
    """Create a Principled BSDF material with texture support.
    tex_assignments: dict of {tex_type: filepath} for multi-texture support.
    """
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    for n in nodes:
        nodes.remove(n)
    out = nodes.new('ShaderNodeOutputMaterial')
    out.location = (400, 0)
    bsdf = nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.location = (200, 0)
    links.new(bsdf.outputs['BSDF'], out.inputs['Surface'])

    # If we have full texture assignments, use them
    if tex_assignments:
        assign_textures_to_material(mat, tex_assignments, name_prefix=name,
                                    link_alpha=alpha)
        return mat

    # Fallback: always create texture node and connect, only load image if file exists
    t = nodes.new('ShaderNodeTexImage')
    t.location = (-300, 0)
    links.new(t.outputs['Color'], bsdf.inputs['Base Color'])
    if diffuse:
        # Only hair cut-outs need the alpha channel, and only when the texture
        # really has alpha data (a zero-alpha BC7 would make the mesh vanish).
        use_alpha = bool(alpha) and _alpha_usable(diffuse)
        img = load_dds(diffuse, f"{name}_Diffuse", use_alpha=use_alpha)
        if img:
            t.image = img
            if use_alpha:
                links.new(t.outputs['Alpha'], bsdf.inputs['Alpha'])
                mat.blend_method = 'CLIP'

    return mat



def safe_name(name):
    return re.sub(r'[^\w\-. ]', '_', name).strip('_')


def build_object(name, all_positions, all_uvs, triangles, material, collection, mirror_faces=False, blend_weights=None):
    """Build Blender mesh from triangles. Only creates referenced vertices."""
    used = set()
    for i0, i1, i2 in triangles:
        used.update([i0, i1, i2])
    max_idx = len(all_positions) - 1
    used = {i for i in used if 0 <= i <= max_idx}
    if not used:
        return None, 0

    sorted_idx = sorted(used)
    remap = {old: new for new, old in enumerate(sorted_idx)}

    verts = [all_positions[i] for i in sorted_idx]
    vert_uvs = [all_uvs[i] if i < len(all_uvs) else (0.0, 0.0) for i in sorted_idx]
    vert_blend = [blend_weights[i] if blend_weights and i < len(blend_weights) else [] for i in sorted_idx]

    faces = []
    for i0, i1, i2 in triangles:
        if i0 in remap and i1 in remap and i2 in remap:
            if mirror_faces:
                # Reverse winding to fix normals after mirror
                faces.append((remap[i0], remap[i2], remap[i1]))
            else:
                faces.append((remap[i0], remap[i1], remap[i2]))
    if not faces:
        return None, 0

    # Direct mesh API (more reliable UV handling than bmesh)
    mesh = bpy.data.meshes.new(safe_name(name))
    obj = bpy.data.objects.new(safe_name(name), mesh)
    collection.objects.link(obj)

    mesh.vertices.add(len(verts))
    mesh.vertices.foreach_set('co', [c for v in verts for c in v])

    mesh.loops.add(len(faces) * 3)
    mesh.loops.foreach_set('vertex_index', [vi for f in faces for vi in f])

    mesh.polygons.add(len(faces))
    mesh.polygons.foreach_set('loop_start', list(range(0, len(faces) * 3, 3)))
    mesh.polygons.foreach_set('loop_total', [3] * len(faces))

    uv_layer = mesh.uv_layers.new(name='UVMap')
    uv_array = [0.0] * (len(faces) * 6)
    for face_idx, (i0, i1, i2) in enumerate(faces):
        base = face_idx * 6
        u0, v0 = vert_uvs[i0]
        u1, v1 = vert_uvs[i1]
        u2, v2 = vert_uvs[i2]
        uv_array[base] = u0; uv_array[base + 1] = v0
        uv_array[base + 2] = u1; uv_array[base + 3] = v1
        uv_array[base + 4] = u2; uv_array[base + 5] = v2
    uv_layer.data.foreach_set('uv', uv_array)

    mesh.update()

    # Create vertex groups from blend weights
    if any(vert_blend):
        # Collect all unique bone indices
        all_bones = set()
        for vw in vert_blend:
            for bone_idx, weight in vw:
                all_bones.add(bone_idx)

        # Create a vertex group for each bone
        bone_groups = {}
        for bone_idx in sorted(all_bones):
            vg = obj.vertex_groups.new(name=f'Bone_{bone_idx}')
            bone_groups[bone_idx] = vg

        # Assign weights. Game engines normalise differently per game
        # (Wuwa stores 8 raw uint8 weights that do not always sum to 255,
        # some parts are rigid), so normalise here: a vertex whose weights do
        # not reach 1.0 would otherwise get "diluted" weights that smear the
        # deformation across parts.
        unnormalised = 0
        for vi, vw in enumerate(vert_blend):
            total = 0.0
            for bone_idx, weight in vw:
                if weight > 0.001:
                    total += weight
            if total <= 0.0:
                continue
            scale = 1.0 / total
            if abs(total - 1.0) > 0.02:
                unnormalised += 1
            for bone_idx, weight in vw:
                if bone_idx in bone_groups and weight > 0.001:
                    bone_groups[bone_idx].add([vi], weight * scale, 'REPLACE')
        if unnormalised:
            print(f"  [Migoto] Weights: normalised {unnormalised} vertices "
                  f"(weights did not sum to 1.0)")

    if material:
        obj.data.materials.append(material)
    for p in obj.data.polygons:
        p.use_smooth = True

    return obj, len(faces)


# ============================================================
# Import Operator
# ============================================================

# Temporary file cleanup
def cleanup_migoto_temp():
    """Delete temp PNG files that are NOT currently loaded in Blender."""
    import tempfile
    temp_dir = os.path.join(tempfile.gettempdir(), 'migoto_tex')
    if not os.path.isdir(temp_dir):
        return
    # Collect filepaths of images currently loaded in Blender
    active_files = set()
    for img in bpy.data.images:
        if img.filepath:
            try:
                active_files.add(os.path.normpath(bpy.path.abspath(img.filepath)))
            except Exception:
                pass
    try:
        for f in os.listdir(temp_dir):
            fp = os.path.join(temp_dir, f)
            if f.endswith('.png') and os.path.isfile(fp):
                # Skip files still loaded in Blender
                if os.path.normpath(fp) in active_files:
                    continue
                try:
                    os.remove(fp)
                except Exception:
                    pass
    except Exception:
        pass


_GIMI_VB1_BLEND_RE = re.compile(r'(?im)^\s*vb1\s*=\s*\S*blend\b')


def detect_game_format_from_ini(ini_content):
    """Detect the game preset from INI text ('auto' when nothing matches)."""
    c = ini_content.lower()
    # Azur Promilia / 蓝色星原 (APMI, both APMIv1 and APMI-Tools layouts).
    if ('apmi' in c or 'azur promilia' in c or 'azurpromilia' in c
            or ('resourcevertices' in c and 'resourceweights' in c)):
        return 'apmi'
    # Explicit XXMI command-list markers.
    if 'commandlist\\efmiv1\\' in c or 'commandlist/efmiv1/' in c:
        return 'ef'
    if 'commandlist\\wwmiv1\\' in c or 'commandlist/wwmiv1/' in c:
        return 'ww'
    if 'commandlist\\xhmiv1\\' in c or 'commandlist/xhmiv1/' in c:
        return 'sr'
    if 'commandlist\\zzmiv1\\' in c or 'commandlist/zzmiv1/' in c:
        return 'zzz'
    if ('resource\\gimi\\' in c or 'resource/gimi/' in c
            or 'commandlist\\gimi\\' in c or 'commandlist/gimi/' in c):
        return 'gi'
    if 'resource\\srmi\\' in c or 'resource/srmi/' in c:
        return 'sr'
    if 'resource\\zzmi\\' in c or 'resource/zzmi/' in c:
        return 'zzz'
    if 'resourcepositionbuffer' in c and 'resourcetexcoordbuffer' in c:
        return 'ww'
    if 'component0_vb0' in c and 'meshes/' in c:
        return 'ef'
    # Generic fallbacks: many legacy GIMI INIs only mention "GIMI" in a
    # trailing comment, or use GIMI's vb1 Blend layout without any marker.
    if 'efmi' in c:
        return 'ef'
    if 'wwmi' in c:
        return 'ww'
    if 'srmi' in c:
        return 'sr'
    if 'zzmi' in c:
        return 'zzz'
    if 'gimi' in c or _GIMI_VB1_BLEND_RE.search(c):
        return 'gi'
    return 'auto'


class IMPORT_OT_3dmigoto(bpy.types.Operator, ImportHelper):
    """Import 3Dmigoto/XXMI model"""
    bl_idname = "import_scene.migoto_model"
    bl_label = "导入 3Dmigoto 模型 / Import 3Dmigoto Model"
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = ".ini;.zip;.rar;.7z"
    filter_glob: StringProperty(default="*.ini;*.zip;*.rar;*.7z", options={'HIDDEN'})
    mirror_x: BoolProperty(name="镜像 X 轴 / Mirror X", default=False)
    mirror_y: BoolProperty(name="镜像 Y 轴 / Mirror Y", default=False)
    mirror_z: BoolProperty(name="镜像 Z 轴 / Mirror Z", default=False)
    flip_normals: BoolProperty(name="翻转面朝向 / Flip Normals", default=False, description="Reverse face winding to fix inverted normals (for WW/EF models imported upside-down)")
    rot_x: bpy.props.FloatProperty(name="X 旋转 / Rotate X", default=0, min=-360, max=360, step=10, subtype='ANGLE', unit='ROTATION')
    rot_y: bpy.props.FloatProperty(name="Y 旋转 / Rotate Y", default=0, min=-360, max=360, step=10, subtype='ANGLE', unit='ROTATION')
    rot_z: bpy.props.FloatProperty(name="Z 旋转 / Rotate Z", default=0, min=-360, max=360, step=10, subtype='ANGLE', unit='ROTATION')
    split_parts: BoolProperty(name="分离部件 / Split Into Parts", default=True)
    load_textures: BoolProperty(name="加载贴图 / Load Textures", default=True)
    load_special_textures: BoolProperty(name="启用特殊贴图 / Enable Special Textures", default=True,
                                        description="自动挂载LightMap、NormalMap、MaterialMask、FX等贴图(按功能分类识别)")
    import_scale: bpy.props.FloatProperty(
        name="缩放比例 / Scale",
        description="导入模型的缩放比例,游戏模型单位与Blender不同时调整 / Scale factor for imported model",
        default=1.0,
        min=0.001,
        max=1000.0,
        step=10,
        precision=3,
    )
    auto_scale: BoolProperty(
        name="自动缩放 / Auto Scale",
        description="根据模型包围盒自动估算比例,缩放到约1.7m人形高度 / Auto-estimate scale from bounding box, target ~1.7m humanoid height",
        default=False,
    )
    game_format: bpy.props.EnumProperty(
        name="游戏 / Game",
        items=[
            ('auto', '自动检测 / Auto', '根据INI自动检测'),
            ('sr', '崩铁 / Star Rail', '崩坏:星穹铁道'),
            ('zzz', '绝区零 / ZZZ', '绝区零'),
            ('gi', '原神 / Genshin', '原神'),
            ('ww', '鸣潮 / Wuthering Waves', '鸣潮'),
            ('ef', '终末地 / Endfield', '明日方舟:终末地'),
            ('apmi', '蓝色星原 / Azur Promilia', '蓝色星原：旅谣 / APMI'),
        ],
        default='auto',
    )
    uv_format: bpy.props.EnumProperty(
        name="UV 格式 / UV Format",
        items=[
            ('auto', '自动检测 / Auto', '自动检测UV格式(根据游戏选择会更准确)'),
            ('hf0', 'Half-float @0', ''),
            ('hf4', 'Half-float @4', ''),
            ('u16_0', 'uint16 @0', ''),
            ('u16_2', 'uint16 @2', ''),
            ('u16_4', 'uint16 @4', ''),
            ('f32_4', 'float32 @4', ''),
            ('f32_0', 'float32 @0', ''),
            ('u16_split', '终末地 VB2 / Endfield VB2', 'U@0 V@4 非连续uint16'),
            ('ef_vb2', '终末地 VB2 @0 / Endfield VB2', 'uint16 @0 (VB2前4字节,跳过前9顶点)'),
        ],
        default='auto',
    )

    def execute(self, context):
        try:
            return self._run(context)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            import traceback
            traceback.print_exc()
            return {'CANCELLED'}

    def _run(self, context):
        # Clean up old temp PNG files from previous imports
        cleanup_migoto_temp()

        ini_path = self.filepath

        # If a directory is selected, find .ini files inside
        if os.path.isdir(ini_path):
            ini_found = None
            for root, dirs, files in os.walk(ini_path):
                for f in files:
                    if f.lower().endswith('.ini'):
                        ini_found = os.path.join(root, f)
                        break
                if ini_found:
                    break
            if not ini_found:
                self.report({'ERROR'}, f'No .ini file found in directory: {ini_path}')
                return {'CANCELLED'}
            ini_path = ini_found
            print(f"  [Migoto] Found INI in directory: {ini_path}")

        # Handle archive files (ZIP/RAR/7z)
        if ini_path.lower().endswith(('.zip', '.rar', '.7z')):
            import tempfile
            extract_dir = tempfile.mkdtemp(prefix='migoto_')
            print(f"  [Migoto] Extracting archive to: {extract_dir}")

            if ini_path.lower().endswith('.zip'):
                import zipfile
                with zipfile.ZipFile(ini_path, 'r') as zf:
                    zf.extractall(extract_dir)
            elif ini_path.lower().endswith('.rar'):
                try:
                    import rarfile
                    with rarfile.RarFile(ini_path, 'r') as rf:
                        rf.extractall(extract_dir)
                except Exception as e:
                    self.report({'ERROR'}, f'Cannot extract RAR: {e}. Install unrar or extract manually.')
                    return {'CANCELLED'}
            elif ini_path.lower().endswith('.7z'):
                try:
                    import py7zr
                    with py7zr.SevenZipFile(ini_path, 'r') as sz:
                        sz.extractall(extract_dir)
                except Exception as e:
                    self.report({'ERROR'}, f'Cannot extract 7z: {e}. Install py7zr or extract manually.')
                    return {'CANCELLED'}

            # Find INI file in extracted content
            ini_found = None
            for root, dirs, files in os.walk(extract_dir):
                for f in files:
                    if f.lower().endswith('.ini'):
                        ini_found = os.path.join(root, f)
                        break
                if ini_found:
                    break

            if not ini_found:
                self.report({'ERROR'}, 'No .ini file found in archive')
                return {'CANCELLED'}

            ini_path = ini_found
            print(f"  [Migoto] Found INI: {ini_path}")

        ini_dir = os.path.dirname(ini_path)

        # Find mod root: INI might be in a subdirectory (e.g. resources/)
        # Search parent dirs too for texture resolution
        search_dirs = [ini_dir]
        parent = os.path.dirname(ini_dir)
        if parent and parent != ini_dir:
            search_dirs.append(parent)
        grandparent = os.path.dirname(parent)
        if grandparent and grandparent != parent:
            search_dirs.append(grandparent)

        # Validate INI file
        if not os.path.isfile(ini_path):
            self.report({'ERROR'}, f'INI file not found: {ini_path}')
            return {'CANCELLED'}
        try:
            with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
                f.read(1024)  # Test readability
        except Exception as e:
            self.report({'ERROR'}, f'Cannot read INI file: {e}')
            return {'CANCELLED'}

        draw_calls, resources = parse_ini_full(ini_path)
        if not draw_calls:
            self.report({'ERROR'}, "No draw calls found in INI file")
            return {'CANCELLED'}

        # Resolve resources: try INI dir first, then parent dirs
        resolved = None
        for sdir in search_dirs:
            resolved = resolve_resources(sdir, resources)
            if resolved:
                break
        if not resolved:
            resolved = {}

        print(f"  [Migoto] Resources resolved: {len(resolved)}, Draw calls: {len(draw_calls)}")
        # Debug: show IB/VB buffer resources
        ib_names = set(dc.get('ib_resource') for dc in draw_calls if dc.get('ib_resource'))
        vb0_names = set(dc.get('vb0_resource') for dc in draw_calls if dc.get('vb0_resource'))
        vb2_names = set(dc.get('vb2_resource') for dc in draw_calls if dc.get('vb2_resource'))
        for name in ib_names | vb0_names | vb2_names:
            if name in resolved:
                print(f"    {name} -> {resolved[name]['path']}")
            else:
                print(f"    {name} -> NOT FOUND")

        # Determine game format
        game_fmt = self.game_format
        if game_fmt == 'auto':
            # Auto-detect from INI content
            ini_content = ''
            try:
                with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
                    ini_content = f.read()
            except Exception: pass
            game_fmt = detect_game_format_from_ini(ini_content)
            print(f"  [Migoto] Game format: {game_fmt}")

        if game_fmt == 'apmi':
            _n_before = len(draw_calls)
            draw_calls = _apmi_prepare_draw_calls(draw_calls, resolved)
            print(f"  [Migoto] APMI: mapped {len(draw_calls)}/{_n_before} draw calls to static buffers")

        # Genshin / Star Rail dumps are Y-up and face the wrong way after
        # axis conversion. Rotate them into Blender's Z-up space by default
        # and mirror over X (with reversed winding) to fix left/right, like
        # the XXMI import preset. Output from other games is already Z-up.
        upright_rot_x = math.pi / 2.0 if game_fmt in ('gi', 'sr', 'apmi') else 0.0
        # APMI objects are exported with a +90° X rotation (no X mirror).
        auto_mirror_x = game_fmt in ('gi', 'sr')
        if upright_rot_x:
            print("  [Migoto] Auto upright: +90° around X (Y-up -> Z-up)")
        if auto_mirror_x:
            print("  [Migoto] Auto mirror: X (fix left-right orientation)")

        # Manual Mirror X toggles on top of the automatic correction.
        net_mirror_x = bool(self.mirror_x) != auto_mirror_x

        # Load mesh data per IB
        mesh_data = load_mesh_data(resolved, draw_calls, mirror_x=net_mirror_x, mirror_y=self.mirror_y, mirror_z=self.mirror_z, rot_x=self.rot_x + upright_rot_x, rot_y=self.rot_y, rot_z=self.rot_z, uv_format=self.uv_format, game_format=game_fmt, scale=1.0, ini_path=ini_path)

        # Last-resort upright check when the INI has no game marker at all:
        # Y-up dumps are much taller on Y than on Z. Skip if the user already
        # applied a manual rotation, to avoid double-rotating.
        if (not upright_rot_x and game_fmt == 'auto'
                and not (self.rot_x or self.rot_y or self.rot_z)):
            raw = [p for _md in mesh_data.values()
                   for p in (_md.get('positions') or [])]
            if raw:
                sx = max(p[0] for p in raw) - min(p[0] for p in raw)
                sy = max(p[1] for p in raw) - min(p[1] for p in raw)
                sz = max(p[2] for p in raw) - min(p[2] for p in raw)
                if sy > sz * 1.25 and sy >= sx:
                    for _md in mesh_data.values():
                        if _md.get('positions'):
                            _md['positions'] = [
                                (-x, -z, y) for x, y, z in _md['positions']]
                    upright_rot_x = math.pi / 2.0
                    auto_mirror_x = True
                    net_mirror_x = bool(self.mirror_x) != auto_mirror_x
                    print("  [Migoto] Auto upright: Y-up bounds detected (unknown game)")
                    print("  [Migoto] Auto mirror: X (fix left-right orientation)")

        # --- Auto-scale & effective scale ---
        # Game-specific default scales (game engine coordinate units -> Blender meters)
        GAME_DEFAULT_SCALE = {
            'ww': 0.01,   # Wuthering Waves (Unreal Engine, cm -> m)
            # 'ef' removed: Endfield is NOT Unreal Engine, no default scale needed
        }
        effective_scale = self.import_scale

        # Apply game-specific default scale if import_scale is at default (1.0)
        if self.import_scale == 1.0 and game_fmt in GAME_DEFAULT_SCALE:
            effective_scale = GAME_DEFAULT_SCALE[game_fmt]
            print(f"  [Migoto] Game default scale ({game_fmt}): {effective_scale}")

        if self.auto_scale:
            import numpy as np
            all_pos = []
            for _ib, _md in mesh_data.items():
                if _md.get('positions'):
                    all_pos.extend(_md['positions'])
            if all_pos:
                pos_arr = np.array(all_pos, dtype=np.float32)
                bbox_min = pos_arr.min(axis=0)
                bbox_max = pos_arr.max(axis=0)
                bbox_size = bbox_max - bbox_min
                # Use the largest axis as height reference
                height = float(bbox_size.max())
                target_height = 1.7  # meters, approximate humanoid height
                if height > 1e-6:
                    auto_factor = target_height / height
                    effective_scale *= auto_factor
                    print(f"  [Migoto] Auto-scale: bbox={bbox_size[0]:.3f} x {bbox_size[1]:.3f} x {bbox_size[2]:.3f}, max={height:.3f} -> {target_height}m, factor={auto_factor:.6f}")

        if effective_scale != 1.0:
            import numpy as np
            for _ib, _md in mesh_data.items():
                if _md.get('positions'):
                    _md['positions'] = [(x * effective_scale, y * effective_scale, z * effective_scale) for x, y, z in _md['positions']]
            print(f"  [Migoto] Applied scale: {effective_scale:.6f}")

        # Put the lowest point of the whole MOD on Z=0 (feet on the XY
        # plane) in one shared offset so split parts stay aligned.
        if upright_rot_x:
            heights = [p[2] for _md in mesh_data.values()
                       for p in (_md.get('positions') or [])]
            if heights:
                ground_shift = -min(heights)
                if abs(ground_shift) > 1e-6:
                    for _md in mesh_data.values():
                        if _md.get('positions'):
                            _md['positions'] = [
                                (x, y, z + ground_shift)
                                for x, y, z in _md['positions']]
                    print(f"  [Migoto] Auto ground: feet on XY plane (Z shift {ground_shift:.6f})")

        print(f"  [Migoto] Mesh data loaded: {len(mesh_data)} IBs")

        # ---- Texture discovery (INI-driven, whole-mod scope) ----
        # Handles: INI in resources/ + textures in ../textures, mesh INI with
        # textures in a sibling img.ini, "..\toggles\*.dds" style paths,
        # nested texture folders and Component-N naming.
        catalog = build_texture_catalog(ini_path, mod_root=detect_mod_root(ini_dir))
        mod_root = catalog['mod_root']
        print(f"  [Migoto] Texture catalog: {len(catalog['resources'])} INI texture refs, "
              f"{len(catalog['list'])} listable, root={mod_root}")
        if catalog['ini_files']:
            print(f"    INIs checked: {', '.join(os.path.basename(p) for p in catalog['ini_files'])}")
        missing = [r for r in catalog['resources'] if not r['path']]
        if missing:
            print(f"    Missing files referenced by INI: {len(missing)}")
            for r in missing[:5]:
                print(f"      {r['resource']} -> {r['filename']}")
        if catalog['components']:
            print(f"    Component textures: {sorted(catalog['components'].keys())}")
        if catalog['type_counts']:
            summary = ', '.join(f'{t}={n}' for t, n in
                                sorted(catalog['type_counts'].items(), key=lambda kv: -kv[1]))
            print(f"    Texture types: {summary}")

        # Section -> textures, using the functional type of every candidate.
        # Types: explicit INI slots > Component-N pool > override hash > name.
        section_tex_map = build_section_texture_map(
            draw_calls, catalog, include_special=self.load_special_textures)
        section_textures = {sec: tmap['diffuse']
                            for sec, tmap in section_tex_map.items() if tmap.get('diffuse')}

        # Single-mesh mods: one draw call and no usable INI mapping at all.
        # The mod ships exactly one model and one texture set, so use the first
        # referenced texture instead of leaving the model untextured.
        if len(draw_calls) == 1 and not section_textures and catalog['paths']:
            sec = draw_calls[0].get('section', '')
            diffuse_candidates = [t['path'] for t in catalog['list']
                                  if t.get('type') in ('diffuse', 'unknown')]
            first = diffuse_candidates[0] if diffuse_candidates else catalog['paths'][0]
            section_textures[sec] = first
            section_tex_map.setdefault(sec, {})['diffuse'] = first
            print(f"  [Migoto] Single draw call, using first texture: "
                  f"{os.path.basename(first)}")
        if section_tex_map:
            type_totals = {}
            for tmap in section_tex_map.values():
                for tex_type in tmap:
                    type_totals[tex_type] = type_totals.get(tex_type, 0) + 1
            print(f"  [Migoto] Auto texture slots: " +
                  ', '.join(f'{k}={v}' for k, v in sorted(type_totals.items())))

        # Per-IB fallback
        ib_textures = {}
        for dc in draw_calls:
            ib = dc.get('ib_resource')
            if not ib or ib in ib_textures:
                continue
            tex = section_textures.get(dc.get('section', ''))
            if not tex:
                tex = find_best_texture(ib, catalog['paths'])
            ib_textures[ib] = tex

        # Create collection
        mod_name = safe_name(os.path.splitext(os.path.basename(ini_path))[0])
        coll = bpy.data.collections.new(mod_name)
        coll['migoto_ini_dir'] = mod_root
        coll['migoto_ini_path'] = ini_path

        # Store the clean texture list on the collection for the UI panels
        coll['migoto_tex_files'] = '\n'.join(catalog['paths'])

        context.scene.collection.children.link(coll)

        # Build texture assignment map from INI (all texture types)
        tex_assign_map = {}
        if self.load_special_textures:
            tex_assign_map = build_texture_assignment_map(ini_path, ini_dir, resources, resolved,
                                                          draw_calls, catalog=catalog)
            if tex_assign_map:
                total_types = sum(len(v) for v in tex_assign_map.values())
                print(f"  [Migoto] Special textures enabled: {total_types} textures across {len(tex_assign_map)} sections")
        else:
            print(f"  [Migoto] Special textures disabled (enable in import options to load LightMap/Normal/FX)")

        # APMI: one CommandList section often contains many parts with different
        # textures. Give every APMI draw its own material key / texture set.
        if any(dc.get('apmi_mode') for dc in draw_calls):
            apmi_tex = build_apmi_texture_map(ini_path, draw_calls, catalog, resolved, resources)
            for idx, dc in enumerate(draw_calls):
                if not dc.get('apmi_mode'):
                    continue
                key = f"{dc.get('section', '')}#apmi{idx}"
                dc['tex_key'] = key
                ta = apmi_tex.get(idx) or {}
                if not self.load_special_textures:
                    ta = {k: v for k, v in ta.items() if k == 'diffuse'}
                if ta:
                    tex_assign_map[key] = ta
                    section_tex_map[key] = ta
                    if ta.get('diffuse'):
                        section_textures[key] = ta['diffuse']
            print(f"  [Migoto] APMI texture assignments: {len(apmi_tex)} draw calls")

        # Create materials per draw call section
        materials = {}
        for dc in draw_calls:
            sec = dc.get('section', '')
            mkey = dc.get('tex_key') or sec
            if mkey in materials:
                continue
            tex_path = section_textures.get(mkey) or section_textures.get(sec)
            if not tex_path:
                ib = dc.get('ib_resource', '')
                tex_path = ib_textures.get(ib)
            mat_name = f"{mod_name}_{safe_name(mkey)}"
            is_hair = 'hair' in (sec + ' ' + str(dc.get('name', ''))).lower()

            # Merge: auto-classified slots first, explicit INI slot refs win
            tex_assign = dict(section_tex_map.get(mkey, {}) or section_tex_map.get(sec, {}))
            for tex_type, fp in tex_assign_map.get(mkey, {}).items():
                tex_assign.setdefault(tex_type, fp)
            if not tex_assign.get('diffuse') and tex_path:
                tex_assign['diffuse'] = tex_path
            if not tex_assign.get('diffuse'):
                tex_assign.pop('diffuse', None)

            if tex_assign and (len(tex_assign) > 1 or 'diffuse' not in tex_assign):
                materials[mkey] = make_material(mat_name, tex_assignments=tex_assign,
                                                alpha=is_hair)
                types_str = ', '.join(f"{k}:{os.path.basename(v)}" for k, v in tex_assign.items())
                print(f"  [Migoto] Material {mat_name} -> {types_str}")
            elif tex_assign:
                materials[mkey] = make_material(mat_name, diffuse=tex_assign.get('diffuse'),
                                                alpha=is_hair)
                print(f"  [Migoto] Material {mat_name} -> "
                      f"{os.path.basename(tex_assign.get('diffuse') or '')}")
            else:
                materials[mkey] = make_material(mat_name, alpha=is_hair)

        # Store texture assignments on collection for UI panel access
        coll['migoto_tex_assign'] = str(tex_assign_map) if tex_assign_map else '{}'

        obj_count = 0
        total_draws = len(draw_calls)
        print(f"  [Migoto] Creating meshes ({total_draws} draw calls)...")

        # Progress bar
        wm = context.window_manager
        wm.progress_begin(0, total_draws)

        if self.split_parts:
            for dc_idx, dc in enumerate(draw_calls):
                wm.progress_update(dc_idx)
                ib = dc.get('ib_resource')
                if not ib or not _resolve_lookup(mesh_data, ib):
                    continue

                md = _resolve_lookup(mesh_data, ib)
                positions = md['positions']
                uvs = md['uvs']
                indices = md['indices']

                if not positions or not indices:
                    continue

                # Extract triangles
                tris = []
                if dc['type'] == 'drawindexed':
                    for ti in range(dc['start_index'] // 3, (dc['start_index'] + dc['index_count']) // 3):
                        if ti * 3 + 2 < len(indices):
                            tris.append((indices[ti*3], indices[ti*3+1], indices[ti*3+2]))

                if not tris:
                    continue

                # Material from IB
                mat = materials.get(dc.get('tex_key') or dc.get('section'))

                obj, cnt = build_object(dc['name'], positions, uvs, tris, mat, coll,
                                        mirror_faces=net_mirror_x or self.mirror_y or self.mirror_z or self.flip_normals,
                                        blend_weights=md.get('blend_weights'))
                if cnt > 0:
                    obj_count += 1
                    # Remember the INI slots so "Auto Fill Textures" can
                    # rebuild the whole material, not just the base colour.
                    obj['migoto_section'] = dc.get('section', '')
                    dc_tex = section_textures.get(dc.get('tex_key') or dc.get('section')) or \
                        ib_textures.get(dc.get('ib_resource')) or ''
                    if dc_tex:
                        obj['migoto_default_tex'] = dc_tex
                    full_assign = dict(section_tex_map.get(dc.get('tex_key') or dc.get('section'), {}))
                    if full_assign:
                        obj['migoto_tex_assign'] = str(full_assign)
                    # Tag with variant condition
                    cond = dc.get('condition')
                    if cond:
                        obj['migoto_condition'] = cond
                        # Store parsed condition for toggle evaluation
                        cond_parts = parse_condition(cond)
                        if cond_parts:
                            obj['migoto_cond_parts'] = str(cond_parts)
        else:
            # Merge by IB
            ib_groups = {}
            for dc in draw_calls:
                ib = dc.get('ib_resource')
                if ib not in ib_groups:
                    ib_groups[ib] = []
                ib_groups[ib].append(dc)

            for ib, draws in ib_groups.items():
                if not ib or not _resolve_lookup(mesh_data, ib):
                    continue
                md = _resolve_lookup(mesh_data, ib)
                positions = md['positions']
                uvs = md['uvs']
                indices = md['indices']
                if not positions or not indices:
                    continue

                tris = []
                for dc in draws:
                    if dc['type'] == 'drawindexed':
                        for ti in range(dc['start_index'] // 3, (dc['start_index'] + dc['index_count']) // 3):
                            if ti * 3 + 2 < len(indices):
                                tris.append((indices[ti*3], indices[ti*3+1], indices[ti*3+2]))
                if tris:
                    if draws and draws[0].get('apmi_mode'):
                        mat = materials.get(draws[0].get('tex_key') or draws[0].get('section'))
                    else:
                        mat = materials.get(ib)
                    md = _resolve_lookup(mesh_data, ib)
                    obj, cnt = build_object(f"{mod_name}_merged", positions, uvs, tris, mat, coll,
                                            mirror_faces=net_mirror_x or self.mirror_y or self.mirror_z or self.flip_normals,
                                            blend_weights=md.get('blend_weights') if md else None)
                    if cnt > 0:
                        obj_count += 1
                        first_sec = draws[0].get('section', '') if draws else ''
                        obj['migoto_section'] = first_sec
                        obj['migoto_default_tex'] = ib_textures.get(ib) or ''
                        merged_key = draws[0].get('tex_key') or first_sec if draws else first_sec
                        merged_assign = dict(section_tex_map.get(merged_key, {}) or section_tex_map.get(first_sec, {}))
                        if merged_assign:
                            obj['migoto_tex_assign'] = str(merged_assign)

        wm.progress_end()

        # Auto-load game toggles from INI
        toggles = parse_ini_toggles(ini_path)
        if toggles:
            if not hasattr(context.scene, 'migoto_game_toggles'):
                context.scene.migoto_game_toggles = bpy.props.PointerProperty(type=MIGOTO_PG_game_toggles)
            gt = context.scene.migoto_game_toggles
            gt.toggles.clear()
            for t_data in toggles:
                item = gt.toggles.add()
                item.name = t_data['name']
                item.var = t_data['var']
                item.value = t_data['default']
                item.default = t_data['default']
                item.max_val = t_data.get('max', 1)
            # Store INI path
            coll['migoto_ini_path'] = ini_path
            print(f"  [Migoto] Loaded {len(toggles)} game toggles")

        self.report({'INFO'}, f"导入 {obj_count} 个对象 / Imported {obj_count} objects")
        return {'FINISHED'}


def menu_fn(self, context):
    self.layout.operator(IMPORT_OT_3dmigoto.bl_idname, text="3Dmigoto 模型 / 3Dmigoto Model (.ini)")


# ============================================================
# Variant Texture Switcher UI
# ============================================================

class MIGOTO_PG_texture_item(bpy.types.PropertyGroup):
    """贴图列表条目 / Texture list item"""
    name: bpy.props.StringProperty(name="Name")
    filepath: bpy.props.StringProperty(name="Path")
    category: bpy.props.StringProperty(name="Category")
    preview_icon: bpy.props.IntProperty(name="Preview Icon", default=0)
    tex_type: bpy.props.StringProperty(name="Texture Type", default='unknown')
    type_label: bpy.props.StringProperty(name="Type Label", default='未分类')
    type_short: bpy.props.StringProperty(name="Type Short", default='?')
    type_source: bpy.props.StringProperty(name="Type Source", default='')


TEXTURE_TYPE_FILTER_ITEMS = [
    ('all', '全部 / All', 'Show every texture'),
    ('diffuse', '基础 / Diffuse', 'Base colour maps'),
    ('normal', '法线 / Normal', 'Normal maps'),
    ('lightmap', '光照 / Light', 'Light maps'),
    ('materialmap', '材质 / Mask', 'Material and channel masks'),
    ('fx', '特效 / FX', 'Emissive and effect maps'),
    ('alpha', '透明 / Alpha', 'Alpha and opacity masks'),
    ('outline', '描边 / Outline', 'Outline maps'),
    ('shadow', '阴影 / AO', 'Ambient occlusion'),
    ('unknown', '未分类', 'Not classified'),
]


class MIGOTO_PG_texture_state(bpy.types.PropertyGroup):
    """贴图浏览器状态"""
    active_index: bpy.props.IntProperty(name="Active Texture", default=0)
    expanded_mod: bpy.props.StringProperty(name="Expanded MOD", default='')
    type_filter: bpy.props.EnumProperty(
        name="类型",
        description="按功能过滤贴图列表 / Filter textures by function",
        items=TEXTURE_TYPE_FILTER_ITEMS,
        default='all',
    )


class MIGOTO_PG_game_toggle(bpy.types.PropertyGroup):
    """游戏 MOD 开关变量"""
    name: bpy.props.StringProperty(name="显示名")
    var: bpy.props.StringProperty(name="变量名")
    value: bpy.props.IntProperty(name="值", default=0, min=0, max=10)
    default: bpy.props.IntProperty(name="默认值", default=0)
    max_val: bpy.props.IntProperty(name="最大值", default=1)


class MIGOTO_PG_game_toggles(bpy.types.PropertyGroup):
    """所有游戏开关"""
    toggles: bpy.props.CollectionProperty(type=MIGOTO_PG_game_toggle)
    active_index: bpy.props.IntProperty(default=0)


class MIGOTO_OT_load_textures(bpy.types.Operator):
    """加载选中对象所属MOD的贴图列表 / Load textures for selected object's MOD"""
    bl_idname = "migoto.load_textures"
    bl_label = "加载贴图列表 / Load Textures"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene

        # Find mod directory from selected object's collection
        mod_dir = None
        mod_name = None
        ini_path = None
        obj = context.active_object
        if obj:
            for coll in obj.users_collection:
                if 'migoto_ini_dir' in coll:
                    mod_dir = coll['migoto_ini_dir']
                    mod_name = coll.name
                    ini_path = coll.get('migoto_ini_path') or None
                    break

        if not mod_dir:
            for coll in bpy.data.collections:
                if 'migoto_ini_dir' in coll:
                    mod_dir = coll['migoto_ini_dir']
                    mod_name = coll.name
                    ini_path = coll.get('migoto_ini_path') or None
                    break

        if not mod_dir or not os.path.isdir(mod_dir):
            self.report({'ERROR'}, '未找到模型目录')
            return {'CANCELLED'}

        # Initialize texture list
        if not hasattr(scene, 'migoto_textures'):
            scene.migoto_textures = bpy.props.CollectionProperty(type=MIGOTO_PG_texture_item)
        scene.migoto_textures.clear()

        # Reset preview index
        if hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state.active_index = 0

        # Recreate preview collection (avoid stale icons)
        if 'default' in _preview_collections:
            bpy.utils.previews.remove(_preview_collections['default'])
        _preview_collections['default'] = bpy.utils.previews.new()
        pcoll = _preview_collections['default']

        # Rebuild the same INI-driven catalog used at import time:
        # whole-mod texture set, menu/UI art filtered out, types classified.
        tex_entries = []
        if ini_path and os.path.isfile(ini_path):
            catalog = build_texture_catalog(ini_path, mod_root=mod_dir)
            tex_entries = catalog['list']
        else:
            # No INI recorded (older import): scan the mod folder
            for root, dirs, files in os.walk(mod_dir):
                depth = root.replace(mod_dir, '').count(os.sep)
                dirs[:] = [d for d in dirs if d.lower() not in ('meshes', 'hlsl')]
                if depth >= 3:
                    dirs[:] = []
                for f in sorted(files):
                    if not f.lower().endswith('.dds'):
                        continue
                    fp = os.path.join(root, f)
                    if is_gui_texture(fp):
                        continue
                    rel = os.path.relpath(os.path.dirname(fp), mod_dir)
                    category = 'root' if rel == '.' else rel.replace('\\', '/')
                    tex_type, source, _conf = classify_texture_ex(
                        os.path.basename(fp), fp, (), probe=True)
                    tex_entries.append({
                        'path': fp, 'category': category, 'type': tex_type,
                        'type_source': source,
                        'type_label': _TEX_TYPE_LABELS.get(tex_type, tex_type),
                        'type_short': _TEX_TYPE_SHORT.get(tex_type, '?'),
                    })

        # Load previews
        for entry in tex_entries:
            fp = entry['path']
            category = entry.get('category', 'root')
            tex_type = entry.get('type', 'unknown')
            item = scene.migoto_textures.add()
            item.name = os.path.splitext(os.path.basename(fp))[0]
            item.filepath = fp
            item.category = category
            item.tex_type = tex_type
            item.type_label = entry.get('type_label') or _TEX_TYPE_LABELS.get(tex_type, tex_type)
            item.type_short = entry.get('type_short') or _TEX_TYPE_SHORT.get(tex_type, '?')
            item.type_source = entry.get('type_source', '')

            # Icons must show colors even when the alpha channel is empty,
            # so always build an opaque preview PNG instead of loading the
            # raw DDS (whose alpha would leave the icon blank).
            try:
                png_path = preview_png(fp)
                preview = pcoll.load(png_path, png_path, 'IMAGE')
                item.preview_icon = preview.icon_id
            except Exception:
                try:
                    preview = pcoll.load(fp, fp, 'IMAGE')
                    item.preview_icon = preview.icon_id
                except Exception:
                    item.preview_icon = 0

        self.report({'INFO'}, f'[{mod_name}] 加载 {len(scene.migoto_textures)} 张贴图')
        return {'FINISHED'}

class MIGOTO_OT_apply_texture(bpy.types.Operator):
    """应用贴图到选中对象 / Apply texture to selected object"""
    bl_idname = "migoto.apply_texture"
    bl_label = "应用贴图 / Apply Texture"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty()

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}

        fp = self.filepath
        if not os.path.exists(fp):
            self.report({'ERROR'}, '文件不存在')
            return {'CANCELLED'}

        # Load natively (alpha off unless the file really has alpha data)
        img_name = os.path.splitext(os.path.basename(fp))[0]
        img = load_dds(fp, img_name, use_alpha=_alpha_usable(fp))
        if not img:
            self.report({'ERROR'}, f'无法加载贴图 / Cannot load: {os.path.basename(fp)}')
            return {'CANCELLED'}

        # Find or create material
        mat = obj.active_material
        if not mat:
            mat = bpy.data.materials.new(name=obj.name + '_Material')
            mat.use_nodes = True
            obj.data.materials.append(mat)

        if not mat.use_nodes:
            mat.use_nodes = True

        # Find image texture node
        tex_node = None
        for node in mat.node_tree.nodes:
            if node.type == 'TEX_IMAGE':
                tex_node = node
                break

        if not tex_node:
            tex_node = mat.node_tree.nodes.new('ShaderNodeTexImage')
            tex_node.location = (-300, 0)
            for node in mat.node_tree.nodes:
                if node.type == 'BSDF_PRINCIPLED':
                    mat.node_tree.links.new(tex_node.outputs['Color'], node.inputs['Base Color'])
                    break

        tex_node.image = img

        self.report({'INFO'}, f'已应用: {img_name}')
        return {'FINISHED'}


class MIGOTO_OT_select_texture(bpy.types.Operator):
    """选择贴图预览 / Select texture for preview"""
    bl_idname = "migoto.select_texture"
    bl_label = "Preview"
    bl_options = {'REGISTER'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        if hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state.active_index = self.index
        return {'FINISHED'}


class MIGOTO_OT_apply_texture_from_list(bpy.types.Operator):
    """从列表应用贴图 / Apply texture from list"""
    bl_idname = "migoto.apply_texture_from_list"
    bl_label = "Apply"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_textures') or self.index >= len(scene.migoto_textures):
            return {'CANCELLED'}
        item = scene.migoto_textures[self.index]

        # Update preview index
        if hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state.active_index = self.index

        # Apply directly (load_dds handles DDS conversion to temp)
        bpy.ops.migoto.apply_texture(filepath=item.filepath)
        return {'FINISHED'}


class MIGOTO_OT_clear_textures(bpy.types.Operator):
    """清空贴图列表 / Clear texture list"""
    bl_idname = "migoto.clear_textures"
    bl_label = "清空贴图 / Clear Textures"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        if hasattr(scene, 'migoto_textures'):
            scene.migoto_textures.clear()
        if hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state.active_index = 0
        self.report({'INFO'}, '已清空贴图列表')
        return {'FINISHED'}


class MIGOTO_OT_toggle_mod_textures(bpy.types.Operator):
    """展开/收起MOD贴图列表 / Expand/collapse MOD texture list"""
    bl_idname = "migoto.toggle_mod_textures"
    bl_label = "Toggle MOD Textures"
    bl_options = {'REGISTER'}

    mod_name: bpy.props.StringProperty()

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state = bpy.props.PointerProperty(type=MIGOTO_PG_texture_state)
        tex_state = scene.migoto_tex_state
        if tex_state.expanded_mod == self.mod_name:
            tex_state.expanded_mod = ''  # Collapse
        else:
            tex_state.expanded_mod = self.mod_name  # Expand
        return {'FINISHED'}


class MIGOTO_OT_select_mod_texture(bpy.types.Operator):
    """选择贴图预览 / Select texture for preview"""
    bl_idname = "migoto.select_mod_texture"
    bl_label = "Preview"
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty()
    tex_name: bpy.props.StringProperty()

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_tex_state'):
            scene.migoto_tex_state = bpy.props.PointerProperty(type=MIGOTO_PG_texture_state)
        tex_state = scene.migoto_tex_state

        # Load preview image (opaque PNG so empty alpha channels do not hide it)
        img_key = f'migoto_preview2_{self.tex_name}'
        if img_key not in bpy.data.images and os.path.exists(self.filepath):
            try:
                fp = preview_png(self.filepath)
                img = bpy.data.images.load(fp)
                img.name = img_key
                img.alpha_mode = 'NONE'
            except Exception:
                pass

        # Update preview index in the texture list
        if hasattr(scene, 'migoto_textures'):
            for i, item in enumerate(scene.migoto_textures):
                if item.name == self.tex_name:
                    tex_state.active_index = i
                    break

        return {'FINISHED'}


class MIGOTO_OT_apply_mod_texture(bpy.types.Operator):
    """应用贴图到选中对象 / Apply texture to selected object"""
    bl_idname = "migoto.apply_mod_texture"
    bl_label = "Apply Texture"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty()

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}

        fp = self.filepath
        if not os.path.exists(fp):
            self.report({'ERROR'}, '文件不存在')
            return {'CANCELLED'}

        # Load natively (alpha off unless the file really has alpha data)
        img_name = os.path.splitext(os.path.basename(fp))[0]
        img = load_dds(fp, img_name, use_alpha=_alpha_usable(fp))
        if not img:
            self.report({'ERROR'}, f'无法加载贴图 / Cannot load: {os.path.basename(fp)}')
            return {'CANCELLED'}

        # Find or create material
        mat = obj.active_material
        if not mat:
            mat = bpy.data.materials.new(name=obj.name + '_Material')
            mat.use_nodes = True
            obj.data.materials.append(mat)
        if not mat.use_nodes:
            mat.use_nodes = True

        # Find texture node
        bsdf = None
        tex_node = None
        for node in mat.node_tree.nodes:
            if node.type == 'BSDF_PRINCIPLED':
                bsdf = node
            if node.type == 'TEX_IMAGE':
                tex_node = node

        if not tex_node:
            tex_node = mat.node_tree.nodes.new('ShaderNodeTexImage')
            tex_node.location = (-600, 0)

        tex_node.image = img

        # Connect to BSDF
        if bsdf:
            # Clear existing connections from this tex node
            for link in list(mat.node_tree.links):
                if link.from_node == tex_node:
                    mat.node_tree.links.remove(link)
            mat.node_tree.links.new(tex_node.outputs['Color'], bsdf.inputs['Base Color'])

        self.report({'INFO'}, f'已应用: {img_name}')
        return {'FINISHED'}


class MIGOTO_OT_export_textures(bpy.types.Operator):
    """Export all textures to a folder (DDS auto-converts to PNG)"""
    bl_idname = "migoto.export_textures"
    bl_label = "导出贴图 / Export Textures"
    bl_options = {'REGISTER', 'UNDO'}

    directory: bpy.props.StringProperty(
        name="输出目录 / Output Directory",
        description="导出贴图的目标文件夹 / Folder to export textures to",
        subtype='DIR_PATH',
    )

    def execute(self, context):
        out_dir = self.directory
        if not out_dir or not os.path.isdir(out_dir):
            self.report({'ERROR'}, 'Invalid output directory')
            return {'CANCELLED'}

        exported = 0
        skipped = 0
        seen = set()

        def export_file(src):
            nonlocal exported, skipped
            if not src or not os.path.exists(src):
                return
            fname = os.path.basename(src)
            if fname in seen:
                return
            seen.add(fname)

            # DDS -> PNG conversion
            if src.lower().endswith('.dds'):
                try:
                    from PIL import Image as PILImage
                    png_name = os.path.splitext(fname)[0] + '.png'
                    dst = os.path.join(out_dir, png_name)
                    PILImage.open(src).save(dst)
                    exported += 1
                    print(f"  [Migoto] {fname} -> {png_name}")
                except ImportError:
                    print(f"  [Migoto] Pillow not installed, cannot convert {fname}")
                except Exception as e:
                    print(f"  [Migoto] Convert failed: {fname}: {e}")
            else:
                # Non-DDS: copy as-is
                import shutil
                dst = os.path.join(out_dir, fname)
                try:
                    shutil.copy2(src, dst)
                    exported += 1
                    print(f"  [Migoto] {fname}")
                except Exception as e:
                    print(f"  [Migoto] Copy failed: {fname}: {e}")

        # Collect from materials
        for mat in bpy.data.materials:
            if not mat.use_nodes:
                continue
            for node in mat.node_tree.nodes:
                if node.type == 'TEX_IMAGE' and node.image:
                    export_file(bpy.path.abspath(node.image.filepath))

        # Collect from variants
        if hasattr(context.scene, 'migoto_variants'):
            for mat_var in context.scene.migoto_variants.materials:
                for variant in mat_var.variants:
                    export_file(variant.filepath)

        self.report({'INFO'}, f'Exported {exported} textures to {out_dir}')
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}


class MIGOTO_PG_mesh_group_item(bpy.types.PropertyGroup):
    """单个对象在分组中的条目"""
    obj_name: bpy.props.StringProperty(name="Object Name")


class MIGOTO_PG_mesh_group(bpy.types.PropertyGroup):
    """网格变体分组"""
    name: bpy.props.StringProperty(name="分组名 / Group Name", default="Group")
    items: bpy.props.CollectionProperty(type=MIGOTO_PG_mesh_group_item)
    active_index: bpy.props.IntProperty(name="Active", default=0)


class MIGOTO_PG_mesh_groups(bpy.types.PropertyGroup):
    """所有分组"""
    groups: bpy.props.CollectionProperty(type=MIGOTO_PG_mesh_group)
    active_group: bpy.props.IntProperty(name="Active Group", default=0)


class MIGOTO_PG_bone_item(bpy.types.PropertyGroup):
    """骨骼列表项"""
    name: bpy.props.StringProperty(name="Bone Name")
    is_mmd: bpy.props.BoolProperty(name="Is MMD", default=False)
    skip: bpy.props.BoolProperty(name="屏蔽 / Skip", default=False,
                                 description="自动匹配跳过这根骨骼 / Auto Match ignores this bone")


class MIGOTO_PG_group_candidate(bpy.types.PropertyGroup):
    """骨骼绑定的候选顶点组"""
    name: bpy.props.StringProperty(name="Group Name")
    score: bpy.props.FloatProperty(name="Average Distance", default=0.0)
    vertices: bpy.props.IntProperty(name="Weighted Vertices", default=0)


_keep_popup_busy = False
_extract_dialog_op = None


def _highlight_mesh_in_view(context, mesh_name):
    """Select a mesh object so it gets an outline highlight in the 3D view."""
    if context is None:
        return
    obj = bpy.data.objects.get(mesh_name)
    if obj is None or obj.type != 'MESH':
        return
    try:
        view_layer = context.view_layer
        for other in view_layer.objects:
            if other.select_get():
                other.select_set(False)
        obj.select_set(True)
        view_layer.objects.active = obj
    except Exception:
        pass


def _on_keep_item_preview_update(self, context):
    if _keep_popup_busy or not self.preview:
        return
    try:
        op = _extract_dialog_op
        if op is not None:
            for item in op.keep_items:
                if item.name != self.name and item.preview:
                    item.preview = False
    except Exception:
        pass
    _highlight_mesh_in_view(context, self.name)


class MIGOTO_PG_keep_mesh_item(bpy.types.PropertyGroup):
    """提取 MMD 骨架时可选择保留的网格"""
    name: bpy.props.StringProperty(name="网格 / Mesh")
    keep: bpy.props.BoolProperty(name="保留 / Keep", default=False)
    preview: bpy.props.BoolProperty(name="高亮 / Preview", default=False,
                                    update=_on_keep_item_preview_update)
    shape_keys: bpy.props.IntProperty(name="形态键数", default=0)


class MIGOTO_PG_physics_weight_item(bpy.types.PropertyGroup):
    """可选入物理批次的顶点组"""
    name: bpy.props.StringProperty(name="顶点组 / Group")
    selected: bpy.props.BoolProperty(name="选择 / Select", default=False)
    weight_total: bpy.props.FloatProperty(name="权重和 / Weight Total", default=0.0)
    vertex_count: bpy.props.IntProperty(name="顶点数 / Vertices", default=0)


class MIGOTO_PG_physics_state(bpy.types.PropertyGroup):
    """自动生成 MMD 物理骨骼的状态"""
    items: bpy.props.CollectionProperty(type=MIGOTO_PG_physics_weight_item)
    active_index: bpy.props.IntProperty(default=0)
    batch_name: bpy.props.StringProperty(name="名称 / Name", default='Physics')
    shape: bpy.props.EnumProperty(
        name="刚体形状",
        items=[
            ('AUTO', '自动 / Auto', '按名称识别头发(柱体) / 裙子(立方体)，其他按权重范围判断'),
            ('CAPSULE', '柱体 / Capsule', '头发、长发、丝带等'),
            ('BOX', '立方体 / Box', '裙子、衣摆、披风等'),
            ('SPHERE', '球体 / Sphere', '团状小部件'),
        ],
        default='AUTO',
    )
    stiffness: bpy.props.FloatProperty(
        name="柔软度 / Softness", default=0.5, min=0.0, max=1.0,
        description="0=允许更大的摆动，1=更硬、回弹更强")
    collision_group: bpy.props.IntProperty(
        name="碰撞组 / Collision Group", default=5, min=0, max=15,
        description="MMD 碰撞组 0-15；头发常用 5，裙摆常用 7")
    collision_ignore_mask: bpy.props.BoolVectorProperty(
        name="碰撞屏蔽组 / Ignore Collision Groups", size=16, subtype='LAYER',
        default=(False,) * 16,
        description="可多选要忽略（不碰撞）的碰撞组；本批所属组会自动屏蔽，避免同批互相碰撞")
    mass: bpy.props.FloatProperty(
        name="质量 / Mass", default=1.0, min=0.001, max=1000.0,
        description="生成的动态刚体质量")
    friction: bpy.props.FloatProperty(
        name="摩擦 / Friction", default=0.0, min=0.0, max=1.0)
    bounce: bpy.props.FloatProperty(
        name="弹力 / Bounce", default=0.0, min=0.0, max=1.0)
    linear_damping: bpy.props.FloatProperty(
        name="线性阻尼 / Linear Damping", default=0.04, min=0.0, max=1.0,
        description="MMD Tools 默认 0.04；越接近 1 下落越慢")
    angular_damping: bpy.props.FloatProperty(
        name="角阻尼 / Angular Damping", default=0.1, min=0.0, max=1.0,
        description="MMD Tools 默认 0.1")
    gravity_z: bpy.props.FloatProperty(
        name="重力 Z / Gravity Z", default=-9.81, min=-100.0, max=100.0,
        description="全局重力 Z；MMD 默认 -9.81。质量不会改变自由落体加速度")
    defaults_migrated: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    last_report: bpy.props.StringProperty(name="上次结果", default='')
    preview_mesh: bpy.props.StringProperty(name="预览网格", default='')
    manual_start: bpy.props.FloatVectorProperty(
        name="起点 / Start", size=3, subtype='XYZ', default=(0.0, 0.0, 1.0))
    manual_end: bpy.props.FloatVectorProperty(
        name="终点 / End", size=3, subtype='XYZ', default=(0.0, 0.0, 0.6))
    manual_count: bpy.props.IntProperty(
        name="骨骼数量 / Count", default=5, min=2, max=64,
        description="从起点到终点平均分成多少根等长骨链")


class MIGOTO_UL_physics_weights(bpy.types.UIList):
    """自动生成物理的顶点组多选列表"""
    bl_idname = "MIGOTO_UL_physics_weights"

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row(align=True)
            op = row.operator('migoto.physics_toggle_weight', text=item.name,
                              icon='CHECKBOX_HLT' if item.selected else 'CHECKBOX_DEHLT',
                              depress=item.selected)
            op.group_name = item.name
            row.label(text=f'{item.vertex_count} 顶点')
            op = row.operator('migoto.bind_group_to_bone', text='', icon='LINKED')
            op.group_name = item.name
            op = row.operator('migoto.rename_vertex_group', text='', icon='GREASEPENCIL')
            op.old_name = item.name
            op = row.operator('migoto.delete_weight_group', text='', icon='X')
            op.group_name = item.name
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text=item.name)


class MIGOTO_UL_bone_list(bpy.types.UIList):
    """骨骼列表(带滚动条)"""
    bl_idname = "MIGOTO_UL_bone_list"

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row(align=True)
            bone_icon = 'HIDE_ON' if item.skip else ('CHECKBOX_HLT' if item.is_mmd else 'ERROR')
            label = item.name + (' [屏蔽]' if item.skip else '')
            row.label(text=label, icon=bone_icon)
            arm = _active_armature(context)
            if arm:
                op = row.operator('migoto.toggle_bone_skip', text='',
                                  icon='HIDE_ON' if item.skip else 'HIDE_OFF')
                op.bone_name = item.name
                op.armature_name = arm.name
            # Select button
            op = row.operator('migoto.select_bone', text='', icon='BONE_DATA')
            op.bone_name = item.name
            if arm:
                op.armature_name = arm.name
            # Delete button for non-MMD bones
            if not item.is_mmd:
                op = row.operator('migoto.delete_bone', text='', icon='TRASH')
                op.bone_name = item.name
                if arm and arm.type == 'ARMATURE':
                    op.armature_name = arm.name
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text=item.name)


class MIGOTO_OT_add_group(bpy.types.Operator):
    """添加分组 / Add Group"""
    bl_idname = "migoto.add_group"
    bl_label = "Add Group"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_mesh_groups'):
            scene.migoto_mesh_groups = bpy.props.PointerProperty(type=MIGOTO_PG_mesh_groups)
        mg = scene.migoto_mesh_groups
        g = mg.groups.add()
        g.name = f"分组 {len(mg.groups)}"
        mg.active_group = len(mg.groups) - 1
        return {'FINISHED'}


class MIGOTO_OT_remove_group(bpy.types.Operator):
    """删除分组 / Remove Group"""
    bl_idname = "migoto.remove_group"
    bl_label = "Remove Group"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if 0 <= self.index < len(mg.groups):
            # Unhide all objects in this group
            group = mg.groups[self.index]
            for item in group.items:
                obj = bpy.data.objects.get(item.obj_name)
                if obj:
                    obj.hide_viewport = False
                    obj.hide_render = False
            mg.groups.remove(self.index)
            # Adjust active_group
            if mg.active_group >= len(mg.groups):
                mg.active_group = max(0, len(mg.groups) - 1)
        return {'FINISHED'}


class MIGOTO_OT_add_obj_to_group(bpy.types.Operator):
    """添加选中对象到分组 / Add selected objects to group"""
    bl_idname = "migoto.add_obj_to_group"
    bl_label = "Add Selected"
    bl_options = {'REGISTER', 'UNDO'}

    group_index: bpy.props.IntProperty()

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if self.group_index >= len(mg.groups):
            return {'CANCELLED'}
        group = mg.groups[self.group_index]
        existing = {item.obj_name for item in group.items}
        added = 0
        for obj in context.selected_objects:
            if obj.type == 'MESH' and obj.name not in existing:
                item = group.items.add()
                item.obj_name = obj.name
                added += 1
        # Hide all but first
        if len(group.items) > 1:
            for i, item in enumerate(group.items):
                obj = bpy.data.objects.get(item.obj_name)
                if obj:
                    obj.hide_viewport = (i != 0)
                    obj.hide_render = (i != 0)
                    group.active_index = 0
        self.report({'INFO'}, f'添加 {added} 个对象 / Added {added} objects')
        return {'FINISHED'}


class MIGOTO_OT_remove_obj_from_group(bpy.types.Operator):
    """从分组移除对象 / Remove object from group"""
    bl_idname = "migoto.remove_obj_from_group"
    bl_label = "Remove"
    bl_options = {'REGISTER', 'UNDO'}

    group_index: bpy.props.IntProperty()
    item_index: bpy.props.IntProperty()

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if self.group_index >= len(mg.groups):
            return {'CANCELLED'}
        group = mg.groups[self.group_index]
        if 0 <= self.item_index < len(group.items):
            # Unhide this object
            obj = bpy.data.objects.get(group.items[self.item_index].obj_name)
            if obj:
                obj.hide_viewport = False
                obj.hide_render = False
            group.items.remove(self.item_index)
        return {'FINISHED'}


class MIGOTO_OT_toggle_obj_visibility(bpy.types.Operator):
    """切换对象可见性 / Toggle object visibility"""
    bl_idname = "migoto.toggle_obj_visibility"
    bl_label = "Toggle"
    bl_options = {'REGISTER', 'UNDO'}

    obj_name: bpy.props.StringProperty()

    def execute(self, context):
        obj = bpy.data.objects.get(self.obj_name)
        if obj:
            obj.hide_viewport = not obj.hide_viewport
            obj.hide_render = not obj.hide_render
        return {'FINISHED'}


class MIGOTO_OT_highlight_obj(bpy.types.Operator):
    """高亮选中对象(3D视图描边) / Highlight object in viewport"""
    bl_idname = "migoto.highlight_obj"
    bl_label = "Highlight"
    bl_options = {'REGISTER', 'UNDO'}

    obj_name: bpy.props.StringProperty()

    def execute(self, context):
        obj = bpy.data.objects.get(self.obj_name)
        if not obj:
            self.report({'WARNING'}, f'Object not found: {self.obj_name}')
            return {'CANCELLED'}
        # Deselect all
        bpy.ops.object.select_all(action='DESELECT')
        # Make visible if hidden
        obj.hide_viewport = False
        # Select and set active (Blender draws orange outline)
        obj.select_set(True)
        context.view_layer.objects.active = obj
        # Focus viewport on the object
        bpy.ops.object.select_all(action='DESELECT')
        obj.select_set(True)
        context.view_layer.objects.active = obj
        for area in context.screen.areas:
            if area.type == 'VIEW_3D':
                override = context.copy()
                override['area'] = area
                override['region'] = area.regions[-1]
                try:
                    with context.temp_override(**override):
                        bpy.ops.view3d.view_selected(use_all_regions=False)
                except Exception:
                    pass
                break
        return {'FINISHED'}


class MIGOTO_OT_show_all_in_group(bpy.types.Operator):
    """显示组内全部 / Show all in group"""
    bl_idname = "migoto.show_all_in_group"
    bl_label = "Show All"
    bl_options = {'REGISTER', 'UNDO'}

    group_index: bpy.props.IntProperty()

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if self.group_index < len(mg.groups):
            for item in mg.groups[self.group_index].items:
                obj = bpy.data.objects.get(item.obj_name)
                if obj:
                    obj.hide_viewport = False
                    obj.hide_render = False
        return {'FINISHED'}


class MIGOTO_OT_hide_all_in_group(bpy.types.Operator):
    """隐藏组内全部 / Hide all in group"""
    bl_idname = "migoto.hide_all_in_group"
    bl_label = "Hide All"
    bl_options = {'REGISTER', 'UNDO'}

    group_index: bpy.props.IntProperty()

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if self.group_index < len(mg.groups):
            for item in mg.groups[self.group_index].items:
                obj = bpy.data.objects.get(item.obj_name)
                if obj:
                    obj.hide_viewport = True
                    obj.hide_render = True
        return {'FINISHED'}


class MIGOTO_OT_select_group(bpy.types.Operator):
    """选择分组 / Select group"""
    bl_idname = "migoto.select_group"
    bl_label = "Select Group"
    bl_options = {'REGISTER'}

    group_index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        if hasattr(scene, 'migoto_mesh_groups'):
            mg = scene.migoto_mesh_groups
            if 0 <= self.group_index < len(mg.groups):
                mg.active_group = self.group_index
        return {'FINISHED'}


class MIGOTO_OT_rename_group(bpy.types.Operator):
    """重命名分组 / Rename Group"""
    bl_idname = "migoto.rename_group"
    bl_label = "Rename"
    bl_options = {'REGISTER', 'UNDO'}

    group_index: bpy.props.IntProperty()
    new_name: bpy.props.StringProperty(name="Name", default="Group")

    def execute(self, context):
        mg = context.scene.migoto_mesh_groups
        if 0 <= self.group_index < len(mg.groups):
            mg.groups[self.group_index].name = self.new_name
        return {'FINISHED'}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)


class MIGOTO_OT_auto_group(bpy.types.Operator):
    """自动按INI条件分组 / Auto-group by INI conditions"""
    bl_idname = "migoto.auto_group"
    bl_label = "Auto Group"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_mesh_groups'):
            scene.migoto_mesh_groups = bpy.props.PointerProperty(type=MIGOTO_PG_mesh_groups)
        mg = scene.migoto_mesh_groups

        # Find collection from selected object
        target_coll = None
        obj = context.active_object
        if obj:
            for coll in obj.users_collection:
                if 'migoto_ini_dir' in coll:
                    target_coll = coll
                    break

        # Fallback: first migoto collection
        if not target_coll:
            for coll in bpy.data.collections:
                if 'migoto_ini_dir' in coll:
                    target_coll = coll
                    break

        if not target_coll:
            self.report({'INFO'}, '未找到导入模型 / No imported model found')
            return {'CANCELLED'}

        # Remove existing groups for this collection only
        prefix = f'[{target_coll.name}]'
        to_remove = [i for i, g in enumerate(mg.groups) if g.name.startswith(prefix)]
        for i in reversed(to_remove):
            mg.groups.remove(i)

        # Parse conditions from this collection's objects
        import re as _re
        var_groups = {}  # var_name -> {value -> [obj_name, ...]}
        no_cond_objects = []

        for obj in target_coll.objects:
            if obj.type != 'MESH':
                continue
            cond = obj.get('migoto_condition', None)
            if cond:
                match = _re.match(r'(\$\w+)\s*==\s*', cond)
                if match:
                    var_name = match.group(1)
                    value = cond
                else:
                    var_name = 'other'
                    value = cond
                if var_name not in var_groups:
                    var_groups[var_name] = {}
                if value not in var_groups[var_name]:
                    var_groups[var_name][value] = []
                var_groups[var_name][value].append(obj.name)
            else:
                no_cond_objects.append(obj.name)

        if not var_groups and not no_cond_objects:
            self.report({'INFO'}, '未找到变体条件 / No variant conditions found')
            return {'CANCELLED'}

        # Create groups with MOD prefix
        for var_name, values in sorted(var_groups.items()):
            g = mg.groups.add()
            g.name = f'{prefix} {var_name}'
            for value, obj_names in sorted(values.items()):
                for oname in obj_names:
                    item = g.items.add()
                    item.obj_name = oname
            for item in g.items:
                o = bpy.data.objects.get(item.obj_name)
                if o:
                    o.hide_viewport = False
                    o.hide_render = False

        if no_cond_objects:
            g = mg.groups.add()
            g.name = f'{prefix} 常显 / Always Visible'
            for oname in no_cond_objects:
                item = g.items.add()
                item.obj_name = oname

        self.report({'INFO'}, f'[{target_coll.name}] 创建 {len(mg.groups)} 个分组')
        return {'FINISHED'}


class MIGOTO_UL_mesh_group_items(bpy.types.UIList):
    """网格变体列表项(带勾选框和高亮按钮)"""
    bl_idname = "MIGOTO_UL_mesh_group_items"

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        obj = bpy.data.objects.get(item.obj_name)
        row = layout.row(align=True)

        # Visibility toggle
        is_visible = obj and not obj.hide_viewport
        vis_icon = 'CHECKBOX_HLT' if is_visible else 'CHECKBOX_DEHLT'
        op = row.operator('migoto.toggle_obj_visibility', text='', icon=vis_icon)
        op.obj_name = item.obj_name

        # Object name
        row.label(text=item.obj_name, icon='OBJECT_DATA')

        # Highlight button
        op = row.operator('migoto.highlight_obj', text='', icon='RESTRICT_SELECT_OFF')
        op.obj_name = item.obj_name

        # Remove button - find group index by matching data (the group) in mesh_groups
        mg = context.scene.migoto_mesh_groups
        g_idx = -1
        for gi, g in enumerate(mg.groups):
            if g.name == data.name:
                g_idx = gi
                break
        if g_idx >= 0:
            op = row.operator('migoto.remove_obj_from_group', text='', icon='TRASH')
            op.group_index = g_idx
            op.item_index = index


class MIGOTO_UL_mesh_groups(bpy.types.UIList):
    """分组列表(左侧选择)"""
    bl_idname = "MIGOTO_UL_mesh_groups"

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        row = layout.row(align=True)
        row.label(text=item.name, icon='GROUP')
        # Show item count
        row.label(text=f'({len(item.items)})')


class MIGOTO_UL_texture_list(bpy.types.UIList):
    """贴图列表(带预览和应用按钮)"""
    bl_idname = "MIGOTO_UL_texture_list"

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        row = layout.row(align=True)

        # Preview icon
        if item.preview_icon:
            row.label(text='', icon_value=item.preview_icon)

        # Function tag ([LIGHT], [NORM], [MASK] ...)
        short = getattr(item, 'type_short', '') or ''
        if short and short != '?':
            row.label(text=f'[{short}]')

        # Category tag (short)
        cat = item.category or ''
        if cat and cat != 'root':
            row.label(text=f'[{cat[:6]}]', icon='FILE_FOLDER')

        # Texture name - click to preview
        op = row.operator('migoto.select_texture', text=item.name, icon='IMAGE_DATA')
        op.index = index

        # Apply button
        op = row.operator('migoto.apply_texture_from_list', text='', icon='IMPORT')
        op.index = index

    def filter_items(self, context, data, propname):
        """Filter by the search string and by texture function."""
        items = getattr(data, propname)
        flags = [self.bitflag_filter_item] * len(items)
        type_filter = 'all'
        scene = getattr(context, 'scene', None)
        state = getattr(scene, 'migoto_tex_state', None) if scene else None
        if state is not None:
            type_filter = getattr(state, 'type_filter', 'all') or 'all'
        flt = (self.filter_name or '').lower()
        for i, item in enumerate(items):
            if type_filter != 'all' and getattr(item, 'tex_type', '') != type_filter:
                flags[i] &= ~self.bitflag_filter_item
                continue
            if flt and flt not in item.name.lower() and flt not in (item.category or '').lower() \
                    and flt not in (getattr(item, 'tex_type', '') or '').lower():
                flags[i] &= ~self.bitflag_filter_item
        return flags, []


class MIGOTO_PT_mesh_groups(bpy.types.Panel):
    """网格变体分组面板"""
    bl_label = "网格变体 / Mesh Variants"
    bl_idname = "MIGOTO_PT_mesh_groups"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 1

    def _draw_group(self, layout, mg, g_idx, group, display_name):
        """Draw a single group with its items and controls."""
        grp_box = layout.box()
        is_active = (g_idx == mg.active_group)

        # Group header row
        row = grp_box.row(align=True)
        row.scale_y = 1.2
        icon = 'TRIA_DOWN' if is_active else 'TRIA_RIGHT'
        op = row.operator('migoto.select_group', text=display_name, icon=icon)
        op.group_index = g_idx
        # Rename button
        op = row.operator('migoto.rename_group', text='', icon='GREASEPENCIL')
        op.group_index = g_idx
        # Remove button
        op = row.operator('migoto.remove_group', text='', icon='X')
        op.index = g_idx

        if not is_active:
            return

        # Add selected button
        op = grp_box.operator('migoto.add_obj_to_group', text='添加选中 / Add Selected', icon='ADD')
        op.group_index = g_idx

        # Show items
        if len(group.items) > 0:
            for i_idx, item in enumerate(group.items):
                obj = bpy.data.objects.get(item.obj_name)
                row = grp_box.row(align=True)
                is_visible = obj and not obj.hide_viewport
                vis_icon = 'CHECKBOX_HLT' if is_visible else 'CHECKBOX_DEHLT'
                op = row.operator('migoto.toggle_obj_visibility', text='', icon=vis_icon)
                op.obj_name = item.obj_name
                row.label(text=item.obj_name)
                op = row.operator('migoto.highlight_obj', text='', icon='RESTRICT_SELECT_OFF')
                op.obj_name = item.obj_name
                # Remove from group
                op = row.operator('migoto.remove_obj_from_group', text='', icon='TRASH')
                op.group_index = g_idx
                op.item_index = i_idx

            # Show all / Hide all
            row = grp_box.row(align=True)
            op = row.operator('migoto.show_all_in_group', text='全部显示', icon='HIDE_OFF')
            op.group_index = g_idx
            op = row.operator('migoto.hide_all_in_group', text='全部隐藏', icon='HIDE_ON')
            op.group_index = g_idx
        else:
            grp_box.label(text='无部件 / No items')

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        # Auto-group button
        row = layout.row(align=True)
        row.operator('migoto.auto_group', text='自动分组 / Auto Group', icon='FILTER')
        row.operator('migoto.add_group', text='添加分组 / Add Group', icon='ADD')

        if not hasattr(scene, 'migoto_mesh_groups'):
            return
        mg = scene.migoto_mesh_groups

        if not mg.groups:
            layout.label(text='无分组 / No groups')
            return

        # Group by MOD prefix: extract [MOD名] from group name
        mod_groups = {}  # mod_prefix -> [(group_index, group, display_name)]
        no_prefix = []
        for g_idx, group in enumerate(mg.groups):
            if group.name.startswith('['):
                end = group.name.index(']')
                mod_prefix = group.name[:end+1]
                display_name = group.name[end+1:].strip()
                if mod_prefix not in mod_groups:
                    mod_groups[mod_prefix] = []
                mod_groups[mod_prefix].append((g_idx, group, display_name))
            else:
                no_prefix.append((g_idx, group, group.name))

        # Draw each MOD in its own box
        for mod_prefix, items in mod_groups.items():
            box = layout.box()
            row = box.row()
            row.scale_y = 1.3
            row.label(text=f'🎮 {mod_prefix}', icon='OUTLINER_COLLECTION')
            for g_idx, group, display_name in items:
                self._draw_group(box, mg, g_idx, group, display_name)

        # Groups without MOD prefix
        if no_prefix:
            box = layout.box()
            row = box.row()
            row.scale_y = 1.3
            row.label(text='其他 / Other', icon='GROUP')
            for g_idx, group, display_name in no_prefix:
                self._draw_group(box, mg, g_idx, group, display_name)


class MIGOTO_PT_panel(bpy.types.Panel):
    """3Dmigoto 主面板"""
    bl_label = "3Dmigoto"
    bl_idname = "MIGOTO_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        # Import button
        layout.operator('import_scene.migoto_model', text='导入模型 / Import Model', icon='IMPORT')
        layout.separator()

        # Export textures
        layout.operator('migoto.export_textures', text='导出贴图 / Export Textures', icon='EXPORT')
        layout.separator()

        # Texture browser (for selected object)
        obj = context.active_object
        if obj and obj.type == 'MESH':
            box = layout.box()
            box.label(text=f'贴图浏览器 / Texture Browser', icon='TEXTURE')
            box.label(text=f'对象: {obj.name}', icon='OBJECT_DATA')

            # Current texture
            if obj.active_material and obj.active_material.use_nodes:
                for node in obj.active_material.node_tree.nodes:
                    if node.type == 'TEX_IMAGE' and node.image:
                        img = node.image
                        box.label(text=f'当前: {img.name}', icon='IMAGE_DATA')
                        break

            # Show which MOD
            mod_name = None
            for coll in obj.users_collection:
                if 'migoto_ini_dir' in coll:
                    mod_name = coll.name
                    break
            if mod_name:
                box.label(text=f'MOD: {mod_name}', icon='OUTLINER_COLLECTION')

            # Load/Clear buttons
            row = box.row(align=True)
            row.operator('migoto.load_textures', text='加载贴图 / Load', icon='FILE_FOLDER')
            row.operator('migoto.clear_textures', text='清空 / Clear', icon='X')

            if not hasattr(scene, 'migoto_textures') or len(scene.migoto_textures) == 0:
                for coll in bpy.data.collections:
                    if 'migoto_ini_dir' in coll:
                        box.label(text='提示: 点击上方按钮加载贴图列表', icon='INFO')
                        break
                return

            if not hasattr(scene, 'migoto_tex_state'):
                scene.migoto_tex_state = bpy.props.PointerProperty(type=MIGOTO_PG_texture_state)
            tex_state = scene.migoto_tex_state

            # Texture type summary + filter
            counts = {}
            for it in scene.migoto_textures:
                t = getattr(it, 'tex_type', 'unknown') or 'unknown'
                counts[t] = counts.get(t, 0) + 1
            summary = '  '.join(
                f'{_TEX_TYPE_SHORT.get(t, t)}:{n}'
                for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
            row = box.row()
            row.label(text=summary, icon='FILTER')
            box.prop(tex_state, 'type_filter', text='类型 / Type')

            # Large preview of selected texture
            if 0 <= tex_state.active_index < len(scene.migoto_textures):
                active_item = scene.migoto_textures[tex_state.active_index]
                preview_box = box.box()
                type_label = getattr(active_item, 'type_label', '') or ''
                preview_box.label(
                    text=f'预览: {active_item.name}  [{type_label}]', icon='IMAGE_DATA')
                if getattr(active_item, 'type_source', ''):
                    preview_box.label(text=f'判定依据 / evidence: {active_item.type_source}')

                preview_img = None
                img_key = f'migoto_preview2_{active_item.name}'
                if img_key in bpy.data.images:
                    preview_img = bpy.data.images[img_key]
                elif os.path.exists(active_item.filepath):
                    try:
                        # Opaque PNG preview: colors stay visible even when the
                        # texture's alpha channel is empty (like the UV editor)
                        fp = preview_png(active_item.filepath)
                        preview_img = bpy.data.images.load(fp)
                        preview_img.name = img_key
                        preview_img.alpha_mode = 'NONE'
                    except Exception:
                        pass

                if preview_img and preview_img.preview:
                    preview_box.template_icon(icon_value=preview_img.preview.icon_id, scale=6.0)
                elif active_item.preview_icon:
                    preview_box.template_icon(icon_value=active_item.preview_icon, scale=6.0)
                else:
                    preview_box.label(text='无预览 / No preview')

            # Texture list with scrollbar
            if len(scene.migoto_textures) > 0:
                row = box.row()
                row.template_list(
                    'MIGOTO_UL_texture_list',
                    '',
                    scene,
                    'migoto_textures',
                    tex_state,
                    'active_index',
                    rows=min(max(len(scene.migoto_textures), 3), 12),
                    maxrows=12,
                )
            else:
                box.label(text='无贴图 / No textures')
        else:
            layout.label(text='请选中一个网格对象')


class MIGOTO_OT_toggle_image_alpha(bpy.types.Operator):
    """切换贴图Alpha模式 / Toggle image alpha mode"""
    bl_idname = "migoto.toggle_image_alpha"
    bl_label = "Toggle Alpha"
    bl_options = {'REGISTER', 'UNDO'}

    image_name: bpy.props.StringProperty()

    def execute(self, context):
        img = bpy.data.images.get(self.image_name)
        if not img:
            self.report({'WARNING'}, f'Image not found: {self.image_name}')
            return {'CANCELLED'}

        # Cycle: NONE -> STRAIGHT -> PREMUL -> NONE
        if img.alpha_mode == 'NONE':
            img.alpha_mode = 'STRAIGHT'
        elif img.alpha_mode == 'STRAIGHT':
            img.alpha_mode = 'PREMUL'
        else:
            img.alpha_mode = 'NONE'

        # Force viewport update
        img.update()
        for area in context.screen.areas:
            area.tag_redraw()

        return {'FINISHED'}


class MIGOTO_OT_change_tex_slot(bpy.types.Operator):
    """修改贴图槽位 / Change texture slot"""
    bl_idname = "migoto.change_tex_slot"
    bl_label = "Change Texture"
    bl_options = {'REGISTER', 'UNDO'}

    mat_name: bpy.props.StringProperty()
    tex_type: bpy.props.StringProperty()  # diffuse, lightmap, normal, etc.
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        mat = bpy.data.materials.get(self.mat_name)
        if not mat or not mat.use_nodes:
            self.report({'ERROR'}, f'Material not found: {self.mat_name}')
            return {'CANCELLED'}

        fp = self.filepath
        if not os.path.exists(fp):
            self.report({'ERROR'}, f'File not found: {fp}')
            return {'CANCELLED'}

        # Find or create the texture node for this type
        nodes = mat.node_tree.nodes
        links = mat.node_tree.links

        # Find BSDF
        bsdf = None
        for n in nodes:
            if n.type == 'BSDF_PRINCIPLED':
                bsdf = n
                break
        if not bsdf:
            self.report({'ERROR'}, 'No Principled BSDF found')
            return {'CANCELLED'}

        # Find existing texture node with this label/type
        tex_node = None
        for n in nodes:
            if n.type == 'TEX_IMAGE' and self.tex_type in (n.label or ''):
                tex_node = n
                break

        if not tex_node:
            # Create new node
            tex_node = nodes.new('ShaderNodeTexImage')
            tex_node.location = (-600, -300)

        # Load image
        img_name = f"{mat.name}_{self.tex_type}"
        img = load_dds(fp, img_name)
        if not img:
            self.report({'ERROR'}, f'Failed to load: {fp}')
            return {'CANCELLED'}

        tex_node.image = img
        tex_node.label = f"{self.tex_type}: {os.path.basename(fp)}"

        # Set color space
        if self.tex_type in ('diffuse', 'fx'):
            img.colorspace_settings.name = 'sRGB'
        else:
            img.colorspace_settings.name = 'Non-Color'

        # Connect to BSDF
        # First disconnect existing connections of this type
        for link in list(links):
            if link.from_node == tex_node:
                links.remove(link)

        if self.tex_type == 'diffuse':
            links.new(tex_node.outputs['Color'], bsdf.inputs['Base Color'])
        elif self.tex_type == 'normal':
            # Find or create Normal Map node
            nm_node = None
            for n in nodes:
                if n.type == 'NORMAL_MAP':
                    nm_node = n
                    break
            if not nm_node:
                nm_node = nodes.new('ShaderNodeNormalMap')
                nm_node.location = (-300, -300)
            links.new(tex_node.outputs['Color'], nm_node.inputs['Color'])
            links.new(nm_node.outputs['Normal'], bsdf.inputs['Normal'])
        elif self.tex_type == 'lightmap':
            if 'Specular IOR Level' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Specular IOR Level'])
            elif 'Specular' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Specular'])
        elif self.tex_type == 'fx':
            if 'Emission Color' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Emission Color'])
            elif 'Emission' in bsdf.inputs:
                links.new(tex_node.outputs['Color'], bsdf.inputs['Emission'])
        elif self.tex_type == 'alpha':
            links.new(tex_node.outputs['Alpha'], bsdf.inputs['Alpha'])
            mat.blend_method = 'CLIP'

        self.report({'INFO'}, f'Applied {self.tex_type}: {os.path.basename(fp)}')
        return {'FINISHED'}


class MIGOTO_PT_texture_manager(bpy.types.Panel):
    """贴图管理面板 - 查看和修改所有贴图槽位"""
    bl_label = "贴图管理 / Texture Manager"
    bl_idname = "MIGOTO_PT_texture_manager"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 3

    def draw(self, context):
        layout = self.layout
        obj = context.active_object

        if not obj or obj.type != 'MESH':
            layout.label(text='请选中一个网格对象 / Select a mesh object')
            return

        if not obj.active_material:
            layout.label(text='对象无材质 / No material')
            return

        mat = obj.active_material
        layout.label(text=f'材质: {mat.name}', icon='MATERIAL')

        if not mat.use_nodes:
            layout.label(text='材质未使用节点 / Material has no nodes')
            return

        # Find all texture nodes and their connections
        bsdf = None
        for n in mat.node_tree.nodes:
            if n.type == 'BSDF_PRINCIPLED':
                bsdf = n
                break

        if not bsdf:
            layout.label(text='无 Principled BSDF')
            return

        # Show each texture node with its type and a change button
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE']
        if not tex_nodes:
            layout.label(text='无贴图节点 / No texture nodes')
            return

        for tex_node in tex_nodes:
            box = layout.box()
            row = box.row()

            # Texture type (from label or detect from connections)
            tex_type = 'unknown'
            if tex_node.label:
                # Extract type from label like "diffuse: filename.dds"
                label_parts = tex_node.label.split(':')
                tex_type = label_parts[0].strip()

            # Image name
            img_name = tex_node.image.name if tex_node.image else 'None'
            row.label(text=f'{tex_type}: {img_name}', icon='IMAGE_DATA')

            # Alpha toggle button
            if tex_node.image:
                alpha_mode = tex_node.image.alpha_mode
                alpha_icon = 'IMAGE_ALPHA' if alpha_mode != 'NONE' else 'CHECKBOX_DEHLT'
                op = row.operator('migoto.toggle_image_alpha', text='', icon=alpha_icon)
                op.image_name = tex_node.image.name

            # Change button
            op = row.operator('migoto.change_tex_slot', text='', icon='FILE_FOLDER')
            op.mat_name = mat.name
            op.tex_type = tex_type

            # Show connected inputs
            connected = []
            for link in mat.node_tree.links:
                if link.from_node == tex_node:
                    connected.append(f'→ {link.to_socket.name}')
            if connected:
                box.label(text=f'连接: {", ".join(connected)}', icon='LINKED')

        # Quick add texture buttons
        layout.separator()
        layout.label(text='快速添加 / Quick Add:', icon='ADD')
        row = layout.row(align=True)
        for tex_type in ['diffuse', 'normal', 'lightmap', 'fx', 'alpha']:
            op = row.operator('migoto.change_tex_slot', text=tex_type.capitalize())
            op.mat_name = mat.name
            op.tex_type = tex_type


class MIGOTO_OT_toggle_game_var(bpy.types.Operator):
    """切换游戏变量值 / Toggle game variable value"""
    bl_idname = "migoto.toggle_game_var"
    bl_label = "Toggle"
    bl_options = {'REGISTER', 'UNDO'}

    var_name: bpy.props.StringProperty()
    value: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_game_toggles'):
            return {'CANCELLED'}
        toggles = scene.migoto_game_toggles

        # Update the variable value
        for t in toggles.toggles:
            if t.var == self.var_name:
                t.value = self.value
                break

        # Build current toggle values dict
        toggle_values = {}
        for t in toggles.toggles:
            toggle_values[t.var] = t.value

        # Evaluate all objects with conditions and show/hide
        shown = 0
        hidden = 0
        for obj in bpy.data.objects:
            if obj.type != 'MESH':
                continue
            cond_str = obj.get('migoto_condition', None)
            if not cond_str:
                continue

            cond_parts = parse_condition(cond_str)
            if not cond_parts:
                continue

            # Check if this condition involves our changed variable
            involved = any(var == self.var_name for var, _, _ in cond_parts)
            if not involved:
                continue

            # Evaluate condition
            should_show = evaluate_condition(cond_parts, toggle_values)
            if should_show and obj.hide_viewport:
                obj.hide_viewport = False
                obj.hide_render = False
                shown += 1
            elif not should_show and not obj.hide_viewport:
                obj.hide_viewport = True
                obj.hide_render = True
                hidden += 1

        if shown or hidden:
            print(f"  [Migoto] ${self.var_name} = {self.value}: showed {shown}, hid {hidden}")

        return {'FINISHED'}


class MIGOTO_OT_reset_game_toggles(bpy.types.Operator):
    """重置所有开关为默认值 / Reset all toggles to defaults"""
    bl_idname = "migoto.reset_game_toggles"
    bl_label = "Reset All"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        if not hasattr(scene, 'migoto_game_toggles'):
            return {'CANCELLED'}
        for t in scene.migoto_game_toggles.toggles:
            t.value = t.default
        self.report({'INFO'}, '已重置所有开关 / Reset all toggles')
        return {'FINISHED'}


class MIGOTO_OT_load_game_toggles(bpy.types.Operator):
    """从选中对象的INI加载游戏开关 / Load game toggles from selected object's INI"""
    bl_idname = "migoto.load_game_toggles"
    bl_label = "Load Toggles"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene

        # Find INI from selected object's collection
        ini_path = None
        mod_name = None
        obj = context.active_object
        if obj:
            for coll in obj.users_collection:
                if 'migoto_ini_dir' in coll:
                    mod_dir = coll['migoto_ini_dir']
                    mod_name = coll.name
                    # Find INI in this directory
                    for root, dirs, files in os.walk(mod_dir):
                        for f in files:
                            if f.lower().endswith('.ini'):
                                ini_path = os.path.join(root, f)
                                break
                        if ini_path:
                            break
                    break

        # Fallback: find any migoto collection
        if not ini_path:
            for coll in bpy.data.collections:
                if 'migoto_ini_dir' in coll:
                    mod_dir = coll['migoto_ini_dir']
                    mod_name = coll.name
                    for root, dirs, files in os.walk(mod_dir):
                        for f in files:
                            if f.lower().endswith('.ini'):
                                ini_path = os.path.join(root, f)
                                break
                        if ini_path:
                            break
                    break

        if not ini_path:
            self.report({'ERROR'}, '未找到INI文件')
            return {'CANCELLED'}

        toggles = parse_ini_toggles(ini_path)
        if not toggles:
            self.report({'INFO'}, 'INI中未找到游戏开关')
            return {'CANCELLED'}

        if not hasattr(scene, 'migoto_game_toggles'):
            scene.migoto_game_toggles = bpy.props.PointerProperty(type=MIGOTO_PG_game_toggles)
        gt = scene.migoto_game_toggles
        gt.toggles.clear()

        for t_data in toggles:
            item = gt.toggles.add()
            item.name = t_data['name']
            item.var = t_data['var']
            item.value = t_data['default']
            item.default = t_data['default']
            item.max_val = t_data.get('max', 1)

        # Store INI path on collection
        for coll in bpy.data.collections:
            if 'migoto_ini_dir' in coll and coll.name == mod_name:
                coll['migoto_ini_path'] = ini_path
                break

        self.report({'INFO'}, f'[{mod_name}] 加载 {len(toggles)} 个开关')
        return {'FINISHED'}


class MIGOTO_PT_game_toggles(bpy.types.Panel):
    """游戏 MOD 开关面板"""
    bl_label = "游戏开关 / Game Toggles"
    bl_idname = "MIGOTO_PT_game_toggles"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        # Show selected object's MOD name
        obj = context.active_object
        mod_name = None
        if obj:
            for coll in obj.users_collection:
                if 'migoto_ini_dir' in coll:
                    mod_name = coll.name
                    break

        row = layout.row(align=True)
        row.operator('migoto.load_game_toggles', text='加载开关 / Load Toggles', icon='IMPORT')
        row.operator('migoto.reset_game_toggles', text='重置默认 / Reset', icon='LOOP_BACK')
        if mod_name:
            layout.label(text=f'MOD: {mod_name}', icon='OUTLINER_COLLECTION')
        layout.separator()

        if not hasattr(scene, 'migoto_game_toggles'):
            layout.label(text='选中对象后点击上方按钮加载开关')
            return

        gt = scene.migoto_game_toggles
        if not gt.toggles:
            layout.label(text='未加载开关 / No toggles loaded')
            return

        # Draw toggles
        for t in gt.toggles:
            row = layout.row(align=True)
            row.label(text=t.name)
            if t.max_val <= 1:
                icon = 'CHECKBOX_HLT' if t.value != 0 else 'CHECKBOX_DEHLT'
                op = row.operator('migoto.toggle_game_var', text='', icon=icon)
                op.var_name = t.var
                op.value = 0 if t.value != 0 else 1
            else:
                op = row.operator('migoto.toggle_game_var', text=str(t.value))
                op.var_name = t.var
                op.value = (t.value + 1) % (t.max_val + 1)


class MIGOTO_OT_auto_fill_textures(bpy.types.Operator):
    """自动填充贴图(从INI解析) / Auto-fill textures from INI"""
    bl_idname = "migoto.auto_fill_textures"
    bl_label = "Auto Fill Textures"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        # Every object remembers the INI section it came from, so the catalog
        # of its own collection is enough to re-resolve the right texture.
        catalogs = {}

        def catalog_for(obj):
            for coll in obj.users_collection:
                if 'migoto_ini_dir' not in coll:
                    continue
                key = coll.name
                if key not in catalogs:
                    ini = coll.get('migoto_ini_path')
                    if ini and os.path.isfile(ini):
                        catalogs[key] = build_texture_catalog(ini, mod_root=coll['migoto_ini_dir'])
                    else:
                        catalogs[key] = None
                return catalogs[key]
            return None

        applied = 0
        for obj in list(context.selected_objects):
            if obj.type != 'MESH' or not obj.active_material:
                continue
            mat = obj.active_material
            if not mat.use_nodes:
                continue

            catalog = catalog_for(obj)
            if not catalog:
                continue

            # Already textured? Skip.
            has_image = any(n.type == 'TEX_IMAGE' and n.image for n in mat.node_tree.nodes)
            if has_image:
                continue

            section = obj.get('migoto_section', '')
            fp = obj.get('migoto_default_tex', '')

            # Preferred: rebuild the whole material from the slot map the
            # importer stored on the object (diffuse + normal + light + ...)
            stored = obj.get('migoto_tex_assign', '')
            tex_assign = None
            if stored:
                try:
                    import ast
                    parsed = ast.literal_eval(stored)
                    if isinstance(parsed, dict) and parsed:
                        tex_assign = {k: v for k, v in parsed.items()
                                      if isinstance(v, str) and os.path.exists(v)}
                except Exception:
                    tex_assign = None
            if tex_assign:
                assign_textures_to_material(mat, tex_assign, name_prefix=mat.name,
                                            link_alpha='hair' in section.lower())
                applied += 1
                continue

            if not fp or not os.path.exists(fp):
                dc = {'section': section, 'textures': {}}
                # Section may itself be a texture resource ("TextureOverrideX" ->
                # "ResourceX"): feed that as an explicit reference.
                for rec in catalog['resources']:
                    if rec['resource'].lower() == section.lower().replace('textureoverride', 'resource'):
                        dc['textures']['this'] = rec['resource']
                        break
                fp = choose_section_texture(dc, catalog)
            if not fp:
                fp = find_best_texture(obj.name or section, catalog['paths'])
            if not fp:
                continue

            assign_textures_to_material(mat, {'diffuse': fp}, name_prefix=mat.name)
            applied += 1

        self.report({'INFO'}, f'已应用 {applied} 张贴图 / Applied {applied} textures')
        return {'FINISHED'}


class MIGOTO_OT_rename_vertex_group(bpy.types.Operator):
    """重命名顶点组 / Rename vertex group"""
    bl_idname = "migoto.rename_vertex_group"
    bl_label = "Rename"
    bl_options = {'REGISTER', 'UNDO'}

    old_name: bpy.props.StringProperty()
    new_name: bpy.props.StringProperty(name="New Name")

    def invoke(self, context, event):
        self.new_name = self.old_name
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            return {'CANCELLED'}
        vg = obj.vertex_groups.get(self.old_name)
        if vg:
            vg.name = self.new_name
        return {'FINISHED'}


def _merge_selected_group_names(context):
    mesh_obj = _physics_active_mesh(context)
    if mesh_obj is None:
        return None, []
    names = []
    for it in context.scene.migoto_physics_state.items:
        if it.selected and mesh_obj.vertex_groups.get(it.name) and it.name not in names:
            names.append(it.name)
    return mesh_obj, names


class MIGOTO_OT_delete_weight_group(bpy.types.Operator):
    """按名称精确删除一个顶点组"""
    bl_idname = "migoto.delete_weight_group"
    bl_label = "Delete Weight Group"
    bl_options = {'REGISTER', 'UNDO'}

    group_name: bpy.props.StringProperty()

    def execute(self, context):
        mesh_obj = _physics_active_mesh(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中网格')
            return {'CANCELLED'}
        vg = mesh_obj.vertex_groups.get(self.group_name)
        if vg is None:
            self.report({'WARNING'}, f'顶点组不存在: {self.group_name}')
            return {'CANCELLED'}
        mesh_obj.vertex_groups.remove(vg)
        try:
            bpy.ops.migoto.physics_scan_groups()
        except Exception:
            pass
        self.report({'INFO'}, f'已删除顶点组: {self.group_name}')
        return {'FINISHED'}


class MIGOTO_OT_merge_selected_groups(bpy.types.Operator):
    """把勾选的多个顶点组合并成一个组，权重相加"""
    bl_idname = "migoto.merge_selected_groups"
    bl_label = "合并所选顶点组 / Merge Selected Vertex Groups"
    bl_options = {'REGISTER', 'UNDO'}

    new_name: bpy.props.StringProperty(name="合并后的名称 / New Name", default='')

    def invoke(self, context, event):
        mesh_obj, names = _merge_selected_group_names(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}
        if len(names) < 2:
            self.report({'WARNING'}, '请至少勾选两个顶点组')
            return {'CANCELLED'}
        if not self.new_name:
            self.new_name = names[0] + '_Merged'
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        _mesh_obj, names = _merge_selected_group_names(context)
        layout.label(text=f'将合并 {len(names)} 个顶点组的总权重:', icon='INFO')
        col = layout.column(align=True)
        for name in names[:12]:
            col.label(text='• ' + name)
        if len(names) > 12:
            col.label(text=f'……还有 {len(names) - 12} 个')
        layout.separator()
        layout.prop(self, 'new_name')
        layout.label(text='原顶点组会被合并为这个组，权重相加；可 Ctrl+Z 撤销', icon='INFO')

    def execute(self, context):
        import numpy as np
        mesh_obj, names = _merge_selected_group_names(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}
        if len(names) < 2:
            self.report({'WARNING'}, '请至少勾选两个顶点组')
            return {'CANCELLED'}
        new_name = (self.new_name or '').strip()
        if not new_name:
            self.report({'ERROR'}, '请输入合并后的顶点组名称')
            return {'CANCELLED'}
        if mesh_obj.vertex_groups.get(new_name) and new_name not in names:
            self.report({'ERROR'}, f'顶点组已存在，请换一个名称: {new_name}')
            return {'CANCELLED'}

        W = _physics_weight_matrix(mesh_obj, names)
        sums = W.sum(axis=0)
        capped = int((sums > 1.0).sum())
        for name in names:
            vg = mesh_obj.vertex_groups.get(name)
            if vg is not None:
                mesh_obj.vertex_groups.remove(vg)
        vg = mesh_obj.vertex_groups.new(name=new_name)
        for vi, val in enumerate(sums):
            if val > 1e-7:
                vg.add([vi], float(min(1.0, val)), 'REPLACE')
        mesh_obj.vertex_groups.active_index = vg.index

        try:
            bpy.ops.migoto.physics_clear_preview()
            bpy.ops.migoto.physics_scan_groups()
            st = context.scene.migoto_physics_state
            if any(it.selected for it in st.items):
                bpy.ops.migoto.physics_preview_weights()
        except Exception:
            pass
        if capped:
            self.report({'INFO'}, f'已合并 {len(names)} 个顶点组 → {new_name}；{capped} 个顶点权重和超过 1，已截断为 1')
        else:
            self.report({'INFO'}, f'已合并 {len(names)} 个顶点组 → {new_name}')
        return {'FINISHED'}


class MIGOTO_OT_show_vertex_weight(bpy.types.Operator):
    """显示顶点组权重(进入权重绘制模式) / Show vertex weights (enter weight paint)"""
    bl_idname = "migoto.show_vertex_weight"
    bl_label = "Show Weight"
    bl_options = {'REGISTER', 'UNDO'}

    group_name: bpy.props.StringProperty()

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            obj = next((o for o in context.selected_objects if o.type == 'MESH'), None)
        if not obj:
            self.report({'ERROR'}, '请先选中网格对象')
            return {'CANCELLED'}

        # Set active vertex group
        vg = obj.vertex_groups.get(self.group_name)
        if not vg:
            self.report({'WARNING'}, f'顶点组不存在: {self.group_name}')
            return {'CANCELLED'}
        obj.vertex_groups.active_index = vg.index

        # Make the mesh active, then enter weight paint mode to visualize weights.
        # Keep the armature in Pose Mode as well, otherwise bones are drawn as
        # unselectable outlines instead of the volumetric pose bones.
        _weight_paint_with_pose(context, obj)

        self.report({'INFO'}, f'显示权重: {self.group_name}')
        return {'FINISHED'}


class MIGOTO_OT_prepare_pose_selection(bpy.types.Operator):
    """让骨架进入姿态模式，网格保持权重绘制 / Put armature in Pose Mode and keep Weight Paint"""
    bl_idname = "migoto.prepare_pose_selection"
    bl_label = "准备骨骼选择 / Prepare Bone Selection"
    bl_options = {'REGISTER'}

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            obj = next((o for o in context.selected_objects if o.type == 'MESH'), None)
        if not obj:
            self.report({'ERROR'}, '请先选中网格对象')
            return {'CANCELLED'}
        arm = _armature_for_mesh(context, obj)
        if arm is None:
            self.report({'ERROR'}, '没有找到关联的骨架，请先选中骨架和网格')
            return {'CANCELLED'}
        _weight_paint_with_pose(context, obj, arm)
        self.report({'INFO'}, f'骨架 {arm.name} 已进入姿态模式；现在可用 Alt+LMB 选骨骼')
        return {'FINISHED'}


class MIGOTO_OT_exit_weight_paint(bpy.types.Operator):
    """退出权重绘制模式 / Exit weight paint mode"""
    bl_idname = "migoto.exit_weight_paint"
    bl_label = "退出权重绘制 / Exit Weight Paint"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        bpy.ops.object.mode_set(mode='OBJECT')
        return {'FINISHED'}


# ============================================================
# MMD skeleton helpers (PMX bone reading + click-to-bind)
# ============================================================

DEFAULT_MMD_SKELETON = r"E:\素材\MMD\mmd骨架\标准骨架pmx\标准骨架.pmx"

def parse_pmx_bones(filepath):
    """Read the bone section of a PMX 2.0/2.1 file.

    Returns a list of dicts: name, name_en, pos (PMX units), parent, flags,
    tail (('bone', index) or ('pos', vec3)), layer.
    """
    with open(filepath, 'rb') as f:
        data = f.read()
    if data[:4] != b'PMX ':
        raise ValueError('Not a PMX file')

    off = 4

    def read(n):
        nonlocal off
        v = data[off:off + n]
        if len(v) != n:
            raise ValueError('Unexpected end of PMX file')
        off += n
        return v

    def u8():
        nonlocal off
        v = data[off]
        off += 1
        return v

    def i16():
        nonlocal off
        v = struct.unpack_from('<h', data, off)[0]
        off += 2
        return v

    def i32():
        nonlocal off
        v = struct.unpack_from('<i', data, off)[0]
        off += 4
        return v

    def f32():
        nonlocal off
        v = struct.unpack_from('<f', data, off)[0]
        off += 4
        return v

    def vec(n):
        return [f32() for _ in range(n)]

    def index(size):
        nonlocal off
        if size == 1:
            v = struct.unpack_from('<b', data, off)[0]
            off += 1
        elif size == 2:
            v = struct.unpack_from('<h', data, off)[0]
            off += 2
        else:
            v = struct.unpack_from('<i', data, off)[0]
            off += 4
        return v

    def text():
        nonlocal off
        n = i32()
        if n < 0 or n % 2 or off + n > len(data):
            raise ValueError('Corrupt PMX text field')
        raw = data[off:off + n]
        off += n
        return raw.decode('utf-16-le') if encoding == 0 else raw.decode('utf-8')

    version = f32()
    globals_count = u8()
    globals_ = [u8() for _ in range(globals_count or 8)]
    encoding, add_vec4, size_vertex, size_tex, size_mat, size_bone, size_morph, size_rigid = globals_[:8]

    text(); text(); text(); text()  # model name / comments

    # Vertices
    vertex_count = i32()
    for _ in range(vertex_count):
        read(12 + 12 + 8 + add_vec4 * 16)
        weight_type = u8()
        if weight_type == 0:      # BDEF1
            read(size_bone)
        elif weight_type == 1:    # BDEF2
            read(size_bone * 2 + 4)
        elif weight_type == 2:    # BDEF4
            read(size_bone * 4 + 16)
        elif weight_type == 3:    # SDEF
            read(size_bone * 2 + 4 + 36)
        elif weight_type == 4:    # QDEF
            read(size_bone * 4 + 16)
        else:
            raise ValueError(f'Unknown vertex weight type {weight_type}')
        read(4)  # edge scale

    # Surfaces
    surface_count = i32()
    read(surface_count * size_vertex)

    # Textures
    texture_count = i32()
    for _ in range(texture_count):
        text()

    # Materials
    material_count = i32()
    for _ in range(material_count):
        text(); text()
        read(16 + 12 + 4 + 12 + 1 + 16 + 4)
        index(size_tex)   # texture
        index(size_tex)   # environment
        u8()              # environment blend mode
        toon_ref = u8()
        if toon_ref == 0:
            index(size_tex)
        else:
            u8()
        text()            # memo
        i32()             # surface count

    # Bones
    bone_count = i32()
    bones = []
    for _ in range(bone_count):
        name = text()
        name_en = text()
        pos = vec(3)
        parent = index(size_bone)
        layer = i32()
        flags = struct.unpack_from('<H', data, off)[0]
        off += 2
        if flags & 0x0001:
            tail = ('bone', index(size_bone))
        else:
            tail = ('pos', vec(3))
        if flags & 0x0100 or flags & 0x0200:   # inherit rotation / translation
            index(size_bone)
            f32()
        if flags & 0x0400:                     # fixed axis
            vec(3)
        if flags & 0x0800:                     # local axis
            vec(3); vec(3)
        if flags & 0x2000:                     # external parent
            i32()
        if flags & 0x0020:                     # IK
            index(size_bone)
            i32()
            f32()
            link_count = i32()
            for _ in range(link_count):
                index(size_bone)
                if u8():
                    vec(3); vec(3)

        bones.append({
            'name': name,
            'name_en': name_en,
            'pos': pos,
            'parent': parent,
            'layer': layer,
            'flags': flags,
            'tail': tail,
        })
    return bones


def _find_mmd_head_height(bones):
    """Y of the head bone (or the tallest non-helper bone) in PMX units."""
    for name in ('頭', 'head'):
        for b in bones:
            if b['name'] == name or b['name_en'].lower() == name:
                return b['pos'][1]
    heights = [b['pos'][1] for b in bones
               if not any(k in b['name'] for k in ('両目', 'IK', 'ＩＫ', 'ダミー'))]
    return max(heights) if heights else 20.0


def build_armature_from_pmx(pmx_path, name='MMD标准骨架', scale=0.08,
                            fit_obj=None, fit_objs=None):
    """Create an armature from a PMX file (see build_armature_from_bones)."""
    return build_armature_from_bones(parse_pmx_bones(pmx_path), name=name,
                                     scale=scale, fit_obj=fit_obj,
                                     fit_objs=fit_objs)


def build_armature_from_bones(bones, name='MMD标准骨架', scale=0.08,
                              fit_obj=None, fit_objs=None):
    """Create an armature from a parsed bone list.

    The skeleton is Y-up; if the target mesh is Z-up the bones are rotated into
    Blender's Z-up. When fit objects are given the skeleton is scaled so its
    head bone matches the model height and the feet sit on the model's base.
    """
    import mathutils

    if not bones:
        raise ValueError('Skeleton has no bones')

    if fit_objs is None:
        fit_objs = [fit_obj] if fit_obj is not None else []

    head_h = _find_mmd_head_height(bones)
    up_axis = 'Y'
    mesh_min = None
    mesh_max = None
    if fit_objs:
        mins = mathutils.Vector((1e9, 1e9, 1e9))
        maxs = mathutils.Vector((-1e9, -1e9, -1e9))
        for obj in fit_objs:
            mw = obj.matrix_world
            for c in obj.bound_box:
                v = mw @ mathutils.Vector(c)
                mins = mathutils.Vector((min(mins.x, v.x), min(mins.y, v.y), min(mins.z, v.z)))
                maxs = mathutils.Vector((max(maxs.x, v.x), max(maxs.y, v.y), max(maxs.z, v.z)))
        mesh_min, mesh_max = mins, maxs
        dims = mesh_max - mesh_min
        if dims.z > dims.y * 1.3:
            up_axis = 'Z'
            scale = dims.z / head_h
        else:
            up_axis = 'Y'
            scale = dims.y / head_h

    def convert(p):
        x, y, z = p[0] * scale, p[1] * scale, p[2] * scale
        if up_axis == 'Z':
            # PMX Y-up -> Blender Z-up (rotate +90 deg around X)
            return mathutils.Vector((x, -z, y))
        return mathutils.Vector((x, y, z))

    arm_data = bpy.data.armatures.new(name)
    arm = bpy.data.objects.new(name, arm_data)
    bpy.context.scene.collection.objects.link(arm)

    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    arm.select_set(True)
    bpy.context.view_layer.objects.active = arm
    if bpy.context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.mode_set(mode='EDIT')

    created = {}
    for i, b in enumerate(bones):
        eb = arm_data.edit_bones.new(b['name'] or f'Bone_{i}')
        head = convert(b['pos'])
        tail_kind, tail_value = b['tail']
        if tail_kind == 'bone':
            if 0 <= tail_value < len(bones):
                tail = convert(bones[tail_value]['pos'])
            else:
                tail = head + mathutils.Vector((0.0, 0.02 * max(scale, 1e-4), 0.0))
        else:
            tail = convert([b['pos'][j] + tail_value[j] for j in range(3)])
        if (tail - head).length < 1e-6:
            tail = head + mathutils.Vector((0.0, 0.02, 0.0))
        eb.head = head
        eb.tail = tail
        eb.use_connect = False
        created[i] = eb
    for i, b in enumerate(bones):
        if 0 <= b['parent'] < len(bones) and b['parent'] in created:
            created[i].parent = created[b['parent']]

    bpy.ops.object.mode_set(mode='OBJECT')
    arm_data.display_type = 'STICK'

    if fit_obj is not None and mesh_min is not None:
        up_idx = 2 if up_axis == 'Z' else 1
        # Align feet with the mesh base and centre in X
        bone_ups = [arm.data.bones[b['name']].head_local[up_idx] for b in bones]
        arm.location[up_idx] = mesh_min[up_idx] - min(bone_ups)
        centre_x = (mesh_min.x + mesh_max.x) / 2
        arm.location[0] = centre_x
    return arm


def _fit_objects_for_context(context):
    """All meshes of the selected MOD (for scaling the skeleton to the model)."""
    meshes = _selected_meshes(context)
    if not meshes and context.active_object and context.active_object.type == 'MESH':
        meshes = [context.active_object]
    if not meshes:
        return []
    mod_cols = {c for o in meshes for c in o.users_collection
                if 'migoto_ini_dir' in c}
    return [o for o in bpy.data.objects
            if o.type == 'MESH' and
            (o in meshes or any(c in mod_cols for c in o.users_collection))]


def _create_mmd_armature(context, bones, name='MMD标准骨架', fit=True):
    fit_objs = _fit_objects_for_context(context) if fit else []
    arm = build_armature_from_bones(bones, name=name,
                                    fit_objs=fit_objs or None)
    arm.show_in_front = True
    return arm


class MIGOTO_OT_load_skeleton_file(bpy.types.Operator):
    """从 PMX 文件加载骨架(官方模型/自备骨架) / Load a skeleton from a PMX file"""
    bl_idname = "migoto.load_skeleton_file"
    bl_label = "📂 从PMX加载骨架 / Load Skeleton from PMX"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(
        name="PMX 骨架",
        subtype='FILE_PATH',
        default=DEFAULT_MMD_SKELETON,
    )
    fit_to_mesh: bpy.props.BoolProperty(
        name="自动对齐到模型",
        default=True,
        description="按整个 MOD 的高度缩放骨架，并让脚底对齐模型底部",
    )

    def execute(self, context):
        path = self.filepath or DEFAULT_MMD_SKELETON
        if not os.path.isfile(path):
            self.report({'ERROR'}, f'找不到骨架文件: {path}')
            return {'CANCELLED'}
        try:
            bones = parse_pmx_bones(path)
            arm = _create_mmd_armature(context, bones,
                                       name='MMD标准骨架_' + os.path.splitext(os.path.basename(path))[0],
                                       fit=self.fit_to_mesh)
        except Exception as e:
            self.report({'ERROR'}, f'骨架读取失败: {e}')
            return {'CANCELLED'}
        self.report({'INFO'}, f'已创建骨架 {arm.name}（{len(arm.data.bones)} 根骨骼）')
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}


def _active_armature(context):
    """The armature to read the active bone from (selected or active object)."""
    cands = []
    if context.active_object and context.active_object.type == 'ARMATURE':
        cands.append(context.active_object)
    cands.extend(o for o in context.selected_objects if o.type == 'ARMATURE')
    cands.extend(o for o in bpy.data.objects if o.type == 'ARMATURE' and
                 o.name.startswith('MMD'))
    for arm in cands:
        if arm.data.bones.active:
            return arm
    return cands[0] if cands else None


def _selected_meshes(context):
    meshes = [o for o in context.selected_objects if o.type == 'MESH']
    if not meshes and context.active_object and context.active_object.type == 'MESH':
        meshes = [context.active_object]
    return meshes


def _meshes_for_binding(context, arm=None):
    """Meshes to bind: selected meshes plus meshes already driven by the armature.

    In Pose Mode the armature is the active object, so do not require the
    user to keep every mesh selected as well.
    """
    meshes = list(_selected_meshes(context))
    seen = {o.name for o in meshes}
    if arm is not None:
        for o in bpy.data.objects:
            if o.type != 'MESH' or o.name in seen:
                continue
            if o.parent == arm or any(
                    m.type == 'ARMATURE' and m.object == arm for m in o.modifiers):
                meshes.append(o)
                seen.add(o.name)
    return meshes


def _armature_for_mesh(context, mesh_obj):
    """Armature driving a mesh (selected armature first, then modifiers/parent)."""
    arm = _active_armature(context)
    if arm is None:
        for mod in mesh_obj.modifiers:
            if mod.type == 'ARMATURE' and mod.object is not None:
                arm = mod.object
                break
    if arm is None and mesh_obj.parent is not None and mesh_obj.parent.type == 'ARMATURE':
        arm = mesh_obj.parent
    return arm


def _ensure_armature_link(mesh_obj, arm):
    """Connect the mesh to the armature (modifier + parent); never touches weights.

    Blender's Weight Paint bone selection only works once the mesh actually has
    an Armature modifier. Freshly imported MOD meshes and the MMD armature are
    separate objects until a bind operation creates that link.
    """
    if mesh_obj is None or arm is None:
        return False
    changed = False
    if not any(m.type == 'ARMATURE' and m.object == arm for m in mesh_obj.modifiers):
        mod = mesh_obj.modifiers.new(name='Armature', type='ARMATURE')
        mod.object = arm
        changed = True
    if mesh_obj.parent is None:
        mesh_obj.parent = arm
        mesh_obj.matrix_parent_inverse = arm.matrix_world.inverted()
        changed = True
    return changed


def _ensure_weight_paint_overlay(context):
    """Make sure the 3D view actually renders the active weight group."""
    try:
        screen = context.screen
        if screen is None:
            return
        for area in screen.areas:
            if area.type != 'VIEW_3D':
                continue
            space = area.spaces.active
            overlay = space.overlay if space is not None else None
            if overlay is not None:
                overlay.show_weight = True
                try:
                    overlay.weight_paint_mode_opacity = 1.0
                except Exception:
                    pass
            area.tag_redraw()
        context.view_layer.update()
    except Exception:
        pass


def _weight_paint_with_pose(context, mesh_obj, arm=None):
    """Keep the mesh in Weight Paint and make its armature stay in Pose Mode.

    Blender only shows the selectable, volumetric pose bones while the armature
    is in Pose Mode. Switching the active object to the mesh for Weight Paint
    can leave the armature in Object Mode, where its bones are just outlines.
    """
    if arm is None:
        arm = _armature_for_mesh(context, mesh_obj)
    if arm is not None:
        _ensure_armature_link(mesh_obj, arm)
    if context.view_layer.objects.active != mesh_obj:
        context.view_layer.objects.active = mesh_obj
    mesh_obj.select_set(True)
    if mesh_obj.mode != 'WEIGHT_PAINT':
        bpy.ops.object.mode_set(mode='WEIGHT_PAINT')
    if arm is not None and arm.mode != 'POSE':
        arm.select_set(True)
        context.view_layer.objects.active = arm
        if arm.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        bpy.ops.object.mode_set(mode='POSE')
        context.view_layer.objects.active = mesh_obj
    _ensure_weight_paint_overlay(context)
    return arm


_PHYSICS_PREVIEW_GROUP = "__MIGOTO_PHYS_PREVIEW__"


def _physics_active_mesh(context):
    """Pick the mesh the Physics Rigging panel should work on."""
    obj = context.active_object
    if obj and obj.type == 'MESH':
        return obj
    for o in context.selected_objects:
        if o.type == 'MESH':
            return o
    arm = _active_armature(context)
    if arm is not None:
        for o in bpy.data.objects:
            if o.type != 'MESH':
                continue
            if o.parent == arm or any(m.type == 'ARMATURE' and m.object == arm for m in o.modifiers):
                return o
    return None


def _physics_get_mmd_api():
    """Return (rigid_body_module, model_module) from the enabled MMD Tools."""
    import importlib
    import sys

    candidates = []
    for name, _mod in list(sys.modules.items()):
        if (name == 'mmd_tools' or name.endswith('.mmd_tools')) and name not in candidates:
            candidates.append(name)
    for name in ('mmd_tools', 'bl_ext.blender_org.mmd_tools'):
        if name not in candidates:
            candidates.append(name)
    pkg = None
    last_err = None
    for name in candidates:
        try:
            importlib.import_module(name)
            pkg = name
            break
        except Exception as exc:
            last_err = exc
    if pkg is None:
        raise RuntimeError(f'未检测到已启用的 MMD Tools：{last_err}')
    try:
        rb_mod = importlib.import_module(pkg + '.core.rigid_body')
        model_mod = importlib.import_module(pkg + '.core.model')
    except Exception as exc:
        raise RuntimeError(f'无法加载 MMD Tools 物理 API：{exc}')
    return rb_mod, model_mod


def _physics_weight_matrix(mesh_obj, group_names):
    """(len(group_names), len(vertices)) float matrix of vertex group weights."""
    import numpy as np
    n = len(mesh_obj.data.vertices)
    W = np.zeros((len(group_names), n), dtype=np.float32)
    slot = {}
    for i, name in enumerate(group_names):
        vg = mesh_obj.vertex_groups.get(name)
        if vg is not None:
            slot[vg.index] = i
    if not slot:
        return W
    for vi, v in enumerate(mesh_obj.data.vertices):
        for g in v.groups:
            j = slot.get(g.group)
            if j is not None and g.weight > 0.0:
                W[j, vi] = g.weight
    return W


def _physics_points_for_mesh(mesh_obj, arm):
    """Mesh vertex coordinates in armature space, as a float64 numpy array."""
    import numpy as np
    nv = len(mesh_obj.data.vertices)
    if nv == 0:
        return np.zeros((0, 3), dtype=np.float64)
    co = np.empty(nv * 3, dtype=np.float32)
    mesh_obj.data.vertices.foreach_get('co', co)
    co = co.reshape(nv, 3).astype(np.float64)
    m = np.array(arm.matrix_world.inverted() @ mesh_obj.matrix_world, dtype=np.float64)
    return co @ m[:3, :3].T + m[:3, 3]


def _physics_analyze_groups(points, W, names):
    """Weighted centroid, principal axes, extents and weight stats per group."""
    import numpy as np
    out = []
    for j, name in enumerate(names):
        w = W[j].astype(np.float64)
        mask = w > 1e-5
        n = int(mask.sum())
        if n == 0:
            out.append(None)
            continue
        P = points[mask]
        ww = w[mask]
        total = float(ww.sum())
        if total <= 0.0:
            out.append(None)
            continue
        c = (P * ww[:, None]).sum(axis=0) / total
        D = P - c
        cov = (D * ww[:, None]).T @ D / total
        try:
            vals, vecs = np.linalg.eigh(cov)
            order = np.argsort(vals)[::-1]
            axes = vecs[:, order]
        except Exception:
            axes = np.eye(3, dtype=np.float64)
        if np.linalg.det(axes) < 0:
            axes[:, 2] *= -1.0
        proj = D @ axes
        if n >= 20:
            lo = np.percentile(proj, 2, axis=0)
            hi = np.percentile(proj, 98, axis=0)
        else:
            lo = proj.min(axis=0)
            hi = proj.max(axis=0)
        ext = np.maximum(hi - lo, 0.005)
        out.append({
            'group': name,
            'windex': j,
            'weight_total': total,
            'vertex_count': n,
            'centroid': c,
            'axes': axes,
            'extents': ext,
        })
    return out


def _physics_nearest_bone(arm, point, exclude_names=None):
    """Return (bone_name, distance) for the closest bone segment."""
    import numpy as np
    exclude = exclude_names or set()
    p = np.asarray(point, dtype=np.float64)
    best_name = None
    best_d2 = 1e30
    for b in arm.data.bones:
        if b.name in exclude:
            continue
        a = np.array(b.head_local, dtype=np.float64)
        e = np.array(b.tail_local, dtype=np.float64)
        ab = e - a
        denom = float(ab @ ab)
        t = 0.0 if denom <= 1e-16 else float(np.clip((p - a) @ ab / denom, 0.0, 1.0))
        q = a + ab * t
        d2 = float((p - q) @ (p - q))
        if d2 < best_d2:
            best_d2 = d2
            best_name = b.name
    return best_name, (best_d2 ** 0.5 if best_name else 1e30)


def _physics_chain_plan(descs, W, arm):
    """Build a parent map from weight co-occurrence + spatial proximity (MST)."""
    import numpy as np
    n = len(descs)
    if n == 1:
        return {0: None}, 0
    C = np.zeros((n, n), dtype=np.float64)
    for i in range(n):
        for j in range(i + 1, n):
            v = float(np.minimum(W[i], W[j]).sum())
            C[i, j] = C[j, i] = v
    totals = np.array([max(d['weight_total'], 1e-9) for d in descs], dtype=np.float64)
    cooc = C / np.minimum(totals[:, None], totals[None, :])
    centers = np.array([d['centroid'] for d in descs], dtype=np.float64)
    dist = np.sqrt(((centers[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2))
    finite = dist[dist > 1e-9]
    scale = float(np.median(finite)) if len(finite) else 1.0
    prox = 1.0 / (1.0 + (dist / max(scale, 1e-6)) ** 2)
    edge = cooc * 5.0 + prox

    excluded = {d['group'] for d in descs}
    root = 0
    best_root_dist = 1e30
    for i, d in enumerate(descs):
        _bn, bd = _physics_nearest_bone(arm, d['centroid'], excluded)
        if bd < best_root_dist:
            best_root_dist = bd
            root = i

    in_tree = {root}
    parents = {root: None}
    while len(in_tree) < n:
        best = None
        for i in in_tree:
            for j in range(n):
                if j in in_tree:
                    continue
                score = float(edge[i, j])
                if best is None or score > best[0]:
                    best = (score, i, j)
        if best is None:
            break
        _score, pi, cj = best
        parents[cj] = pi
        in_tree.add(cj)
    return parents, root


def _physics_shape_for(desc, batch_name, mode):
    if mode and mode != 'AUTO':
        return mode
    text = (batch_name + ' ' + desc['group']).lower()
    if any(k in text for k in ('hair', '发', '髮', '髪', 'ponytail', 'twin tail', 'twintail', 'ribbon')):
        return 'CAPSULE'
    if any(k in text for k in ('skirt', '裙', 'スカート', 'dress', 'coat', '披风', '斗篷', 'cloth', '布', '衣摆')):
        return 'BOX'
    ext = desc['extents']
    ratio = float(ext[0]) / max(float(ext[1]), float(ext[2]), 1e-4)
    return 'CAPSULE' if ratio >= 1.8 else 'BOX'


def _physics_selected_bone_names(arm):
    names = []
    if arm is None or arm.type != 'ARMATURE':
        return names
    try:
        for pb in arm.pose.bones:
            if getattr(pb, 'select', False) or getattr(pb.bone, 'select', False):
                if pb.name not in names:
                    names.append(pb.name)
    except Exception:
        pass
    if not names:
        try:
            for bone in arm.data.bones:
                if getattr(bone, 'select', False) and bone.name not in names:
                    names.append(bone.name)
        except Exception:
            pass
    return names


def _physics_active_bone_name(arm):
    if arm is None or arm.type != 'ARMATURE':
        return ''
    try:
        active = arm.data.bones.active
        if active is not None:
            return active.name
    except Exception:
        pass
    names = _physics_selected_bone_names(arm)
    return names[0] if names else ''


def _physics_migrate_old_defaults(st):
    """One-time migration from the old maximum-damping defaults (1.0/1.0)."""
    if getattr(st, 'defaults_migrated', False):
        return
    if abs(float(st.linear_damping) - 1.0) < 1e-4 and abs(float(st.angular_damping) - 1.0) < 1e-4:
        st.linear_damping = 0.04
        st.angular_damping = 0.1
    st.defaults_migrated = True


class MIGOTO_OT_physics_pick_point(bpy.types.Operator):
    """在 3D 视图左键拾取起点或终点（也可以直接在面板里输入坐标）"""
    bl_idname = "migoto.physics_pick_point"
    bl_label = "拾取物理点 / Pick Physics Point"
    bl_options = {'REGISTER', 'UNDO'}

    target: bpy.props.StringProperty(default='start')

    def invoke(self, context, event):
        area = context.area
        if area is None or area.type != 'VIEW_3D':
            self.report({'WARNING'}, '请在 3D 视图中使用')
            return {'CANCELLED'}
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            self.report({'WARNING'}, '找不到 3D 视图窗口')
            return {'CANCELLED'}
        self._region = region
        try:
            context.window.cursor_modal_set('CROSSHAIR')
            context.workspace.status_text_set('左键：拾取点 | Esc / 右键：取消')
        except Exception:
            pass
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _end(self, context):
        try:
            context.window.cursor_modal_restore()
            context.workspace.status_text_set(None)
        except Exception:
            pass

    def modal(self, context, event):
        if event.type in {'ESC', 'RIGHTMOUSE'}:
            self._end(context)
            return {'CANCELLED'}
        if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
            return {'RUNNING_MODAL'}
        try:
            from bpy_extras.view3d_utils import region_2d_to_origin_3d, region_2d_to_vector_3d
            region = self._region
            coord = (event.mouse_x - region.x, event.mouse_y - region.y)
            origin = region_2d_to_origin_3d(region, region.data, coord)
            direction = region_2d_to_vector_3d(region, region.data, coord)
            depsgraph = context.evaluated_depsgraph_get()
            hit, loc, _normal, _index, _obj, _matrix = context.scene.ray_cast(
                depsgraph, origin, direction, distance=1e10)
            if not hit:
                cursor = context.scene.cursor.location
                denom = direction.length_squared
                t = (cursor - origin).dot(direction) / denom if denom > 1e-12 else 10.0
                if t <= 0.0:
                    t = 10.0
                loc = origin + direction * t
            st = context.scene.migoto_physics_state
            if self.target == 'end':
                st.manual_end = loc
                st.last_report = '已拾取终点；再点生成等长骨链'
            else:
                st.manual_start = loc
                st.last_report = '已拾取起点；再拾取终点'
        except Exception as exc:
            self._end(context)
            self.report({'ERROR'}, f'拾取失败: {exc}')
            return {'CANCELLED'}
        self._end(context)
        return {'FINISHED'}


class MIGOTO_OT_physics_make_manual_chain(bpy.types.Operator):
    """按起点/终点和数量生成相连等长骨链，第一根骨以活动骨骼为父级"""
    bl_idname = "migoto.physics_make_manual_chain"
    bl_label = "生成等长骨链 / Create Equal Bone Chain"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        from mathutils import Vector
        mesh_obj = _physics_active_mesh(context)
        arm = _armature_for_mesh(context, mesh_obj) if mesh_obj is not None else None
        if arm is None:
            arm = _active_armature(context)
        if arm is None:
            self.report({'ERROR'}, '找不到骨架；请先选中 MMD 骨架网格')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        prev_active = context.view_layer.objects.active
        parent_name = _physics_active_bone_name(arm)
        parent_bone = arm.data.bones.get(parent_name) if parent_name else None
        if parent_bone is None:
            self.report({'ERROR'}, '请先在骨架里选中一根现有的父骨骼')
            return {'CANCELLED'}
        inv = arm.matrix_world.inverted()
        start = inv @ Vector(st.manual_start)
        end = inv @ Vector(st.manual_end)
        delta = end - start
        if delta.length < 1e-5:
            self.report({'ERROR'}, '起点和终点不能重合')
            return {'CANCELLED'}
        count = int(st.manual_count)
        if count < 2:
            self.report({'ERROR'}, '骨骼数量至少为 2')
            return {'CANCELLED'}
        base = (st.batch_name or 'Physics').strip() or 'Physics'
        used = set(arm.data.bones.keys())
        names = []
        for i in range(count):
            candidate = f'{base}_{i + 1:02d}'
            k = 2
            while candidate in used:
                candidate = f'{base}_{i + 1:02d}.{k:03d}'
                k += 1
            used.add(candidate)
            names.append(candidate)
        step = delta / count
        try:
            if context.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            view_layer = context.view_layer
            for o in view_layer.objects:
                try:
                    o.select_set(False)
                except Exception:
                    pass
            arm.hide_set(False)
            arm.select_set(True)
            view_layer.objects.active = arm
            bpy.ops.object.mode_set(mode='EDIT')
            ebs = arm.data.edit_bones
            parent_eb = ebs.get(parent_bone.name)
            if parent_eb is None:
                bpy.ops.object.mode_set(mode='OBJECT')
                self.report({'ERROR'}, '找不到父骨骼')
                return {'CANCELLED'}
            prev = None
            for i, name in enumerate(names):
                eb = ebs.new(name)
                eb.head = start + step * i
                eb.tail = start + step * (i + 1)
                eb.use_deform = True
                eb.parent = parent_eb if i == 0 else prev
                eb.use_connect = False
                prev = eb
            bpy.ops.object.mode_set(mode='OBJECT')
        except Exception as exc:
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass
            self.report({'ERROR'}, f'生成骨链失败: {exc}')
            return {'CANCELLED'}
        try:
            for pb in arm.pose.bones:
                if hasattr(pb, 'select'):
                    pb.select = False
                if hasattr(pb.bone, 'select'):
                    pb.bone.select = False
            for name in names:
                pb = arm.pose.bones.get(name)
                if pb is not None:
                    if hasattr(pb, 'select'):
                        pb.select = True
                    if hasattr(pb.bone, 'select'):
                        pb.bone.select = True
            arm.data.bones.active = arm.data.bones.get(names[0])
        except Exception:
            pass
        try:
            if mesh_obj is not None:
                context.view_layer.objects.active = mesh_obj
                mesh_obj.select_set(True)
        except Exception:
            pass
        st.last_report = (f'已生成 {count} 根等长相连骨链（父级 {parent_bone.name}）；'
                          f'已自动选中新骨链，use_connect=False 可单独移动')
        return {'FINISHED'}


class MIGOTO_OT_physics_bind_weights_by_distance(bpy.types.Operator):
    """把选中的顶点组权重按顶点到选中骨段的距离分配给最近的骨骼"""
    bl_idname = "migoto.physics_bind_weights_by_distance"
    bl_label = "按距离绑定权重 / Bind Weights by Distance"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import numpy as np
        mesh_obj = _physics_active_mesh(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中带权重的网格')
            return {'CANCELLED'}
        arm = _armature_for_mesh(context, mesh_obj)
        if arm is None:
            self.report({'ERROR'}, '找不到网格绑定的骨架')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        src_names = []
        for it in st.items:
            if it.selected and mesh_obj.vertex_groups.get(it.name) and it.name not in src_names:
                src_names.append(it.name)
        if not src_names:
            self.report({'ERROR'}, '请先在物理面板点击选中至少一个权重组')
            return {'CANCELLED'}
        bone_names = _physics_selected_bone_names(arm)
        if not bone_names:
            self.report({'ERROR'}, '请先在 3D 视图选中要绑定的骨骼（可 Shift 多选）')
            return {'CANCELLED'}

        W = _physics_weight_matrix(mesh_obj, src_names)
        totals = W.sum(axis=0)
        vids = np.nonzero(totals > 1e-6)[0]
        if len(vids) == 0:
            self.report({'WARNING'}, '选中的顶点组没有有效权重')
            return {'CANCELLED'}
        points = _physics_points_for_mesh(mesh_obj, arm)
        P = np.asarray(points, dtype=np.float64)[vids]
        A = np.asarray([arm.data.bones[n].head_local[:] for n in bone_names], dtype=np.float64)
        B = np.asarray([arm.data.bones[n].tail_local[:] for n in bone_names], dtype=np.float64)
        dist2 = np.empty((len(vids), len(bone_names)), dtype=np.float64)
        for k in range(len(bone_names)):
            ab = B[k] - A[k]
            denom = float(np.dot(ab, ab))
            if denom < 1e-12:
                seg = np.broadcast_to(A[k], P.shape)
            else:
                t = np.clip(((P - A[k]) @ ab) / denom, 0.0, 1.0)
                seg = A[k] + t[:, None] * ab
            dist2[:, k] = np.sum((P - seg) ** 2, axis=1)

        if len(bone_names) == 1:
            idx1 = np.zeros(len(vids), dtype=int)
            idx2 = idx1.copy()
            w1 = np.ones(len(vids), dtype=np.float64)
        else:
            indices = np.argsort(dist2, axis=1)[:, :2]
            idx1 = indices[:, 0]
            idx2 = indices[:, 1]
            d1 = np.sqrt(np.maximum(dist2[np.arange(len(vids)), idx1], 0.0))
            d2 = np.sqrt(np.maximum(dist2[np.arange(len(vids)), idx2], 0.0))
            w1 = d2 / (d1 + d2 + 1e-12)
            w1 = np.where(w1 < 0.02, 0.0, w1)
            w1 = np.where(w1 > 0.98, 1.0, w1)

        try:
            bpy.ops.migoto.physics_clear_preview()
        except Exception:
            pass
        for name in list(src_names) + list(bone_names):
            vg = mesh_obj.vertex_groups.get(name)
            if vg is not None:
                mesh_obj.vertex_groups.remove(vg)
        vgs = {name: mesh_obj.vertex_groups.new(name=name) for name in bone_names}
        for j, vi in enumerate(vids):
            total = float(totals[vi])
            wa = float(w1[j])
            if wa > 0.001:
                vgs[bone_names[int(idx1[j])]].add([int(vi)], float(min(1.0, total * wa)), 'REPLACE')
            if wa < 0.999 and len(bone_names) > 1:
                vgs[bone_names[int(idx2[j])]].add(
                    [int(vi)], float(min(1.0, total * (1.0 - wa))), 'REPLACE')
        mesh_obj.vertex_groups.active_index = vgs[bone_names[0]].index
        try:
            bpy.ops.migoto.physics_scan_groups()
        except Exception:
            pass
        st.last_report = (f'已按距离将 {len(src_names)} 个权重组绑定到 {len(bone_names)} 根骨骼'
                          f'（{len(vids)} 个顶点；最近 2 骨按距离分配）')
        return {'FINISHED'}


class MIGOTO_OT_physics_generate_rigid_for_selected(bpy.types.Operator):
    """为当前选中的骨骼按骨骼几何生成 MMD 刚体并按骨架父子关系生成关节"""
    bl_idname = "migoto.physics_generate_rigid_for_selected"
    bl_label = "为选中骨骼生成刚体 / Generate Rigid Bodies"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import numpy as np
        from mathutils import Vector, Matrix, Quaternion, Euler
        arm = _active_armature(context)
        if arm is None:
            self.report({'ERROR'}, '请先选中一个骨架')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        sel_names = _physics_selected_bone_names(arm)
        if not sel_names:
            self.report({'ERROR'}, '请先在 3D 视图选中要生成刚体的骨骼')
            return {'CANCELLED'}
        try:
            rb_mod, model_mod = _physics_get_mmd_api()
            FnRigidBody = rb_mod.FnRigidBody
            FnModel = model_mod.FnModel
            root_obj = FnModel.find_root_object(arm)
            if root_obj is None:
                raise RuntimeError('找不到 MMD 模型根对象，需 MMD Tools 导入的骨架')
        except Exception as exc:
            self.report({'ERROR'}, f'需要启用 MMD Tools：{exc}')
            return {'CANCELLED'}

        descs = []
        for name in sel_names:
            bone = arm.data.bones.get(name)
            if bone is None:
                continue
            head = np.asarray(bone.head_local[:], dtype=np.float64)
            tail = np.asarray(bone.tail_local[:], dtype=np.float64)
            vec = tail - head
            length = float(np.linalg.norm(vec))
            if length < 1e-5:
                continue
            axis = vec / length
            ref = np.array([1.0, 0.0, 0.0]) if abs(axis[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
            second = np.cross(ref, axis)
            sn = float(np.linalg.norm(second))
            if sn < 1e-8:
                second = np.array([0.0, 1.0, 0.0])
                sn = 1.0
            second = second / sn
            third = np.cross(axis, second)
            axes = np.column_stack((axis, second, third))
            if np.linalg.det(axes) < 0:
                axes[:, 2] *= -1.0
            cross = max(length * 0.3, 0.01)
            descs.append({
                'group': name,
                'centroid': (head + tail) * 0.5,
                'axes': axes,
                'extents': np.array([length, cross, cross], dtype=np.float64),
            })
        if not descs:
            self.report({'WARNING'}, '选中的骨骼长度为零，无法生成刚体')
            return {'CANCELLED'}

        all_body_by_bone = {}
        for obj in bpy.data.objects:
            if getattr(obj, 'mmd_type', '') != 'RIGID_BODY':
                continue
            try:
                bname = obj.mmd_rigid.bone
            except Exception:
                bname = ''
            if bname and bname not in all_body_by_bone:
                all_body_by_bone[bname] = obj
        existing_joints = {}
        for obj in bpy.data.objects:
            if getattr(obj, 'mmd_type', '') != 'JOINT':
                continue
            try:
                c = obj.rigid_body_constraint
                if c is not None and c.object1 is not None and c.object2 is not None:
                    existing_joints.setdefault((c.object1.name, c.object2.name), []).append(obj)
            except Exception:
                pass

        try:
            rb_mod.setRigidBodyWorldEnabled(True)
            rigid_group = FnModel.ensure_rigid_group_object(context, root_obj)
            joint_group = FnModel.ensure_joint_group_object(context, root_obj)
        except Exception as exc:
            self.report({'ERROR'}, f'无法建立 MMD 刚体/关节组：{exc}')
            return {'CANCELLED'}
        rg_inv = rigid_group.matrix_world.inverted()
        rg_q_inv = rigid_group.matrix_world.to_quaternion().inverted()
        jg_inv = joint_group.matrix_world.inverted()
        arm_mw = arm.matrix_world
        arm_q = arm_mw.to_quaternion()
        shape_int = {
            'SPHERE': rb_mod.SHAPE_SPHERE,
            'BOX': rb_mod.SHAPE_BOX,
            'CAPSULE': rb_mod.SHAPE_CAPSULE,
        }
        _physics_migrate_old_defaults(st)
        context.scene.gravity = (0.0, 0.0, float(st.gravity_z))
        collision_group = int(max(0, min(15, st.collision_group)))
        no_collide_same_group = [bool(v) for v in st.collision_ignore_mask]
        no_collide_same_group[collision_group] = True

        bodies = {}
        desc_by_name = {}
        created_bodies = 0
        updated_bodies = 0
        for d in descs:
            name = d['group']
            desc_by_name[name] = d
            if name in all_body_by_bone:
                body = all_body_by_bone[name]
                updated_bodies += 1
            else:
                body = FnRigidBody.new_rigid_body_object(context, rigid_group)
                created_bodies += 1
            shape = _physics_shape_for(d, st.batch_name, st.shape)
            ext = d['extents']
            if shape == 'CAPSULE':
                radius = float(np.clip((ext[1] + ext[2]) * 0.25, 0.008, 0.25))
                height = max(0.01, float(ext[0]) - 2.0 * radius)
                size = Vector((radius, height, 0.0))
                q_arm = Vector(d['axes'][:, 0]).to_track_quat('Z', 'Y')
            elif shape == 'BOX':
                size = Vector((
                    max(float(ext[0]) * 0.5, 0.005),
                    max(float(ext[1]) * 0.5, 0.005),
                    max(float(ext[2]) * 0.5, 0.005),
                ))
                q_arm = Matrix(np.asarray(d['axes']).tolist()).to_quaternion()
            else:
                radius = max(float(ext[0]) * 0.5, 0.008)
                size = Vector((radius, 0.0, 0.0))
                q_arm = Quaternion((1.0, 0.0, 0.0, 0.0))
                shape = 'SPHERE'
            q_world = arm_q @ q_arm
            eul = (rg_q_inv @ q_world).to_euler('YXZ')
            loc = rg_inv @ (arm_mw @ Vector(d['centroid']))
            FnRigidBody.setup_rigid_body_object(
                obj=body,
                shape_type=shape_int[shape],
                location=loc,
                rotation=eul,
                size=size,
                dynamics_type=2,
                collision_group_number=collision_group,
                collision_group_mask=no_collide_same_group,
                name=name + '_Rigid',
                name_e=name + '_Rigid',
                bone=name,
                friction=float(st.friction),
                mass=float(st.mass),
                angular_damping=float(st.angular_damping),
                linear_damping=float(st.linear_damping),
                bounce=float(st.bounce),
            )
            try:
                body.hide_set(True)
            except Exception:
                pass
            bodies[name] = body
            all_body_by_bone[name] = body

        try:
            display_size = float(FnModel.get_empty_display_size(root_obj))
        except Exception:
            display_size = 0.1
        if not (display_size and np.isfinite(display_size)):
            display_size = 0.1
        stiff = float(st.stiffness)
        anchors = {}
        created_anchors = 0
        updated_anchors = 0
        created_joints = 0
        updated_joints = 0

        def _anchor_for(parent_name, child_name):
            nonlocal created_anchors, updated_anchors
            if parent_name in anchors:
                return anchors[parent_name]
            child_body = bodies.get(child_name)
            child_bone = arm.data.bones.get(child_name)
            if child_body is None or child_bone is None:
                return None
            try:
                a_shape = child_body.mmd_rigid.shape
                a_size = Vector(child_body.mmd_rigid.size)
                a_rot = child_body.rotation_euler.copy()
            except Exception:
                return None
            a_loc = rg_inv @ (arm_mw @ child_bone.head_local)
            existing = all_body_by_bone.get(parent_name)
            if existing is not None:
                if 'PhysAnchor_Rigid' in existing.name:
                    FnRigidBody.setup_rigid_body_object(
                        obj=existing,
                        shape_type=shape_int.get(a_shape, rb_mod.SHAPE_SPHERE),
                        location=a_loc,
                        rotation=a_rot,
                        size=a_size,
                        dynamics_type=0,
                        collision_group_number=collision_group,
                        collision_group_mask=[True] * 16,
                        name=parent_name + '_PhysAnchor_Rigid',
                        name_e=parent_name + '_PhysAnchor_Rigid',
                        bone=parent_name,
                        friction=float(st.friction),
                        mass=float(st.mass),
                        angular_damping=float(st.angular_damping),
                        linear_damping=float(st.linear_damping),
                        bounce=float(st.bounce),
                    )
                    try:
                        existing.hide_set(True)
                    except Exception:
                        pass
                    updated_anchors += 1
                anchors[parent_name] = existing
                return existing
            anchor = FnRigidBody.new_rigid_body_object(context, rigid_group)
            FnRigidBody.setup_rigid_body_object(
                obj=anchor,
                shape_type=shape_int.get(a_shape, rb_mod.SHAPE_SPHERE),
                location=a_loc,
                rotation=a_rot,
                size=a_size,
                dynamics_type=0,
                collision_group_number=collision_group,
                collision_group_mask=[True] * 16,
                name=parent_name + '_PhysAnchor_Rigid',
                name_e=parent_name + '_PhysAnchor_Rigid',
                bone=parent_name,
                friction=float(st.friction),
                mass=float(st.mass),
                angular_damping=float(st.angular_damping),
                linear_damping=float(st.linear_damping),
                bounce=float(st.bounce),
            )
            try:
                anchor.hide_set(True)
            except Exception:
                pass
            anchors[parent_name] = anchor
            all_body_by_bone[parent_name] = anchor
            created_anchors += 1
            return anchor

        def _add_joint(jname, body_a, body_b, loc_arm, shape):
            nonlocal created_joints, updated_joints
            pair = (body_a.name, body_b.name)
            base_lim = 0.17 if shape == 'BOX' else 0.26
            lim = max(0.02, base_lim * (1.0 - 0.55 * stiff))
            spring = 50.0 * stiff
            jloc = jg_inv @ (arm_mw @ Vector(loc_arm))
            old_joints = existing_joints.get(pair, [])
            for old_joint in old_joints:
                FnRigidBody.setup_joint_object(
                    old_joint,
                    location=jloc,
                    rotation=Euler((0.0, 0.0, 0.0)),
                    rigid_a=body_a,
                    rigid_b=body_b,
                    maximum_location=Vector((0.0, 0.0, 0.0)),
                    minimum_location=Vector((0.0, 0.0, 0.0)),
                    maximum_rotation=Euler((lim, 0.0, lim)),
                    minimum_rotation=Euler((-lim, 0.0, -lim)),
                    spring_angular=Vector((spring, 0.0, spring)),
                    spring_linear=Vector((0.0, 0.0, 0.0)),
                    name=jname,
                    name_e=jname,
                )
                try:
                    old_joint.hide_set(True)
                except Exception:
                    pass
                updated_joints += 1
            if old_joints:
                return
            joint = FnRigidBody.new_joint_object(context, joint_group, display_size)
            FnRigidBody.setup_joint_object(
                joint,
                location=jloc,
                rotation=Euler((0.0, 0.0, 0.0)),
                rigid_a=body_a,
                rigid_b=body_b,
                maximum_location=Vector((0.0, 0.0, 0.0)),
                minimum_location=Vector((0.0, 0.0, 0.0)),
                maximum_rotation=Euler((lim, 0.0, lim)),
                minimum_rotation=Euler((-lim, 0.0, -lim)),
                spring_angular=Vector((spring, 0.0, spring)),
                spring_linear=Vector((0.0, 0.0, 0.0)),
                name=jname,
                name_e=jname,
            )
            try:
                joint.hide_set(True)
            except Exception:
                pass
            existing_joints[pair] = [joint]
            created_joints += 1

        for name, d in desc_by_name.items():
            b = arm.data.bones.get(name)
            if b is None or b.parent is None:
                continue
            pname = b.parent.name
            pbody = bodies.get(pname)
            if pbody is None:
                pbody = _anchor_for(pname, name)
            if pbody is None:
                continue
            shape = _physics_shape_for(d, st.batch_name, st.shape)
            _add_joint(f'{st.batch_name}_J_{name}', pbody, bodies[name], b.head_local, shape)

        st.last_report = (f'已为选中骨骼应用设置：新刚体 {created_bodies}，更新刚体 {updated_bodies}，'
                          f'新锚点 {created_anchors}，更新锚点 {updated_anchors}，'
                          f'新关节 {created_joints}，更新关节 {updated_joints}')
        return {'FINISHED'}


class MIGOTO_OT_physics_reset_defaults(bpy.types.Operator):
    """恢复推荐的 MMD 物理参数（与 MMD Tools 阻尼默认一致）"""
    bl_idname = "migoto.physics_reset_defaults"
    bl_label = "恢复推荐默认 / Reset Defaults"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        st = context.scene.migoto_physics_state
        st.mass = 1.0
        st.friction = 0.0
        st.bounce = 0.0
        st.linear_damping = 0.04
        st.angular_damping = 0.1
        st.gravity_z = -9.81
        st.stiffness = 0.5
        st.collision_group = 5
        for i in range(16):
            st.collision_ignore_mask[i] = False
        st.defaults_migrated = True
        self.report({'INFO'}, '已恢复推荐物理默认：线性阻尼 0.04，角阻尼 0.1，重力 -9.81')
        return {'FINISHED'}


class MIGOTO_OT_physics_scan_groups(bpy.types.Operator):
    """读取当前网格的顶点组，供物理生成面板多选"""
    bl_idname = "migoto.physics_scan_groups"
    bl_label = "读取顶点组 / Scan Vertex Groups"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        mesh_obj = _physics_active_mesh(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        selected_before = {it.name for it in st.items if it.selected}
        totals = [0.0] * len(mesh_obj.vertex_groups)
        counts = [0] * len(mesh_obj.vertex_groups)
        for v in mesh_obj.data.vertices:
            for g in v.groups:
                if 0 <= g.group < len(totals) and g.weight > 1e-5:
                    totals[g.group] += g.weight
                    counts[g.group] += 1
        st.items.clear()
        for vg in mesh_obj.vertex_groups:
            if vg.name == _PHYSICS_PREVIEW_GROUP:
                continue
            item = st.items.add()
            item.name = vg.name
            item.selected = vg.name in selected_before
            item.weight_total = totals[vg.index]
            item.vertex_count = counts[vg.index]
        st.active_index = 0
        st.preview_mesh = mesh_obj.name if mesh_obj.vertex_groups.get(_PHYSICS_PREVIEW_GROUP) else ''
        self.report({'INFO'}, f'读取 {len(st.items)} 个顶点组')
        return {'FINISHED'}


class MIGOTO_OT_physics_toggle_weight(bpy.types.Operator):
    """点击列表项立即切换并重新叠加显示权重"""
    bl_idname = "migoto.physics_toggle_weight"
    bl_label = "切换物理权重预览 / Toggle Weight Preview"
    bl_options = {'REGISTER', 'UNDO'}

    group_name: bpy.props.StringProperty()

    def execute(self, context):
        st = context.scene.migoto_physics_state
        item = next((it for it in st.items if it.name == self.group_name), None)
        if item is None:
            return {'CANCELLED'}
        item.selected = not item.selected
        if any(it.selected for it in st.items):
            result = bpy.ops.migoto.physics_preview_weights()
            return {'FINISHED'} if 'FINISHED' in result else {'CANCELLED'}
        result = bpy.ops.migoto.physics_clear_preview()
        st.last_report = '未选择顶点组（叠加预览已清除）'
        return {'FINISHED'} if 'FINISHED' in result else {'CANCELLED'}


class MIGOTO_OT_physics_preview_weights(bpy.types.Operator):
    """单选时显示原顶点组；多选时把权重相加生成临时预览"""
    bl_idname = "migoto.physics_preview_weights"
    bl_label = "叠加显示权重 / Preview Selected Weights"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import numpy as np
        mesh_obj = _physics_active_mesh(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中一个网格对象')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        names = []
        for it in st.items:
            if it.selected and mesh_obj.vertex_groups.get(it.name) and it.name not in names:
                names.append(it.name)
        if not names:
            self.report({'WARNING'}, '请先在列表中勾选要叠加的顶点组')
            return {'CANCELLED'}
        if len(names) == 1:
            # A single group is shown directly so weight painting edits the
            # real group (no temporary aggregate group is needed).
            old = mesh_obj.vertex_groups.get(_PHYSICS_PREVIEW_GROUP)
            if old is not None:
                mesh_obj.vertex_groups.remove(old)
            vg = mesh_obj.vertex_groups.get(names[0])
            if vg is None:
                self.report({'WARNING'}, '所选顶点组不存在')
                return {'CANCELLED'}
            mesh_obj.vertex_groups.active_index = vg.index
            st.preview_mesh = mesh_obj.name
            st.last_report = f'显示原顶点组 {names[0]}（可直接编辑权重）'
            _weight_paint_with_pose(context, mesh_obj)
            self.report({'INFO'}, st.last_report)
            return {'FINISHED'}
        W = _physics_weight_matrix(mesh_obj, names)
        sums = W.sum(axis=0)
        max_sum = float(sums.max()) if len(sums) else 0.0
        if max_sum <= 0.0:
            self.report({'WARNING'}, '勾选的顶点组没有有效权重')
            return {'CANCELLED'}
        old = mesh_obj.vertex_groups.get(_PHYSICS_PREVIEW_GROUP)
        if old is not None:
            mesh_obj.vertex_groups.remove(old)
        vg = mesh_obj.vertex_groups.new(name=_PHYSICS_PREVIEW_GROUP)
        for vi, val in enumerate(sums):
            if val > 1e-7:
                vg.add([vi], float(min(1.0, val / max_sum)), 'REPLACE')
        mesh_obj.vertex_groups.active_index = vg.index
        st.preview_mesh = mesh_obj.name
        st.last_report = f'已叠加 {len(names)} 个顶点组（最大权重和 {max_sum:.2f}）'
        _weight_paint_with_pose(context, mesh_obj)
        self.report({'INFO'}, st.last_report)
        return {'FINISHED'}


class MIGOTO_OT_physics_clear_preview(bpy.types.Operator):
    """删除物理权重预览顶点组"""
    bl_idname = "migoto.physics_clear_preview"
    bl_label = "清除权重预览 / Clear Preview"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        st = context.scene.migoto_physics_state
        mesh_obj = bpy.data.objects.get(st.preview_mesh) if st.preview_mesh else _physics_active_mesh(context)
        removed = False
        if mesh_obj and mesh_obj.type == 'MESH':
            vg = mesh_obj.vertex_groups.get(_PHYSICS_PREVIEW_GROUP)
            if vg is not None:
                mesh_obj.vertex_groups.remove(vg)
                removed = True
                if mesh_obj.vertex_groups:
                    idx = min(max(mesh_obj.vertex_groups.active_index, 0),
                              len(mesh_obj.vertex_groups) - 1)
                    mesh_obj.vertex_groups.active_index = idx
        st.preview_mesh = ''
        if removed:
            self.report({'INFO'}, '已清除物理权重预览')
        return {'FINISHED'}


class MIGOTO_OT_physics_generate(bpy.types.Operator):
    """按所选权重的范围/重叠关系生成 MMD 物理骨骼、刚体和关节"""
    bl_idname = "migoto.physics_generate"
    bl_label = "生成物理骨骼与刚体 / Generate Physics Rig"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import numpy as np
        from mathutils import Vector, Matrix, Quaternion, Euler

        mesh_obj = _physics_active_mesh(context)
        if mesh_obj is None:
            self.report({'ERROR'}, '请先选中一个带权重的网格对象')
            return {'CANCELLED'}
        st = context.scene.migoto_physics_state
        names = []
        for it in st.items:
            if it.selected and mesh_obj.vertex_groups.get(it.name) and it.name not in names:
                names.append(it.name)
        if not names:
            self.report({'ERROR'}, '请先读取并勾选至少一个顶点组')
            return {'CANCELLED'}
        arm = _armature_for_mesh(context, mesh_obj)
        if arm is None:
            self.report({'ERROR'}, '找不到驱动物理骨架的 Armature，请先绑定 MMD 骨架')
            return {'CANCELLED'}
        try:
            rb_mod, model_mod = _physics_get_mmd_api()
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        try:
            root_obj = model_mod.FnModel.find_root_object(arm)
        except Exception:
            root_obj = None
        if root_obj is None:
            self.report({'ERROR'}, '这个骨架不是 MMD Tools 导入的模型根：请先用 MMD Tools 导入 PMX，再绑定模组网格')
            return {'CANCELLED'}

        try:
            if context.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            pass
        pv = mesh_obj.vertex_groups.get(_PHYSICS_PREVIEW_GROUP)
        if pv is not None:
            mesh_obj.vertex_groups.remove(pv)
            st.preview_mesh = ''

        W = _physics_weight_matrix(mesh_obj, names)
        pts = _physics_points_for_mesh(mesh_obj, arm)
        all_desc = _physics_analyze_groups(pts, W, names)
        descs = [d for d in all_desc if d]
        if not descs:
            self.report({'ERROR'}, '所选顶点组没有有效权重')
            return {'CANCELLED'}
        W = W[[d['windex'] for d in descs]]
        for d in descs:
            d['shape'] = _physics_shape_for(d, st.batch_name, st.shape)
        parents, root_idx = _physics_chain_plan(descs, W, arm)
        excluded = {d['group'] for d in descs}
        anchor_parent_bone, _bd = _physics_nearest_bone(arm, descs[root_idx]['centroid'], excluded)

        batch = (st.batch_name or '').strip() or 'Physics'
        batch = batch.replace('\\', '_').replace('/', '_')
        used = set(mesh_obj.vertex_groups.keys()) | set(arm.data.bones.keys())
        for i, d in enumerate(descs, 1):
            base = f'{batch}_{i:02d}'
            cand = base
            n = 2
            while cand in used:
                cand = f'{base}_{n}'
                n += 1
            d['new_name'] = cand
            used.add(cand)
        anchor_name = f'{batch}_Anchor'
        n = 2
        while anchor_name in used:
            anchor_name = f'{batch}_Anchor_{n}'
            n += 1
        used.add(anchor_name)

        # Connected chain geometry: a child's head is exactly its parent's
        # tail (and the root head is the anchor tail), so the result is a
        # head-to-tail bone chain instead of disconnected capsule centres.
        order = []
        seen_order = set()

        def _visit(i):
            if i in seen_order:
                return
            seen_order.add(i)
            pi = parents.get(i)
            if pi is not None:
                _visit(pi)
            order.append(i)

        for i in range(len(descs)):
            _visit(i)

        for i in order:
            d = descs[i]
            pi = parents.get(i)
            if pi is None:
                axis = d['axes'][:, 0].astype(np.float64).copy()
                an = float(np.linalg.norm(axis))
                if an < 1e-8:
                    axis = np.array([0.0, 0.0, 1.0])
                    an = 1.0
                axis = axis / an
                root_len = float(np.clip(float(d['extents'][0]) * 0.45, 0.02, 0.30))
                d['bone_tail'] = d['centroid'].copy()
                d['bone_head'] = d['centroid'] - axis * root_len
            else:
                head = descs[pi]['bone_tail'].copy()
                vec = d['centroid'] - head
                dist = float(np.linalg.norm(vec))
                if dist < 0.02:
                    axis = d['axes'][:, 0].astype(np.float64)
                    an = float(np.linalg.norm(axis))
                    if an < 1e-8:
                        axis = np.array([0.0, 0.0, 1.0])
                        an = 1.0
                    tail = head + (axis / an) * 0.02
                else:
                    tail = d['centroid'].copy()
                d['bone_head'] = head
                d['bone_tail'] = tail
            vec = d['bone_tail'] - d['bone_head']
            ln = float(np.linalg.norm(vec))
            d['bone_dir'] = vec / ln if ln > 1e-8 else np.array([0.0, 0.0, 1.0])
            d['bone_len'] = max(ln, 1e-5)
        root = descs[root_idx]
        anchor_len = float(np.clip(root['bone_len'] * 0.6, 0.02, 0.15))
        anchor_tail = root['bone_head'].copy()
        anchor_head = anchor_tail - root['bone_dir'] * anchor_len

        # Create the new bones in the MMD armature.
        view_layer = context.view_layer
        if arm.mode != 'OBJECT':
            view_layer.objects.active = arm
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass
        for o in view_layer.objects:
            try:
                o.select_set(False)
            except Exception:
                pass
        arm.hide_set(False)
        arm.hide_select = False
        arm.select_set(True)
        view_layer.objects.active = arm
        bpy.ops.object.mode_set(mode='EDIT')
        ebs = arm.data.edit_bones
        anchor_eb = ebs.new(anchor_name)
        anchor_eb.head = Vector(anchor_head)
        anchor_eb.tail = Vector(anchor_tail)
        anchor_eb.use_deform = True
        if anchor_parent_bone:
            pb = ebs.get(anchor_parent_bone)
            if pb is not None:
                anchor_eb.parent = pb
                anchor_eb.use_connect = False
        for d in descs:
            eb = ebs.new(d['new_name'])
            eb.head = Vector(d['bone_head'])
            eb.tail = Vector(d['bone_tail'])
            eb.use_deform = True
        for i, d in enumerate(descs):
            eb = ebs.get(d['new_name'])
            if eb is None:
                continue
            pi = parents.get(i)
            eb.parent = anchor_eb if pi is None else ebs.get(descs[pi]['new_name'])
            eb.use_connect = True
        bpy.ops.object.mode_set(mode='OBJECT')

        # Move the selected vertex groups onto the generated physics bones.
        renamed = {}
        for d in descs:
            vg = mesh_obj.vertex_groups.get(d['group'])
            if vg is not None:
                vg.name = d['new_name']
                renamed[d['group']] = d['new_name']
        for it in st.items:
            if it.name in renamed:
                it.name = renamed[it.name]
                it.selected = False

        FnRigidBody = rb_mod.FnRigidBody
        FnModel = model_mod.FnModel
        try:
            rb_mod.setRigidBodyWorldEnabled(True)
        except Exception:
            pass
        try:
            rigid_group = FnModel.ensure_rigid_group_object(context, root_obj)
            joint_group = FnModel.ensure_joint_group_object(context, root_obj)
        except Exception as exc:
            self.report({'ERROR'}, f'无法建立 MMD 刚体/关节组：{exc}')
            return {'CANCELLED'}

        rg_inv = rigid_group.matrix_world.inverted()
        rg_q_inv = rigid_group.matrix_world.to_quaternion().inverted()
        jg_inv = joint_group.matrix_world.inverted()
        arm_mw = arm.matrix_world
        arm_q = arm_mw.to_quaternion()
        shape_int = {
            'SPHERE': rb_mod.SHAPE_SPHERE,
            'BOX': rb_mod.SHAPE_BOX,
            'CAPSULE': rb_mod.SHAPE_CAPSULE,
        }

        bodies = {}
        _physics_migrate_old_defaults(st)
        context.scene.gravity = (0.0, 0.0, float(st.gravity_z))
        collision_group = int(max(0, min(15, st.collision_group)))
        no_collide_same_group = [bool(v) for v in st.collision_ignore_mask]
        no_collide_same_group[collision_group] = True
        for i, d in enumerate(descs):
            shape = d['shape']
            ext = d['extents']
            if shape == 'CAPSULE':
                radius = float(np.clip((ext[1] + ext[2]) * 0.25, 0.008, 0.25))
                height = max(0.01, float(ext[0]) - 2.0 * radius)
                size = Vector((radius, height, 0.0))
                q_arm = Vector(d['axes'][:, 0]).to_track_quat('Z', 'Y')
            elif shape == 'BOX':
                size = Vector((
                    max(float(ext[0]) * 0.5, 0.005),
                    max(float(ext[1]) * 0.5, 0.005),
                    max(float(ext[2]) * 0.5, 0.005),
                ))
                q_arm = Matrix(np.asarray(d['axes']).tolist()).to_quaternion()
            else:
                radius = max(float(ext[0]) * 0.5, 0.008)
                size = Vector((radius, 0.0, 0.0))
                q_arm = Quaternion((1.0, 0.0, 0.0, 0.0))
                shape = 'SPHERE'
            q_world = arm_q @ q_arm
            eul = (rg_q_inv @ q_world).to_euler('YXZ')
            loc = rg_inv @ (arm_mw @ Vector(d['centroid']))
            body = FnRigidBody.new_rigid_body_object(context, rigid_group)
            FnRigidBody.setup_rigid_body_object(
                obj=body,
                shape_type=shape_int[shape],
                location=loc,
                rotation=eul,
                size=size,
                dynamics_type=2,
                collision_group_number=collision_group,
                collision_group_mask=no_collide_same_group,
                name=d['new_name'] + '_Rigid',
                name_e=d['new_name'] + '_Rigid',
                bone=d['new_name'],
                friction=float(st.friction),
                mass=float(st.mass),
                angular_damping=float(st.angular_damping),
                linear_damping=float(st.linear_damping),
                bounce=float(st.bounce),
            )
            try:
                body.hide_set(True)
            except Exception:
                pass
            bodies[i] = body

        anchor_center = (anchor_head + anchor_tail) * 0.5
        anchor_loc = rg_inv @ (arm_mw @ Vector(anchor_center))
        root_body = bodies[root_idx]
        anchor_shape_name = root_body.mmd_rigid.shape
        anchor_size = Vector(root_body.mmd_rigid.size)
        anchor_rotation = root_body.rotation_euler.copy()
        anchor_body = FnRigidBody.new_rigid_body_object(context, rigid_group)
        FnRigidBody.setup_rigid_body_object(
            obj=anchor_body,
            shape_type=shape_int[anchor_shape_name],
            location=anchor_loc,
            rotation=anchor_rotation,
            size=anchor_size,
            dynamics_type=0,
            collision_group_number=collision_group,
            collision_group_mask=[True] * 16,
            name=anchor_name + '_Rigid',
            name_e=anchor_name + '_Rigid',
            bone=anchor_name,
            friction=float(st.friction),
            mass=float(st.mass),
            angular_damping=float(st.angular_damping),
            linear_damping=float(st.linear_damping),
            bounce=float(st.bounce),
        )
        try:
            anchor_body.hide_set(True)
        except Exception:
            pass

        try:
            display_size = float(FnModel.get_empty_display_size(root_obj))
        except Exception:
            display_size = 0.1
        if not (display_size and math.isfinite(display_size)):
            display_size = 0.1
        stiff = float(st.stiffness)

        def _add_joint(joint_name, body_a, body_b, loc_arm, shape):
            joint = FnRigidBody.new_joint_object(context, joint_group, display_size)
            base_lim = 0.17 if shape == 'BOX' else 0.26
            lim = max(0.02, base_lim * (1.0 - 0.55 * stiff))
            spring = 50.0 * stiff
            jloc = jg_inv @ (arm_mw @ Vector(loc_arm))
            FnRigidBody.setup_joint_object(
                joint,
                location=jloc,
                rotation=Euler((0.0, 0.0, 0.0)),
                rigid_a=body_a,
                rigid_b=body_b,
                maximum_location=Vector((0.0, 0.0, 0.0)),
                minimum_location=Vector((0.0, 0.0, 0.0)),
                maximum_rotation=Euler((lim, 0.0, lim)),
                minimum_rotation=Euler((-lim, 0.0, -lim)),
                spring_angular=Vector((spring, 0.0, spring)),
                spring_linear=Vector((0.0, 0.0, 0.0)),
                name=joint_name,
                name_e=joint_name,
            )
            try:
                joint.hide_set(True)
            except Exception:
                pass
            return joint

        joint_count = 0
        _add_joint(f'{batch}_J_Anchor', anchor_body, bodies[root_idx],
                   descs[root_idx]['bone_head'], descs[root_idx]['shape'])
        joint_count += 1
        for i, d in enumerate(descs):
            pi = parents.get(i)
            if pi is None:
                continue
            _add_joint(f'{batch}_J_{i + 1:02d}', bodies[pi], bodies[i],
                       d['bone_head'], d['shape'])
            joint_count += 1

        st.last_report = (f'已生成 {len(descs)} 根物理骨 + 1 锚骨，'
                          f'{len(descs) + 1} 个刚体，{joint_count} 个关节')
        self.report({'INFO'}, st.last_report)
        return {'FINISHED'}


def _collect_group_candidates(arm, bone, meshes, limit=10):
    """Vertex groups closest to a bone, by weighted distance to the bone segment."""
    if arm is None or bone is None or not meshes:
        return []
    a = arm.matrix_world @ bone.head_local
    b = arm.matrix_world @ bone.tail_local
    ab = b - a
    ab_len2 = ab.length_squared
    stats = {}
    for obj in meshes:
        if obj.type != 'MESH' or not obj.vertex_groups:
            continue
        mw = obj.matrix_world
        vgs = obj.vertex_groups
        for v in obj.data.vertices:
            if not v.groups:
                continue
            co = mw @ v.co
            if ab_len2 > 1e-12:
                t = (co - a).dot(ab) / ab_len2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                dist = (co - (a + ab * t)).length
            else:
                dist = (co - a).length
            for g in v.groups:
                if g.weight <= 0.001 or g.group >= len(vgs):
                    continue
                name = vgs[g.group].name
                item = stats.get(name)
                if item is None:
                    item = stats[name] = [0.0, 0.0, 0]
                item[0] += dist * g.weight
                item[1] += g.weight
                item[2] += 1
    cands = []
    for name, (weighted_dist, weight_sum, count) in stats.items():
        if name == bone.name:  # already merged into this bone
            continue
        avg_dist = weighted_dist / weight_sum if weight_sum > 0.0 else 1e9
        cands.append({'name': name, 'score': avg_dist, 'vertices': count})
    cands.sort(key=lambda c: c['score'])
    return cands[:limit]


class MIGOTO_OT_bind_group_to_bone(bpy.types.Operator):
    """把顶点组合并绑定到当前激活骨骼 / Merge a vertex group into the active bone"""
    bl_idname = "migoto.bind_group_to_bone"
    bl_label = "🔗 绑定到当前骨骼 / Bind Group to Active Bone"
    bl_options = {'REGISTER', 'UNDO'}

    group_name: bpy.props.StringProperty()
    mesh_name: bpy.props.StringProperty(default='')

    def execute(self, context):
        import json

        arm = _active_armature(context)
        if not arm:
            self.report({'ERROR'}, '请先选中一个骨架（并选中一根骨骼）')
            return {'CANCELLED'}
        bone = arm.data.bones.active
        if not bone:
            self.report({'ERROR'}, '骨架里没有激活的骨骼（在姿态模式/编辑模式点一根骨骼）')
            return {'CANCELLED'}
        if self.mesh_name:
            mesh_obj = bpy.data.objects.get(self.mesh_name)
            meshes = [mesh_obj] if mesh_obj and mesh_obj.type == 'MESH' else []
        else:
            meshes = _meshes_for_binding(context, arm)
        if not meshes:
            self.report({'ERROR'}, '请先选中网格对象，或让网格由该骨架驱动')
            return {'CANCELLED'}

        merged = 0
        total_moved = 0
        for obj in meshes:
            src = obj.vertex_groups.get(self.group_name)
            if not src:
                continue
            if src.name == bone.name:
                merged += 1
                continue
            target = obj.vertex_groups.get(bone.name)
            if target is None:
                target = obj.vertex_groups.new(name=bone.name)
            # Collect first: adding weights while iterating groups is unsafe
            moves = []
            for v in obj.data.vertices:
                for g in v.groups:
                    if g.group == src.index and g.weight > 0.0:
                        moves.append((v.index, g.weight))
                        break
            for vidx, weight in moves:
                target.add([vidx], weight, 'ADD')
            obj.vertex_groups.remove(src)
            total_moved += len(moves)

            # Remember the mapping and make sure the mesh is driven by the armature
            try:
                mapping = json.loads(obj.get('migoto_bone_map', '{}') or '{}')
            except Exception:
                mapping = {}
            mapping[self.group_name] = bone.name
            obj['migoto_bone_map'] = json.dumps(mapping, ensure_ascii=False)

            has_mod = any(m.type == 'ARMATURE' and m.object == arm for m in obj.modifiers)
            if not has_mod:
                mod = obj.modifiers.new(name='Armature', type='ARMATURE')
                mod.object = arm
            if obj.parent is None:
                obj.parent = arm
                obj.matrix_parent_inverse = arm.matrix_world.inverted()
            merged += 1

        if not merged:
            self.report({'ERROR'}, f'没有找到顶点组 {self.group_name}')
            return {'CANCELLED'}
        if hasattr(context.scene, 'migoto_group_candidates'):
            context.scene.migoto_group_candidates.clear()
        self.report({'INFO'}, f'{self.group_name} -> {bone.name}（合并权重 {total_moved} 个顶点）')
        return {'FINISHED'}


class MIGOTO_OT_find_group_candidates(bpy.types.Operator):
    """按到当前骨骼的距离排序，列出附近顶点组 / List vertex groups near the active bone"""
    bl_idname = "migoto.find_group_candidates"
    bl_label = "查找附近顶点组 / Find Nearby Groups"
    bl_options = {'REGISTER'}

    def execute(self, context):
        arm = _active_armature(context)
        if not arm:
            self.report({'ERROR'}, '请先选中一个骨架')
            return {'CANCELLED'}
        bone = arm.data.bones.active
        if not bone:
            self.report({'ERROR'}, '请先在姿态模式里选中一根骨骼')
            return {'CANCELLED'}
        meshes = _meshes_for_binding(context, arm)
        if not meshes:
            self.report({'ERROR'}, '请先选中网格对象，或让网格由该骨架驱动')
            return {'CANCELLED'}

        scene = context.scene
        coll = scene.migoto_group_candidates
        coll.clear()
        scene.migoto_candidate_bone = bone.name
        scene.migoto_candidate_armature = arm.name
        cands = _collect_group_candidates(arm, bone, meshes, limit=10)
        for c in cands:
            item = coll.add()
            item.name = c['name']
            item.score = c['score']
            item.vertices = c['vertices']
        if not cands:
            self.report({'WARNING'}, f'骨骼 {bone.name} 没有可绑定的候选顶点组')
        else:
            self.report({'INFO'}, f'为骨骼 {bone.name} 找到 {len(cands)} 个候选顶点组')
        return {'FINISHED'}


class MIGOTO_OT_bind_nearest_group(bpy.types.Operator):
    """把距离当前骨骼最近的顶点组绑定到该骨骼 / Bind the nearest vertex group to the active bone"""
    bl_idname = "migoto.bind_nearest_group"
    bl_label = "绑定最近顶点组 / Bind Nearest Group"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        arm = _active_armature(context)
        if not arm:
            self.report({'ERROR'}, '请先选中一个骨架')
            return {'CANCELLED'}
        bone = arm.data.bones.active
        if not bone:
            self.report({'ERROR'}, '请先在姿态模式里选中一根骨骼')
            return {'CANCELLED'}
        meshes = _meshes_for_binding(context, arm)
        if not meshes:
            self.report({'ERROR'}, '请先选中网格对象，或让网格由该骨架驱动')
            return {'CANCELLED'}
        if bone.name in _skipped_bone_names(arm):
            self.report({'WARNING'}, f'骨骼 {bone.name} 已屏蔽，自动匹配会跳过它；可取消屏蔽或手动绑定')
            return {'CANCELLED'}
        cands = _collect_group_candidates(arm, bone, meshes, limit=1)
        if not cands:
            self.report({'WARNING'}, f'骨骼 {bone.name} 没有可绑定的候选顶点组')
            return {'CANCELLED'}
        group_name = cands[0]['name']
        res = bpy.ops.migoto.bind_group_to_bone(group_name=group_name)
        if 'FINISHED' in res:
            self.report({'INFO'}, f'已将最近顶点组 {group_name} 绑定到 {bone.name}')
        return res


class MIGOTO_OT_bind_active_group(bpy.types.Operator):
    """把当前顶点组绑定到当前骨骼，保持当前模式 / Bind active vertex group to active bone"""
    bl_idname = "migoto.bind_active_group"
    bl_label = "绑定当前顶点组 / Bind Active Group"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            obj = next((o for o in context.selected_objects if o.type == 'MESH'), None)
        if not obj:
            self.report({'ERROR'}, '请先选中网格对象（权重绘制模式）')
            return {'CANCELLED'}
        vg = obj.vertex_groups.active
        if not vg:
            self.report({'ERROR'}, '请先在顶点组列表里选中一个顶点组')
            return {'CANCELLED'}
        arm = _active_armature(context)
        if not arm:
            self.report({'ERROR'}, '请先选中骨架（可在权重绘制模式下选择骨骼）')
            return {'CANCELLED'}
        bone = arm.data.bones.active
        if not bone:
            self.report({'ERROR'}, '请先在权重绘制模式里选中一根骨骼')
            return {'CANCELLED'}
        group_name = vg.name
        bone_name = bone.name
        res = bpy.ops.migoto.bind_group_to_bone(group_name=group_name, mesh_name=obj.name)
        if 'FINISHED' not in res:
            return {'CANCELLED'}
        new_vg = obj.vertex_groups.get(bone_name)
        if new_vg is not None:
            obj.vertex_groups.active_index = new_vg.index
        self.report({'INFO'}, f'{group_name} -> {bone_name}，继续选下一个顶点组和骨骼')
        return {'FINISHED'}


class MIGOTO_OT_bind_bone_to_group(bpy.types.Operator):
    """将选中的骨骼名绑定到选中的顶点组(重命名顶点组以匹配骨骼名) / Bind selected bone name to selected vertex group"""
    bl_idname = "migoto.bind_bone_to_group"
    bl_label = "绑定骨骼到顶点组 / Bind Bone to Group"
    bl_options = {'REGISTER', 'UNDO'}

    bone_name: bpy.props.StringProperty(name="骨骼名 / Bone Name")
    group_name: bpy.props.StringProperty(name="顶点组名 / Vertex Group")

    def invoke(self, context, event):
        # Pre-fill with current active bone and vertex group
        obj = context.active_object
        arm = None

        # Find armature
        for o in context.selected_objects:
            if o.type == 'ARMATURE':
                arm = o
                break

        if arm and arm.data.bones.active:
            self.bone_name = arm.data.bones.active.name
        if obj and obj.type == 'MESH' and obj.vertex_groups.active:
            self.group_name = obj.vertex_groups.active.name

        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            self.report({'ERROR'}, '请先选中网格对象')
            return {'CANCELLED'}

        vg = obj.vertex_groups.get(self.group_name)
        if not vg:
            self.report({'ERROR'}, f'顶点组不存在: {self.group_name}')
            return {'CANCELLED'}

        old_name = vg.name
        vg.name = self.bone_name
        self.report({'INFO'}, f'"{old_name}" → "{self.bone_name}"')
        return {'FINISHED'}


class MIGOTO_OT_bind_selected_bone(bpy.types.Operator):
    """选中骨骼和顶点组后一键绑定并自动绑定骨架 / Quick bind and auto-parent to armature"""
    bl_idname = "migoto.bind_selected_bone"
    bl_label = "一键绑定 / Quick Bind"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type != 'MESH':
            self.report({'ERROR'}, '请先选中网格对象')
            return {'CANCELLED'}

        arm = None
        for o in context.selected_objects:
            if o.type == 'ARMATURE':
                arm = o
                break
        if not arm:
            self.report({'ERROR'}, '请同时选中一个骨架')
            return {'CANCELLED'}

        bone = arm.data.bones.active
        vg = obj.vertex_groups.active
        if not bone:
            self.report({'ERROR'}, '请在骨架中选中一根骨骼')
            return {'CANCELLED'}
        if not vg:
            self.report({'ERROR'}, '请在顶点组中选中一个组')
            return {'CANCELLED'}

        old_name = vg.name
        vg.name = bone.name

        # Auto-parent mesh to armature if not already parented
        self._auto_parent(obj, arm, context)

        self.report({'INFO'}, f'"{old_name}" → "{bone.name}"')
        return {'FINISHED'}

    def _auto_parent(self, obj, arm, context):
        """Auto-parent mesh to armature with Armature modifier."""
        # Check if already has armature modifier
        for mod in obj.modifiers:
            if mod.type == 'ARMATURE':
                return
        # Add armature modifier
        mod = obj.modifiers.new(name='Armature', type='ARMATURE')
        mod.object = arm
        # Set parent
        obj.parent = arm
        obj.matrix_parent_inverse = arm.matrix_world.inverted()
        print(f"  [Migoto] Auto-parented {obj.name} to {arm.name}")


class MIGOTO_OT_auto_bind_by_position(bpy.types.Operator):
    """根据位置自动匹配骨骼和顶点组 / Auto-bind bones to vertex groups by position"""
    bl_idname = "migoto.auto_bind_by_position"
    bl_label = "自动匹配 / Auto Match"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import mathutils

        obj = context.active_object
        if not obj or obj.type != 'MESH':
            self.report({'ERROR'}, '请先选中网格对象')
            return {'CANCELLED'}

        arm = None
        for o in context.selected_objects:
            if o.type == 'ARMATURE':
                arm = o
                break
        if not arm:
            self.report({'ERROR'}, '请同时选中一个骨架')
            return {'CANCELLED'}

        mesh = obj.data

        # Calculate vertex group centers in world space
        vg_centers = {}
        vg_weights = {}
        mesh_world = obj.matrix_world
        for vi, vert in enumerate(mesh.vertices):
            for g in vert.groups:
                if g.weight > 0.01:
                    vg_idx = g.group
                    if vg_idx not in vg_centers:
                        vg_centers[vg_idx] = [0.0, 0.0, 0.0]
                        vg_weights[vg_idx] = 0.0
                    co = mesh_world @ vert.co
                    vg_centers[vg_idx][0] += co.x * g.weight
                    vg_centers[vg_idx][1] += co.y * g.weight
                    vg_centers[vg_idx][2] += co.z * g.weight
                    vg_weights[vg_idx] += g.weight

        vg_vectors = {}
        for vg_idx, pos in vg_centers.items():
            tw = vg_weights.get(vg_idx, 0)
            if tw > 0:
                vg_vectors[vg_idx] = mathutils.Vector((pos[0]/tw, pos[1]/tw, pos[2]/tw))

        # Get bone centers in world space, so matching works even when the
        # mesh and armature objects have different transforms.
        skipped = _skipped_bone_names(arm)
        bones = [b for b in arm.data.bones if b.name not in skipped]
        if skipped:
            print(f"  [Migoto] Auto Match: skipped {len(skipped)} masked bone(s)")
        bone_vectors = {}
        arm_world = arm.matrix_world
        for bone in bones:
            center = arm_world @ ((bone.head_local + bone.tail_local) / 2)
            bone_vectors[bone.name] = center

        # Match each vertex group to nearest bone
        matched = 0
        used_bones = set()
        for vg_idx, vg_vec in vg_vectors.items():
            vg = obj.vertex_groups[vg_idx]
            best_bone = None
            best_dist = float('inf')
            for bone_name, bone_vec in bone_vectors.items():
                if bone_name in used_bones:
                    continue
                dist = (vg_vec - bone_vec).length
                if dist < best_dist:
                    best_dist = dist
                    best_bone = bone_name
            if best_bone and best_dist < 0.5:  # Max 50cm distance
                old_name = vg.name
                vg.name = best_bone
                used_bones.add(best_bone)
                matched += 1
                print(f"  [Migoto] {old_name} -> {best_bone} (dist={best_dist:.4f})")

        # Auto-parent mesh to armature if not already parented
        has_armature = any(mod.type == 'ARMATURE' for mod in obj.modifiers)
        if not has_armature and matched > 0:
            mod = obj.modifiers.new(name='Armature', type='ARMATURE')
            mod.object = arm
            obj.parent = arm
            obj.matrix_parent_inverse = arm.matrix_world.inverted()
            print(f"  [Migoto] Auto-parented {obj.name} to {arm.name}")

        self.report({'INFO'}, f'匹配 {matched} 个顶点组到骨骼')
        return {'FINISHED'}


def _mmd_model_meshes_for_armature(arm):
    """Meshes that belong to the same MMD model/root as the armature."""
    root = arm
    while root is not None and getattr(root, 'mmd_type', '') != 'ROOT':
        root = root.parent
    meshes = []
    if root is not None:
        for obj in [root] + list(root.children_recursive):
            if obj.type == 'MESH' and getattr(obj, 'mmd_type', 'NONE') in ('', 'NONE'):
                meshes.append(obj)
        return meshes
    # Fallback for non-MMD-parented armatures: meshes driven by this armature.
    for obj in bpy.data.objects:
        if obj.type != 'MESH' or getattr(obj, 'mmd_type', 'NONE') not in ('', 'NONE'):
            continue
        if obj.parent == arm or any(m.type == 'ARMATURE' and m.object == arm for m in obj.modifiers):
            meshes.append(obj)
    return meshes


class MIGOTO_OT_import_pmx_skeleton(bpy.types.Operator):
    """从MMD tools导入的模型中提取骨架(先用MMD tools导入PMX,再点此按钮) / Extract skeleton from MMD-imported model"""
    bl_idname = "migoto.import_pmx_skeleton"
    bl_label = "提取MMD骨架 / Extract MMD Skeleton"
    bl_options = {'REGISTER', 'UNDO'}

    keep_items: bpy.props.CollectionProperty(type=MIGOTO_PG_keep_mesh_item)
    armature_name: bpy.props.StringProperty(default='')

    def _pick_armature(self, context):
        arm = bpy.data.objects.get(self.armature_name) if self.armature_name else None
        if arm is not None and arm.type == 'ARMATURE':
            return arm
        if context.active_object and context.active_object.type == 'ARMATURE':
            return context.active_object
        for obj in context.selected_objects:
            if obj.type == 'ARMATURE':
                return obj
        armatures = [obj for obj in bpy.data.objects if obj.type == 'ARMATURE']
        return armatures[-1] if armatures else None

    def _fill_keep_items(self, context, arm):
        global _keep_popup_busy
        _keep_popup_busy = True
        try:
            self.keep_items.clear()
            mod_mesh_names = set()
            for coll in bpy.data.collections:
                if 'migoto_ini_dir' in coll:
                    for obj in coll.objects:
                        if obj.type == 'MESH':
                            mod_mesh_names.add(obj.name)
            for obj in _mmd_model_meshes_for_armature(arm):
                if obj.name in mod_mesh_names:
                    continue
                n_shapes = 0
                if obj.data.shape_keys:
                    n_shapes = max(0, len(obj.data.shape_keys.key_blocks) - 1)
                item = self.keep_items.add()
                item.name = obj.name
                item.shape_keys = n_shapes
                item.keep = False
        finally:
            _keep_popup_busy = False

    def invoke(self, context, event):
        global _extract_dialog_op
        arm = self._pick_armature(context)
        if arm is None:
            self.report({'ERROR'}, '场景中没有骨架,请先用MMD tools导入PMX')
            return {'CANCELLED'}
        self.armature_name = arm.name
        _extract_dialog_op = self
        self._fill_keep_items(context, arm)
        return context.window_manager.invoke_props_dialog(self, width=480)

    def draw(self, context):
        layout = self.layout
        layout.label(text='点击网格名称可在 3D 视图高亮；勾选「保留」的网格不会被删除:', icon='MESH_DATA')
        if not self.keep_items:
            layout.label(text='该骨架的 MMD 模型里没有可选择的网格', icon='INFO')
            return
        col = layout.column(align=True)
        for item in self.keep_items:
            row = col.row(align=True)
            text = item.name
            if item.shape_keys:
                text += f'  [形态键 {item.shape_keys}]'
            row.prop(item, 'preview', text=text, toggle=True)
            row.prop(item, 'keep', text='保留', toggle=True)
        layout.label(text='默认都不保留；需要保留请勾选右侧「保留」', icon='INFO')

    def execute(self, context):
        global _extract_dialog_op
        arm = self._pick_armature(context)
        if arm is None:
            self.report({'ERROR'}, '场景中没有骨架,请先用MMD tools导入PMX')
            return {'CANCELLED'}

        if not self.keep_items:
            self._fill_keep_items(context, arm)
        keep_names = {it.name for it in self.keep_items if it.keep}

        # Collect MOD mesh names (from migoto collections) - don't delete these
        mod_mesh_names = set()
        for coll in bpy.data.collections:
            if 'migoto_ini_dir' in coll:
                for obj in coll.objects:
                    if obj.type == 'MESH':
                        mod_mesh_names.add(obj.name)

        # Only touch meshes of the MMD model that owns the selected armature.
        # Unchecked meshes are deleted; physics objects (mmd_type != NONE) are
        # not part of this list and stay untouched.
        deleted = 0
        kept = 0
        for obj in list(_mmd_model_meshes_for_armature(arm)):
            if obj.name in mod_mesh_names:
                continue
            if obj.name in keep_names:
                kept += 1
                continue
            bpy.data.objects.remove(obj, do_unlink=True)
            deleted += 1

        # Select the armature
        bpy.ops.object.select_all(action='DESELECT')
        arm.select_set(True)
        context.view_layer.objects.active = arm
        _extract_dialog_op = None

        self.report({'INFO'}, f'提取骨架: {arm.name},删除 {deleted} 个MMD网格,保留勾选 {kept} 个')
        return {'FINISHED'}

        def read_str(off, enc):
            l = struct.unpack_from('<I', data, off)[0]
            return data[off+4:off+4+l].decode('utf-16-le' if enc == 0 else 'utf-8', errors='ignore'), off + 4 + l

        def read_int(off, sz):
            if sz == 1: return data[off], off + 1
            elif sz == 2: return struct.unpack_from('<h', data, off)[0], off + 2
            elif sz == 4: return struct.unpack_from('<i', data, off)[0], off + 4
            return 0, off

        off = 9
        gcount = data[8]
        g = [data[off + i] for i in range(min(gcount, 8))]
        off += gcount

        enc = g[0]
        extra_uv = g[1] if len(g) > 1 else 0
        vidx = g[2] if len(g) > 2 else 2
        tidx = g[3] if len(g) > 3 else 2
        midx = g[4] if len(g) > 4 else 2
        bidx = g[5] if len(g) > 5 else 2
        vbase = 32 + extra_uv * 16

        # Skip header text
        for _ in range(4): _, off = read_str(off, enc)

        # Skip vertices
        vc = struct.unpack_from('<I', data, off)[0]; off += 4
        for _ in range(vc):
            off += vbase
            wt = data[off]; off += 1
            if wt == 0: off += bidx
            elif wt == 1: off += bidx*2 + 4
            elif wt == 2: off += bidx*4 + 4
            elif wt == 3: off += bidx*2 + 40
            elif wt == 4: off += bidx*4 + 4

        # Skip faces
        fc = struct.unpack_from('<I', data, off)[0]; off += 4
        off += fc * vidx

        # Skip textures
        tc = struct.unpack_from('<I', data, off)[0]; off += 4
        for _ in range(tc):
            l = struct.unpack_from('<I', data, off)[0]; off += 4 + l

        # Skip materials
        mc = struct.unpack_from('<I', data, off)[0]; off += 4
        for _ in range(mc):
            for _ in range(2): _, off = read_str(off, enc)
            off += 16 + 12 + 4 + 1 + 16 + 4  # diffuse+specular+ambient+flag+edge+edgesize
            off += tidx + tidx + midx  # tex + sphtex + toon
            _, off = read_str(off, enc)  # comment
            off += 4  # index count

        # Parse bones
        bc = struct.unpack_from('<I', data, off)[0]; off += 4
        bones = []
        for _ in range(bc):
            name_jp, off = read_str(off, enc)
            name_en, off = read_str(off, enc)
            x, y, z = struct.unpack_from('<3f', data, off); off += 12
            parent, off = read_int(off, 2)
            off += 4  # layer
            flags = struct.unpack_from('<H', data, off)[0]; off += 2
            off += bidx if (flags & 1) else 12
            if flags & 8: off += bidx + 4
            if flags & 16: off += 12
            if flags & 32: off += 24
            if flags & 64: off += vidx
            if flags & 512:
                off += bidx + 6
                ikc = struct.unpack_from('<I', data, off)[0]; off += 4
                for _ in range(ikc):
                    off += bidx
                    if data[offset] if False else data[off]: off += 25
                    else: off += 1
            bones.append({'name': name_jp or name_en, 'position': (x, y, z), 'parent': parent})
        return bones


class MIGOTO_OT_select_bone(bpy.types.Operator):
    """选中骨骼并聚焦 / Select bone and focus"""
    bl_idname = "migoto.select_bone"
    bl_label = "Select Bone"
    bl_options = {'REGISTER'}

    bone_name: bpy.props.StringProperty()
    armature_name: bpy.props.StringProperty()

    def execute(self, context):
        arm = bpy.data.objects.get(self.armature_name)
        if not arm or arm.type != 'ARMATURE':
            arm = _active_armature(context)
        if not arm or arm.type != 'ARMATURE':
            return {'CANCELLED'}
        context.view_layer.objects.active = arm
        arm.select_set(True)
        bpy.ops.object.mode_set(mode='POSE')
        bpy.ops.pose.select_all(action='DESELECT')
        if self.bone_name in arm.pose.bones:
            _select_bone_in_view(context, self.bone_name)
            for area in context.screen.areas:
                if area.type == 'VIEW_3D':
                    override = context.copy()
                    override['area'] = area
                    override['region'] = area.regions[-1]
                    try:
                        with context.temp_override(**override):
                            bpy.ops.view3d.view_selected(use_all_regions=False)
                    except Exception:
                        pass
                    break
        return {'FINISHED'}


class MIGOTO_OT_delete_bone(bpy.types.Operator):
    """删除骨骼 / Delete bone"""
    bl_idname = "migoto.delete_bone"
    bl_label = "Delete Bone"
    bl_options = {'REGISTER', 'UNDO'}

    bone_name: bpy.props.StringProperty()
    armature_name: bpy.props.StringProperty()

    def execute(self, context):
        arm = bpy.data.objects.get(self.armature_name) if self.armature_name else None
        if not arm or arm.type != 'ARMATURE':
            arm = _active_armature(context)
        if not arm or arm.type != 'ARMATURE':
            self.report({'ERROR'}, '找不到骨架')
            return {'CANCELLED'}
        r = _delete_bones_with_physics(context, arm, {self.bone_name})
        if r['bones'] == 0:
            self.report({'WARNING'}, f'骨骼不存在: {self.bone_name}')
            return {'CANCELLED'}
        try:
            context.view_layer.objects.active = arm
            arm.select_set(True)
            bpy.ops.migoto.refresh_bones()
        except Exception:
            pass
        self.report({'INFO'}, f"已删除骨骼: {self.bone_name}；刚体 {r['rigid']}，"
                              f"关节 {r['joints']}，同名顶点组 {r['vertex_groups']}")
        return {'FINISHED'}


def _delete_bones_with_physics(context, arm, bone_names):
    """Delete bones plus their MMD rigid bodies, joints and mesh vertex groups."""
    to_delete = {n for n in bone_names if n in arm.data.bones}
    result = {'bones': 0, 'rigid': 0, 'joints': 0, 'vertex_groups': 0}
    if not to_delete:
        return result

    bodies = []
    for obj in list(bpy.data.objects):
        if getattr(obj, 'mmd_type', '') != 'RIGID_BODY':
            continue
        try:
            bname = obj.mmd_rigid.bone
        except Exception:
            bname = ''
        if bname in to_delete:
            bodies.append(obj)
    body_names = {obj.name for obj in bodies}

    joints = []
    for obj in list(bpy.data.objects):
        if getattr(obj, 'mmd_type', '') != 'JOINT':
            continue
        try:
            c = obj.rigid_body_constraint
            if c is not None and (
                    (c.object1 is not None and c.object1.name in body_names) or
                    (c.object2 is not None and c.object2.name in body_names)):
                joints.append(obj)
        except Exception:
            pass

    try:
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
    except Exception:
        pass
    view_layer = context.view_layer
    try:
        view_layer.objects.active = arm
        if arm.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        arm.hide_set(False)
        arm.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
        for name in list(to_delete):
            eb = arm.data.edit_bones.get(name)
            if eb is not None:
                arm.data.edit_bones.remove(eb)
                result['bones'] += 1
        bpy.ops.object.mode_set(mode='OBJECT')
    except Exception:
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            pass

    for obj in joints + bodies:
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
        except Exception:
            pass
    result['joints'] = len(joints)
    result['rigid'] = len(bodies)

    for obj in list(bpy.data.objects):
        if obj.type != 'MESH':
            continue
        linked = (obj.parent == arm or any(
            m.type == 'ARMATURE' and m.object == arm for m in obj.modifiers))
        if not linked:
            continue
        for name in list(to_delete):
            vg = obj.vertex_groups.get(name)
            if vg is not None:
                obj.vertex_groups.remove(vg)
                result['vertex_groups'] += 1
    return result


class MIGOTO_OT_refresh_bones(bpy.types.Operator):
    """刷新骨骼列表 / Refresh bone list"""
    bl_idname = "migoto.refresh_bones"
    bl_label = "刷新骨骼列表 / Refresh Bones"
    bl_options = {'REGISTER'}

    def execute(self, context):
        global _bone_sync_busy
        prev_busy = _bone_sync_busy
        _bone_sync_busy = True
        try:
            return self._refresh(context)
        finally:
            _bone_sync_busy = prev_busy

    def _refresh(self, context):
        arm = None
        if context.active_object and context.active_object.type == 'ARMATURE':
            arm = context.active_object
        else:
            for o in context.selected_objects:
                if o.type == 'ARMATURE':
                    arm = o
                    break
        if not arm:
            self.report({'ERROR'}, '请选中一个骨架')
            return {'CANCELLED'}

        scene = context.scene
        search_text = scene.migoto_bone_search.lower().strip()
        skipped = _skipped_bone_names(arm)
        scene.migoto_bones.clear()
        scene.migoto_other_bones.clear()
        mmd_count = 0
        other_count = 0
        for bone in arm.data.bones:
            if search_text and search_text not in bone.name.lower():
                continue
            if is_mmd_bone(bone.name):
                item = scene.migoto_bones.add()
                item.name = bone.name
                item.is_mmd = True
                item.skip = bone.name in skipped
                mmd_count += 1
            else:
                item = scene.migoto_other_bones.add()
                item.name = bone.name
                item.is_mmd = False
                item.skip = bone.name in skipped
                other_count += 1

        # Keep the active indices valid after the lists were rebuilt.
        if scene.migoto_bone_index >= len(scene.migoto_bones):
            scene.migoto_bone_index = max(0, len(scene.migoto_bones) - 1)
        if scene.migoto_other_bone_index >= len(scene.migoto_other_bones):
            scene.migoto_other_bone_index = max(0, len(scene.migoto_other_bones) - 1)

        self.report({'INFO'}, f'MMD: {mmd_count}, 其他: {other_count}')
        return {'FINISHED'}


class MIGOTO_OT_toggle_bone_skip(bpy.types.Operator):
    """屏蔽/取消屏蔽骨骼；自动匹配会跳过被屏蔽的骨骼 / Toggle whether auto-match skips this bone"""
    bl_idname = "migoto.toggle_bone_skip"
    bl_label = "屏蔽骨骼 / Toggle Bone Skip"
    bl_options = {'REGISTER', 'UNDO'}

    bone_name: bpy.props.StringProperty()
    armature_name: bpy.props.StringProperty()

    def execute(self, context):
        arm = bpy.data.objects.get(self.armature_name) if self.armature_name else None
        if not arm or arm.type != 'ARMATURE':
            arm = _active_armature(context)
        if not arm:
            self.report({'ERROR'}, '找不到骨架')
            return {'CANCELLED'}
        item = None
        for coll in (context.scene.migoto_bones, context.scene.migoto_other_bones):
            for it in coll:
                if it.name == self.bone_name:
                    item = it
                    break
            if item is not None:
                break
        if item is None:
            self.report({'ERROR'}, f'骨骼不在列表中: {self.bone_name}')
            return {'CANCELLED'}
        skipped = _skipped_bone_names(arm)
        if item.skip:
            item.skip = False
            skipped.discard(self.bone_name)
            self.report({'INFO'}, f'取消屏蔽: {self.bone_name}')
        else:
            item.skip = True
            skipped.add(self.bone_name)
            self.report({'INFO'}, f'已屏蔽: {self.bone_name}')
        _save_skipped_bones(arm, skipped)
        return {'FINISHED'}


class MIGOTO_OT_auto_mask_helper_bones(bpy.types.Operator):
    """自动屏蔽运动辅助骨骼（非 Deform / IK / 中心控制骨） / Auto-mask helper bones"""
    bl_idname = "migoto.auto_mask_helper_bones"
    bl_label = "自动屏蔽辅助骨骼 / Auto Mask Helpers"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        arm = _active_armature(context)
        if not arm or arm.type != 'ARMATURE':
            self.report({'ERROR'}, '找不到骨架')
            return {'CANCELLED'}
        scene = context.scene
        skipped = _skipped_bone_names(arm)
        defaults = _compute_default_skipped_bones(arm)
        added = defaults - skipped
        skipped |= defaults
        _save_skipped_bones(arm, skipped)
        for coll in (scene.migoto_bones, scene.migoto_other_bones):
            for item in coll:
                if item.name in defaults:
                    item.skip = True
        self.report({'INFO'}, f'已屏蔽 {len(skipped)} 根骨骼（新增 {len(added)}）')
        return {'FINISHED'}


class MIGOTO_OT_delete_all_non_mmd(bpy.types.Operator):
    """删除所有非MMD骨骼 / Delete all non-MMD bones"""
    bl_idname = "migoto.delete_all_non_mmd"
    bl_label = "删除非MMD骨骼 / Delete Non-MMD Bones"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        arm = context.active_object
        if not arm or arm.type != 'ARMATURE':
            for o in context.selected_objects:
                if o.type == 'ARMATURE':
                    arm = o
                    break
        if not arm:
            self.report({'ERROR'}, '请选中一个骨架')
            return {'CANCELLED'}

        names = [bone.name for bone in arm.data.bones if not is_mmd_bone(bone.name)]
        if not names:
            self.report({'INFO'}, '没有可删除的非MMD骨骼')
            return {'CANCELLED'}
        r = _delete_bones_with_physics(context, arm, names)
        try:
            context.view_layer.objects.active = arm
            arm.select_set(True)
            bpy.ops.migoto.refresh_bones()
        except Exception:
            pass
        self.report({'INFO'}, f"删除 {r['bones']} 个非MMD骨骼，"
                              f"刚体 {r['rigid']}，关节 {r['joints']}，顶点组 {r['vertex_groups']}")
        return {'FINISHED'}


# MMD standard bone names (from PMX/PMX spec + bone group rules)
# Includes Japanese, standard English, and common alternative English names
MMD_BONE_NAMES = {
    # --- Root / センター group ---
    '全ての親', 'mother',
    'グルーブ', 'groove',
    'センター', 'center',
    '腰', 'waist',
    # --- Upper Body / 体(上) group (includes head & neck) ---
    '上半身', 'upper body', 'UpperBody',
    '上半身2', 'upper body2', 'UpperBody2',
    '胸', 'chest', 'Chest',
    '首', 'neck', 'Neck',
    '頭', 'head', 'Head',
    # --- Lower Body / 体(下) group ---
    '下半身', 'lower body', 'LowerBody',
    # --- Arms / 腕 group ---
    '左肩', 'shoulder L', 'LeftShoulder', 'Shoulder.L',
    '右肩', 'shoulder R', 'RightShoulder', 'Shoulder.R',
    '左腕', 'arm L', 'LeftArm', 'Arm.L', '腕.L',
    '右腕', 'arm R', 'RightArm', 'Arm.R', '腕.R',
    '左ひじ', 'elbow L', 'LeftElbow', 'Elbow.L', 'ひじ.L',
    '右ひじ', 'elbow R', 'RightElbow', 'Elbow.R', 'ひじ.R',
    '左手首', 'wrist L', 'LeftWrist', 'Wrist.L', '手首.L',
    '右手首', 'wrist R', 'RightWrist', 'Wrist.R', '手首.R',
    # --- Fingers / 指 group (with numbered variants) ---
    '左親指', 'thumb L', 'LeftThumb', 'Thumb.L', '親指.L',
    '左親指1', 'thumb1L', 'LeftThumb1', 'Thumb1.L', '親指1.L',
    '左親指2', 'thumb2L', 'LeftThumb2', 'Thumb2.L', '親指2.L',
    '右親指', 'thumb R', 'RightThumb', 'Thumb.R', '親指.R',
    '右親指1', 'thumb1R', 'RightThumb1', 'Thumb1.R', '親指1.R',
    '右親指2', 'thumb2R', 'RightThumb2', 'Thumb2.R', '親指2.R',
    '左人指', 'fore L', 'LeftIndex', 'Index.L', '人指.L',
    '左人指1', 'fore1L', 'LeftIndex1', 'Index1.L', '人指1.L',
    '左人指2', 'fore2L', 'LeftIndex2', 'Index2.L', '人指2.L',
    '左人指3', 'fore3L', 'LeftIndex3', 'Index3.L', '人指3.L',
    '右人指', 'fore R', 'RightIndex', 'Index.R', '人指.R',
    '右人指1', 'fore1R', 'RightIndex1', 'Index1.R', '人指1.R',
    '右人指2', 'fore2R', 'RightIndex2', 'Index2.R', '人指2.R',
    '右人指3', 'fore3R', 'RightIndex3', 'Index3.R', '人指3.R',
    '左中指', 'middle L', 'LeftMiddle', 'Middle.L', '中指.L',
    '左中指1', 'middle1L', 'LeftMiddle1', 'Middle1.L', '中指1.L',
    '左中指2', 'middle2L', 'LeftMiddle2', 'Middle2.L', '中指2.L',
    '左中指3', 'middle3L', 'LeftMiddle3', 'Middle3.L', '中指3.L',
    '右中指', 'middle R', 'RightMiddle', 'Middle.R', '中指.R',
    '右中指1', 'middle1R', 'RightMiddle1', 'Middle1.R', '中指1.R',
    '右中指2', 'middle2R', 'RightMiddle2', 'Middle2.R', '中指2.R',
    '右中指3', 'middle3R', 'RightMiddle3', 'Middle3.R', '中指3.R',
    '左薬指', 'third L', 'LeftRing', 'Ring.L', '薬指.L',
    '左薬指1', 'third1L', 'LeftRing1', 'Ring1.L', '薬指1.L',
    '左薬指2', 'third2L', 'LeftRing2', 'Ring2.L', '薬指2.L',
    '左薬指3', 'third3L', 'LeftRing3', 'Ring3.L', '薬指3.L',
    '右薬指', 'third R', 'RightRing', 'Ring.R', '薬指.R',
    '右薬指1', 'third1R', 'RightRing1', 'Ring1.R', '薬指1.R',
    '右薬指2', 'third2R', 'RightRing2', 'Ring2.R', '薬指2.R',
    '右薬指3', 'third3R', 'RightRing3', 'Ring3.R', '薬指3.R',
    '左小指', 'little L', 'LeftPinky', 'Little.L', '小指.L',
    '左小指1', 'little1L', 'LeftPinky1', 'Little1.L', '小指1.L',
    '左小指2', 'little2L', 'LeftPinky2', 'Little2.L', '小指2.L',
    '左小指3', 'little3L', 'LeftPinky3', 'Little3.L', '小指3.L',
    '右小指', 'little R', 'RightPinky', 'Little.R', '小指.R',
    '右小指1', 'little1R', 'RightPinky1', 'Little1.R', '小指1.R',
    '右小指2', 'little2R', 'RightPinky2', 'Little2.R', '小指2.R',
    '右小指3', 'little3R', 'RightPinky3', 'Little3.R', '小指3.R',
    # --- Legs / 足 group ---
    '左足', 'leg L', 'LeftLeg', 'Leg.L', '足.L',
    '右足', 'leg R', 'RightLeg', 'Leg.R', '足.R',
    '左ひざ', 'knee L', 'LeftKnee', 'Knee.L', 'ひざ.L',
    '右ひざ', 'knee R', 'RightKnee', 'Knee.R', 'ひざ.R',
    '左足首', 'ankle L', 'LeftAnkle', 'Ankle.L', '足首.L',
    '右足首', 'ankle R', 'RightAnkle', 'Ankle.R', '足首.R',
    '左つま先', 'toe L', 'LeftToe', 'Toe.L', 'つま先.L',
    '右つま先', 'toe R', 'RightToe', 'Toe.R', 'つま先.R',
    # --- IK Bones / IK group ---
    '左足IK', 'leg IK L', 'LeftFootIK', 'LegIK.L', '足IK.L',
    '右足IK', 'leg IK R', 'RightFootIK', 'LegIK.R', '足IK.R',
    '左つま先IK', 'toe IK L', 'LeftToeIK', 'ToeIK.L', 'つま先IK.L',
    '右つま先IK', 'toe IK R', 'RightToeIK', 'ToeIK.R', 'つま先IK.R',
    # --- Eyes / その他 group ---
    '左目', 'eye L', 'LeftEye', 'Eye.L', '目.L',
    '右目', 'eye R', 'RightEye', 'Eye.R', '目.R',
    '両目', 'eyes', 'BothEyes', 'Eyes',
    # --- Teeth & Tongue ---
    '歯', 'teeth', '舌', 'tongue',
}

# MMD bone name prefixes for prefix-based matching
# Used to match numbered variants (e.g., 左親指1 matches 左親指)
MMD_BONE_PREFIXES = {
    # Japanese prefixes (bare names without 左/右)
    '全ての親', 'グルーブ', 'センター', '腰',
    '上半身', '下半身', '首', '頭', '胸',
    '肩', '腕', 'ひじ', '手首',
    '親指', '人指', '中指', '薬指', '小指',
    '足', 'ひざ', '足首', 'つま先',
    '足IK', 'つま先IK', '目', '歯', '舌',
    # Japanese prefixes (with 左/右)
    '左肩', '右肩', '左腕', '右腕', '左ひじ', '右ひじ', '左手首', '右手首',
    '左親指', '右親指', '左人指', '右人指', '左中指', '右中指',
    '左薬指', '右薬指', '左小指', '右小指',
    '左足', '右足', '左ひざ', '右ひざ', '左足首', '右足首', '左つま先', '右つま先',
    '左足IK', '右足IK', '左つま先IK', '右つま先IK',
    '左目', '右目', '両目',
    # English prefixes
    'mother', 'groove', 'center', 'waist',
    'upper body', 'lower body', 'neck', 'head', 'chest',
    'shoulder L', 'shoulder R', 'arm L', 'arm R',
    'elbow L', 'elbow R', 'wrist L', 'wrist R',
    'thumb', 'fore', 'middle', 'third', 'little',
    'leg L', 'leg R', 'knee L', 'knee R',
    'ankle L', 'ankle R', 'toe L', 'toe R',
    'leg IK L', 'leg IK R', 'toe IK L', 'toe IK R',
    'eye L', 'eye R', 'eyes', 'teeth', 'tongue',
    # CamelCase alternatives
    'UpperBody', 'LowerBody',
    'Shoulder', 'LeftShoulder', 'RightShoulder',
    'Arm', 'LeftArm', 'RightArm',
    'Elbow', 'LeftElbow', 'RightElbow',
    'Wrist', 'LeftWrist', 'RightWrist',
    'Thumb', 'LeftThumb', 'RightThumb',
    'Index', 'LeftIndex', 'RightIndex',
    'Middle', 'LeftMiddle', 'RightMiddle',
    'Ring', 'LeftRing', 'RightRing',
    'Pinky', 'LeftPinky', 'RightPinky',
    'Leg', 'LeftLeg', 'RightLeg',
    'Knee', 'LeftKnee', 'RightKnee',
    'Ankle', 'LeftAnkle', 'RightAnkle',
    'Toe', 'LeftToe', 'RightToe',
    'FootIK', 'LeftFootIK', 'RightFootIK',
    'ToeIK', 'LeftToeIK', 'RightToeIK',
    'Eye', 'LeftEye', 'RightEye', 'BothEyes',
    # MMDtools .L/.R suffix format (English)
    'Shoulder.L', 'Shoulder.R', 'Arm.L', 'Arm.R',
    'Elbow.L', 'Elbow.R', 'Wrist.L', 'Wrist.R',
    'Thumb.L', 'Thumb.R', 'Index.L', 'Index.R',
    'Middle.L', 'Middle.R', 'Ring.L', 'Ring.R',
    'Little.L', 'Little.R',
    'Leg.L', 'Leg.R', 'Knee.L', 'Knee.R',
    'Ankle.L', 'Ankle.R', 'Toe.L', 'Toe.R',
    'LegIK.L', 'LegIK.R', 'ToeIK.L', 'ToeIK.R',
    'Eye.L', 'Eye.R', 'Eyes',
    # MMDtools .L/.R suffix format (Japanese)
    '腕.L', '腕.R', 'ひじ.L', 'ひじ.R', '手首.L', '手首.R',
    '親指.L', '親指.R', '人指.L', '人指.R', '中指.L', '中指.R',
    '薬指.L', '薬指.R', '小指.L', '小指.R',
    '足.L', '足.R', 'ひざ.L', 'ひざ.R', '足首.L', '足首.R',
    'つま先.L', 'つま先.R', '足IK.L', '足IK.R',
    'つま先IK.L', 'つま先IK.R', '目.L', '目.R',
}


def is_mmd_bone(name):
    """Check if a bone name is MMD standard.
    Handles exact match, prefix match (numbered variants),
    D/EX suffixes (physics/extension bones),
    and .L/.R suffixes (MMDtools rename)."""
    def _check(n):
        """Core check: exact + prefix match."""
        if n in MMD_BONE_NAMES:
            return True
        for prefix in MMD_BONE_PREFIXES:
            if n.startswith(prefix) and len(n) <= len(prefix) + 3:
                return True
        return False

    # 1. Direct check
    if _check(name):
        return True
    # 2. Strip D/EX suffix and check again
    #    Handles: 左腕D, 腕.L+D -> 腕D.L, ArmD.L, ArmEX.R, etc.
    for suffix in ('D', 'EX'):
        if name.endswith(suffix):
            if _check(name[:-len(suffix)]):
                return True
        for lr in ('.L', '.R'):
            if name.endswith(suffix + lr):
                if _check(name[:-(len(suffix) + len(lr))]):
                    return True
    return False


HELPER_BONE_NAMES = {
    '全ての親', 'グルーブ', 'センター', 'mother', 'groove', 'center',
}


def _compute_default_skipped_bones(arm):
    """Motion-helper bones that usually carry no vertex weights."""
    skipped = set()
    for bone in arm.data.bones:
        low = bone.name.lower()
        if (not bone.use_deform
                or low in HELPER_BONE_NAMES
                or 'ik' in low or 'ｉｋ' in low):
            skipped.add(bone.name)
    # IK target/control bones are helpers as well.
    for pbone in arm.pose.bones:
        for c in pbone.constraints:
            if c.type == 'IK' and c.subtarget:
                skipped.add(c.subtarget)
    return skipped


def _load_skipped_bones(arm):
    raw = arm.get('migoto_skipped_bones')
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return {str(n) for n in data}
    except Exception:
        pass
    return None


def _save_skipped_bones(arm, names):
    arm['migoto_skipped_bones'] = json.dumps(sorted(names), ensure_ascii=False)


def _skipped_bone_names(arm):
    names = _load_skipped_bones(arm)
    return set(names) if names is not None else set()


_bone_sync_busy = False


def _sync_bone_list_to_active():
    """Mirror the active bone into the bone-list indices.

    Runs from a timer rather than a draw callback: Blender 4.3 forbids writing
    ID properties such as scene.migoto_bone_index from draw().
    """
    global _bone_sync_busy
    if _bone_sync_busy:
        return
    try:
        context = bpy.context
        scene = context.scene
        if scene is None or not hasattr(scene, 'migoto_bones'):
            return
        arm = _active_armature(context)
        if arm is None:
            return
        bone = arm.data.bones.active
        if bone is None:
            return
        _bone_sync_busy = True
        for i, item in enumerate(scene.migoto_bones):
            if item.name == bone.name:
                if scene.migoto_bone_index != i:
                    scene.migoto_bone_index = i
                break
        else:
            for i, item in enumerate(scene.migoto_other_bones):
                if item.name == bone.name:
                    if scene.migoto_other_bone_index != i:
                        scene.migoto_other_bone_index = i
                    break
    except Exception:
        pass
    finally:
        _bone_sync_busy = False


def _bone_sync_timer():
    _sync_bone_list_to_active()
    return 0.3


def _select_bone_in_view(context, bone_name):
    """Make a bone the active/selected pose bone so it highlights in 3D."""
    if context is None:
        return
    arm = _active_armature(context)
    if arm is None:
        return
    bone = arm.data.bones.get(bone_name)
    if bone is None:
        return
    arm.data.bones.active = bone
    try:
        for pbone in arm.pose.bones:
            if hasattr(pbone, 'select'):
                pbone.select = False
            if hasattr(pbone.bone, 'select'):
                pbone.bone.select = False
        pbone = arm.pose.bones.get(bone_name)
        if pbone is not None:
            if hasattr(pbone, 'select'):
                pbone.select = True
            if hasattr(pbone.bone, 'select'):
                pbone.bone.select = True
    except Exception:
        pass


def _on_mmd_bone_index_update(self, context):
    if _bone_sync_busy:
        return
    try:
        i = self.migoto_bone_index
        if 0 <= i < len(self.migoto_bones):
            _select_bone_in_view(context, self.migoto_bones[i].name)
    except Exception:
        pass


def _on_other_bone_index_update(self, context):
    if _bone_sync_busy:
        return
    try:
        i = self.migoto_other_bone_index
        if 0 <= i < len(self.migoto_other_bones):
            _select_bone_in_view(context, self.migoto_other_bones[i].name)
    except Exception:
        pass


class MIGOTO_PT_bone_manager(bpy.types.Panel):
    """骨骼管理面板"""
    bl_label = "骨骼管理 / Bone Manager"
    bl_idname = "MIGOTO_PT_bone_manager"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 4

    def draw(self, context):
        layout = self.layout
        arm = None
        if context.active_object and context.active_object.type == 'ARMATURE':
            arm = context.active_object
        else:
            for o in context.selected_objects:
                if o.type == 'ARMATURE':
                    arm = o
                    break

        if not arm:
            layout.label(text='请选中一个骨架 / Select an armature', icon='INFO')
            return

        # Header: armature info
        layout.label(text=f'骨架: {arm.name} ({len(arm.data.bones)} 根骨骼)', icon='ARMATURE_DATA')

        # Action buttons
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator('migoto.refresh_bones', text='🔄 刷新骨骼列表', icon='FILE_REFRESH')
        row.operator('migoto.delete_all_non_mmd', text='🗑️ 删除非MMD', icon='TRASH')
        row.operator('migoto.import_pmx_skeleton', text='📥 提取MMD骨架', icon='ARMATURE_DATA')

        # Search filter + refresh
        search_row = layout.row(align=True)
        search_row.prop(context.scene, 'migoto_bone_search', text='', icon='VIEWZOOM')
        search_row.operator('migoto.refresh_bones', text='', icon='FILE_REFRESH')

        mask_row = layout.row(align=True)
        mask_row.operator('migoto.auto_mask_helper_bones',
                          text='自动屏蔽辅助骨骼 / Auto Mask Helpers', icon='HIDE_ON')
        layout.label(text='眼睛图标 = 屏蔽；自动匹配会跳过屏蔽骨骼', icon='INFO')

        mmd_bones = context.scene.migoto_bones
        other_bones = context.scene.migoto_other_bones

        mmd_skipped = sum(1 for b in mmd_bones if b.skip)
        other_skipped = sum(1 for b in other_bones if b.skip)

        # MMD bones section
        box = layout.box()
        box.label(text=f'MMD 标准骨骼 ({len(mmd_bones)} / 屏蔽 {mmd_skipped})', icon='CHECKBOX_HLT')
        if len(mmd_bones) > 0:
            box.template_list(
                'MIGOTO_UL_bone_list', 'migoto_mmd_bones',
                context.scene, 'migoto_bones',
                context.scene, 'migoto_bone_index',
                rows=min(len(mmd_bones), 10),
                maxrows=10,
            )
        else:
            box.label(text='无 / None', icon='INFO')

        # Other bones section
        box = layout.box()
        box.label(text=f'其他骨骼 ({len(other_bones)} / 屏蔽 {other_skipped}) - 可删除', icon='ERROR')
        if len(other_bones) > 0:
            box.template_list(
                'MIGOTO_UL_bone_list', 'migoto_other_bones',
                context.scene, 'migoto_other_bones',
                context.scene, 'migoto_other_bone_index',
                rows=min(len(other_bones), 10),
                maxrows=10,
            )
            box.label(text='删除骨骼时会自动删除对应刚体、关节和同名顶点组', icon='INFO')
        else:
            box.label(text='无 / None', icon='INFO')

class MIGOTO_PT_vertex_groups(bpy.types.Panel):
    """顶点组权重面板"""
    bl_label = "顶点组 / Vertex Groups"
    bl_idname = "MIGOTO_PT_vertex_groups"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 5

    @staticmethod
    def draw_binding_tools(layout, context):
        """骨骼/顶点组绑定工具（子面板，默认折叠）"""
        obj = context.active_object
        arm = _active_armature(context)
        mesh_obj = obj if (obj and obj.type == 'MESH') else next(
            (o for o in context.selected_objects if o.type == 'MESH'), None)
        if mesh_obj is None and arm is not None:
            linked = _meshes_for_binding(context, arm)
            if linked:
                mesh_obj = linked[0]
        if not mesh_obj:
            layout.label(text='请选中网格对象或骨架', icon='QUESTION')
            return

        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator('migoto.bind_bone_to_group', text='✏️ 手动绑定 / Manual Bind', icon='GREASEPENCIL')
        row = layout.row(align=True)
        row.scale_y = 1.2
        row.operator('migoto.auto_bind_by_position', text='🤖 自动匹配 / Auto Match', icon='MOD_VERTEX_WEIGHT')
        layout.separator()

        bone = arm.data.bones.active if arm else None
        # Weight Paint quick bind: active vertex group ↔ active bone
        loop_box = layout.box()
        loop_box.label(text='当前顶点组 ↔ 当前骨骼 / Active Group & Bone', icon='LINKED')
        active_vg = mesh_obj.vertex_groups.active
        if active_vg:
            loop_box.label(text=f'顶点组 / Group: {active_vg.name}', icon='GROUP_VERTEX')
        else:
            loop_box.label(text='先在下面列表选中一个顶点组', icon='INFO')
        if bone:
            loop_box.label(text=f'骨骼 / Bone: {bone.name}', icon='BONE_DATA')
        elif arm is not None and arm.mode != 'POSE':
            loop_box.label(text='骨架未在姿态模式：骨骼是描边且选不中', icon='INFO')
            loop_box.operator('migoto.prepare_pose_selection',
                              text='🦴 准备骨骼选择 / Prepare Bone Selection', icon='BONE_DATA')
        else:
            loop_box.label(text='切换骨骼：标题栏选「骨骼选择」(3)，Alt+LMB 或 Shift+Ctrl+LMB', icon='INFO')
        if active_vg and bone:
            row = loop_box.row(align=True)
            row.scale_y = 1.3
            row.operator('migoto.bind_active_group',
                         text='🔗 绑定当前顶点组到当前骨骼 / Bind Current Group', icon='LINKED')

        # Currently active bone (click a bone in the armature, then bind groups)
        box = layout.box()
        if bone:
            box.label(text=f'当前骨骼 / Active bone: {bone.name}', icon='BONE_DATA')
            bind_meshes = _meshes_for_binding(context, arm)
            if any(o.vertex_groups.get(bone.name) for o in bind_meshes):
                box.label(text=f'✓ 已绑定同名顶点组 / Bound: {bone.name}', icon='LINKED')
            else:
                box.label(text='尚未绑定同名顶点组 / Not bound yet', icon='INFO')
            row = box.row(align=True)
            row.scale_y = 1.2
            row.operator('migoto.find_group_candidates',
                         text='🔍 查找附近顶点组 / Find Nearby', icon='VIEWZOOM')
            row.operator('migoto.bind_nearest_group',
                         text='⚡ 绑定最近 / Bind Nearest', icon='LINKED')
            cands = context.scene.migoto_group_candidates
            if (len(cands) and context.scene.migoto_candidate_bone == bone.name
                    and context.scene.migoto_candidate_armature == arm.name):
                box.label(text='候选（平均距离越小越接近）:', icon='SORT_DESC')
                for c in cands:
                    crow = box.row(align=True)
                    crow.label(text=c.name, icon='GROUP_VERTEX')
                    crow.label(text=f'{c.score:.3f} / {c.vertices} 顶点')
                    op = crow.operator('migoto.bind_group_to_bone', text='绑定', icon='LINKED')
                    op.group_name = c.name
            else:
                box.label(text='点“查找附近顶点组”查看候选，再点“绑定”', icon='INFO')
        else:
            box.label(text='先在骨架里点选一根骨骼，再点顶点组右侧 🔗', icon='INFO')
            box.label(text='Pick a bone, then press 🔗 next to a vertex group', icon='BLANK1')

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        arm = _active_armature(context)
        # When the armature is the active object (typical when picking a bone)
        # still show the vertex groups of the selected mesh.
        mesh_obj = obj if (obj and obj.type == 'MESH') else next(
            (o for o in context.selected_objects if o.type == 'MESH'), None)
        if mesh_obj is None and arm is not None:
            linked = _meshes_for_binding(context, arm)
            if linked:
                mesh_obj = linked[0]

        # Show exit button if in weight paint mode
        if context.mode == 'PAINT_WEIGHT':
            row = layout.row()
            row.scale_y = 1.5
            row.operator('migoto.exit_weight_paint', text='退出权重绘制 / Exit Weight Paint', icon='X')
            layout.separator()

        # Show vertex group list only for mesh objects
        if not mesh_obj:
            if obj and obj.type == 'ARMATURE':
                layout.label(text='骨架已选中：展开下方「权重绑定工具」或选中网格', icon='ARMATURE_DATA')
            else:
                layout.label(text='请选中网格对象或骨架', icon='QUESTION')
            return

        if not mesh_obj.vertex_groups:
            layout.label(text='无顶点组 / No vertex groups')
            return

        # Unified vertex group list: scan, click-to-preview, merge, distance bind.
        st = context.scene.migoto_physics_state
        row = layout.row(align=True)
        row.operator('migoto.physics_scan_groups',
                     text='读取当前网格顶点组 / Scan', icon='FILE_REFRESH')
        if st.items:
            layout.template_list(
                'MIGOTO_UL_physics_weights', 'migoto_physics_weight_list',
                st, 'items', st, 'active_index',
                rows=min(max(len(st.items), 4), 10),
                maxrows=10,
            )
            n_sel = sum(1 for it in st.items if it.selected)
            layout.label(text=f'已选 / Selected: {n_sel} / {len(st.items)}', icon='INFO')
            layout.label(text='单选=原组可直接编辑；多选=临时叠加预览；再点取消', icon='INFO')
            row = layout.row(align=True)
            row.operator('migoto.physics_clear_preview',
                         text='清除预览 / Clear', icon='X')
            row = layout.row(align=True)
            row.enabled = n_sel >= 2
            row.operator('migoto.merge_selected_groups',
                         text=f'合并所选顶点组 / Merge Selected ({n_sel})', icon='LINKED')
            selected_bones = _physics_selected_bone_names(arm) if arm else []
            row = layout.row(align=True)
            row.scale_y = 1.2
            row.enabled = n_sel > 0 and len(selected_bones) > 0
            row.operator('migoto.physics_bind_weights_by_distance',
                         text='按距离绑定权重 / Bind by Distance', icon='MOD_VERTEX_WEIGHT')
            layout.label(text=f'已选骨骼 / Selected Bones: {len(selected_bones)}（在 3D 视图选中）',
                         icon='BONE_DATA')
        else:
            layout.label(text='先点「读取当前网格顶点组 / Scan」', icon='INFO')

        # Bulk operations
        layout.separator()
        row = layout.row(align=True)
        row.operator('object.vertex_group_remove_all', text='删除全部 / Remove All', icon='TRASH')


class MIGOTO_PT_vertex_groups_bind(bpy.types.Panel):
    """顶点组面板下的折叠绑定工具"""
    bl_label = "权重绑定工具 / Weight Binding Tools"
    bl_idname = "MIGOTO_PT_vertex_groups_bind"
    bl_parent_id = "MIGOTO_PT_vertex_groups"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 1

    def draw(self, context):
        MIGOTO_PT_vertex_groups.draw_binding_tools(self.layout, context)


class MIGOTO_PT_physics(bpy.types.Panel):
    """自动生成 MMD 头发/裙摆等物理骨骼与刚体"""
    bl_label = "物理骨骼 / Physics Rigging"
    bl_idname = "MIGOTO_PT_physics"
    bl_parent_id = "MIGOTO_PT_bone_manager"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = '3Dmigoto'
    bl_options = {'DEFAULT_CLOSED'}
    bl_order = 6

    def draw(self, context):
        self.draw_physics(self.layout, context)

    @staticmethod
    def draw_physics(layout, context):
        st = context.scene.migoto_physics_state
        mesh_obj = _physics_active_mesh(context)
        n_sel = sum(1 for it in st.items if it.selected)
        arm = (_armature_for_mesh(context, mesh_obj) if mesh_obj is not None
               else _active_armature(context))
        selected_bones = _physics_selected_bone_names(arm) if arm else []
        if mesh_obj is not None:
            layout.label(text=f'网格 / Mesh: {mesh_obj.name}', icon='MESH_DATA')
            layout.label(text=f'顶点组 / Vertex Groups: {len(mesh_obj.vertex_groups)}；已选 {n_sel}',
                         icon='GROUP_VERTEX')
            layout.label(text='顶点组列表 / 叠加预览 / 合并 / 按距离绑定 → 见「顶点组」面板', icon='INFO')
        else:
            layout.label(text='未选中网格；仍可手动生成骨链并为选中骨骼生成刚体', icon='INFO')

        mbox = layout.box()
        mbox.label(text='① 手动生成骨链 / Manual Bone Chain', icon='ARMATURE_DATA')
        if arm is not None:
            pname = _physics_active_bone_name(arm)
            if pname:
                mbox.label(text=f'父骨骼 / Parent: {pname}', icon='BONE_DATA')
            else:
                mbox.label(text='先在骨架中选中一个现有父骨骼', icon='INFO')
        else:
            mbox.label(text='未找到骨架：请先选中 MMD 骨架网格', icon='INFO')
        row = mbox.row(align=True)
        op = row.operator('migoto.physics_pick_point', text='🎯 拾取起点 / Pick Start')
        op.target = 'start'
        op = row.operator('migoto.physics_pick_point', text='🎯 拾取终点 / Pick End')
        op.target = 'end'
        mbox.prop(st, 'manual_start', text='起点 / Start')
        mbox.prop(st, 'manual_end', text='终点 / End')
        mbox.prop(st, 'manual_count', text='骨骼数量 / Count')
        row = mbox.row()
        row.scale_y = 1.2
        row.operator('migoto.physics_make_manual_chain',
                     text='生成相连等长骨链 / Create Chain', icon='ARMATURE_DATA')
        mbox.label(text='首骨以活动骨骼为父级；骨间不 Connected，可单独移动', icon='INFO')

        wbox = layout.box()
        wbox.label(text='② 为选中骨骼生成刚体 / Rigid Bodies', icon='LINKED')
        wbox.label(text=f'已选骨骼 / Selected Bones: {len(selected_bones)}', icon='BONE_DATA')
        row = wbox.row()
        row.scale_y = 1.2
        row.enabled = len(selected_bones) > 0
        row.operator('migoto.physics_generate_rigid_for_selected',
                     text='生成/更新选中骨骼刚体 / Generate or Update Rigid', icon='PHYSICS')
        wbox.label(text='只按骨骼几何；再次执行会把当前设置应用到已有刚体', icon='INFO')

        box = layout.box()
        box.label(text='生成设置 / Generate Settings', icon='SETTINGS')
        box.prop(st, 'batch_name', text='这批骨骼名称 / Name')
        box.prop(st, 'shape', text='刚体形状 / Shape')
        box.prop(st, 'stiffness', text='柔软度 / Softness')
        box.prop(st, 'collision_group', text='所属碰撞组 / Own Group (0-15 单选)')
        box.label(text='碰撞屏蔽组 / Ignore Collision Groups (多选 0-15)')
        for start in (0, 8):
            row = box.row(align=True)
            for i in range(start, start + 8):
                row.prop(st, 'collision_ignore_mask', index=i, text=str(i), toggle=True)
        box.label(text='所属组自动屏蔽；再勾选不碰撞的组。MMD 刚体只能属于 1 个组', icon='INFO')
        box.prop(st, 'mass', text='质量 / Mass')
        box.prop(st, 'friction', text='摩擦 / Friction')
        box.prop(st, 'bounce', text='弹力 / Bounce')
        box.prop(st, 'linear_damping', text='线性阻尼 / Linear Damping')
        box.prop(st, 'angular_damping', text='角阻尼 / Angular Damping')
        box.prop(st, 'gravity_z', text='全局重力 Z / Gravity Z')
        box.label(text='质量不会改变自由落体速度；下落快慢看重力与阻尼', icon='INFO')
        if st.linear_damping > 0.5 or st.angular_damping > 0.5:
            box.label(text='⚠ 当前阻尼很高，会明显变慢；可点“恢复推荐默认”', icon='ERROR')
        box.operator('migoto.physics_reset_defaults',
                     text='恢复推荐默认 / Reset Defaults', icon='LOOP_BACK')
        row = box.row()
        row.scale_y = 1.4
        row.operator('migoto.physics_generate',
                     text='生成物理骨骼 + 刚体 / Generate', icon='PHYSICS')
        box.label(text='会改名勾选的顶点组并迁移到新骨；按权重重叠自动连成链', icon='INFO')
        box.label(text='需要 MMD Tools 导入的骨架；可用 Ctrl+Z 撤销', icon='INFO')

        if st.last_report:
            layout.label(text=st.last_report, icon='INFO')


classes = (
    MIGOTO_PG_texture_item,
    MIGOTO_PG_texture_state,
    MIGOTO_PG_game_toggle,
    MIGOTO_PG_game_toggles,
    MIGOTO_PG_mesh_group_item,
    MIGOTO_PG_mesh_group,
    MIGOTO_PG_mesh_groups,
    MIGOTO_PG_bone_item,
    MIGOTO_PG_group_candidate,
    MIGOTO_PG_keep_mesh_item,
    MIGOTO_PG_physics_weight_item,
    MIGOTO_PG_physics_state,
    MIGOTO_UL_physics_weights,
    MIGOTO_UL_bone_list,
    MIGOTO_OT_load_textures,
    MIGOTO_OT_apply_texture,
    MIGOTO_OT_apply_texture_from_list,
    MIGOTO_OT_select_texture,
    MIGOTO_OT_add_group,
    MIGOTO_OT_remove_group,
    MIGOTO_OT_add_obj_to_group,
    MIGOTO_OT_remove_obj_from_group,
    MIGOTO_OT_toggle_obj_visibility,
    MIGOTO_OT_highlight_obj,
    MIGOTO_OT_show_all_in_group,
    MIGOTO_OT_hide_all_in_group,
    MIGOTO_OT_rename_group,
    MIGOTO_OT_select_group,
    MIGOTO_OT_auto_group,
    MIGOTO_OT_export_textures,
    MIGOTO_OT_clear_textures,
    MIGOTO_OT_toggle_mod_textures,
    MIGOTO_OT_select_mod_texture,
    MIGOTO_OT_apply_mod_texture,
    MIGOTO_UL_mesh_group_items,
    MIGOTO_UL_mesh_groups,
    MIGOTO_UL_texture_list,
    MIGOTO_PT_mesh_groups,
    MIGOTO_PT_panel,
    MIGOTO_PT_texture_manager,
    MIGOTO_OT_change_tex_slot,
    MIGOTO_OT_toggle_image_alpha,
    MIGOTO_OT_auto_fill_textures,
    MIGOTO_OT_toggle_game_var,
    MIGOTO_OT_reset_game_toggles,
    MIGOTO_OT_load_game_toggles,
    MIGOTO_OT_rename_vertex_group,
    MIGOTO_OT_merge_selected_groups,
    MIGOTO_OT_delete_weight_group,
    MIGOTO_OT_show_vertex_weight,
    MIGOTO_OT_prepare_pose_selection,
    MIGOTO_OT_exit_weight_paint,
    MIGOTO_OT_load_skeleton_file,
    MIGOTO_OT_bind_group_to_bone,
    MIGOTO_OT_find_group_candidates,
    MIGOTO_OT_bind_nearest_group,
    MIGOTO_OT_bind_active_group,
    MIGOTO_OT_bind_bone_to_group,
    MIGOTO_OT_auto_bind_by_position,
    MIGOTO_OT_import_pmx_skeleton,
    MIGOTO_OT_select_bone,
    MIGOTO_OT_refresh_bones,
    MIGOTO_OT_toggle_bone_skip,
    MIGOTO_OT_auto_mask_helper_bones,
    MIGOTO_OT_delete_bone,
    MIGOTO_OT_delete_all_non_mmd,
    MIGOTO_OT_physics_pick_point,
    MIGOTO_OT_physics_make_manual_chain,
    MIGOTO_OT_physics_bind_weights_by_distance,
    MIGOTO_OT_physics_generate_rigid_for_selected,
    MIGOTO_OT_physics_reset_defaults,
    MIGOTO_OT_physics_scan_groups,
    MIGOTO_OT_physics_toggle_weight,
    MIGOTO_OT_physics_preview_weights,
    MIGOTO_OT_physics_clear_preview,
    MIGOTO_OT_physics_generate,
    MIGOTO_PT_bone_manager,
    MIGOTO_PT_physics,
    MIGOTO_PT_game_toggles,
    MIGOTO_PT_vertex_groups,
    MIGOTO_PT_vertex_groups_bind,
    IMPORT_OT_3dmigoto,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_fn)
    bpy.types.Scene.migoto_mesh_groups = bpy.props.PointerProperty(type=MIGOTO_PG_mesh_groups)
    bpy.types.Scene.migoto_textures = bpy.props.CollectionProperty(type=MIGOTO_PG_texture_item)
    bpy.types.Scene.migoto_tex_state = bpy.props.PointerProperty(type=MIGOTO_PG_texture_state)
    bpy.types.Scene.migoto_game_toggles = bpy.props.PointerProperty(type=MIGOTO_PG_game_toggles)
    bpy.types.Scene.migoto_bone_search = bpy.props.StringProperty(name="搜索骨骼 / Search Bone", default='', description="按名称过滤骨骼列表 / Filter bone list by name")
    bpy.types.Scene.migoto_bones = bpy.props.CollectionProperty(type=MIGOTO_PG_bone_item)
    bpy.types.Scene.migoto_bone_index = bpy.props.IntProperty(
        default=0, update=_on_mmd_bone_index_update)
    bpy.types.Scene.migoto_other_bones = bpy.props.CollectionProperty(type=MIGOTO_PG_bone_item)
    bpy.types.Scene.migoto_other_bone_index = bpy.props.IntProperty(
        default=0, update=_on_other_bone_index_update)
    bpy.types.Scene.migoto_group_candidates = bpy.props.CollectionProperty(type=MIGOTO_PG_group_candidate)
    bpy.types.Scene.migoto_candidate_bone = bpy.props.StringProperty(default='')
    bpy.types.Scene.migoto_candidate_armature = bpy.props.StringProperty(default='')
    bpy.types.Scene.migoto_physics_state = bpy.props.PointerProperty(type=MIGOTO_PG_physics_state)
    try:
        if not bpy.app.timers.is_registered(_bone_sync_timer):
            bpy.app.timers.register(_bone_sync_timer, first_interval=0.3, persistent=True)
    except Exception:
        pass


def unregister():
    try:
        if bpy.app.timers.is_registered(_bone_sync_timer):
            bpy.app.timers.unregister(_bone_sync_timer)
    except Exception:
        pass
    bpy.types.TOPBAR_MT_file_import.remove(menu_fn)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    del bpy.types.Scene.migoto_mesh_groups
    del bpy.types.Scene.migoto_textures
    del bpy.types.Scene.migoto_tex_state
    del bpy.types.Scene.migoto_game_toggles
    del bpy.types.Scene.migoto_bone_search
    del bpy.types.Scene.migoto_bones
    del bpy.types.Scene.migoto_bone_index
    del bpy.types.Scene.migoto_other_bones
    del bpy.types.Scene.migoto_other_bone_index
    del bpy.types.Scene.migoto_group_candidates
    del bpy.types.Scene.migoto_candidate_bone
    del bpy.types.Scene.migoto_candidate_armature
    del bpy.types.Scene.migoto_physics_state
    # Clean up preview collections
    for pcoll in _preview_collections.values():
        bpy.utils.previews.remove(pcoll)
    _preview_collections.clear()

if __name__ == "__main__":
    register()
