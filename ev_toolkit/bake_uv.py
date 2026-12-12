"""Bake UVs: lay out a fresh UV map for a bake the way a UV packer does.

A bake needs every face on its own pixels, and the more of the texture the surface
covers, the sharper the bake. Existing UV maps rarely give both: they repeat (tiled
textures), stack (mirrored halves, copied parts), or leave much of the 0-1 square
empty; Smart UV Project shatters rough surfaces into single-face islands. So the
map is laid out from several unwraps, and the one giving the most pixels is kept:

1. Unwraps (unpacking): each existing UV map with usable islands (not squashed, not
   a copy of another), keeping seams an artist placed; charts grown over the
   surface at two angles (see Charts); Smart UV Project's islands, unfolded rather
   than flat-projected; and the mesh unwrapped whole along its marked seams.
2. Each is packed (see Packing): every island scaled to one texel density, so
   every part of the object gets the same pixels per metre (no island is scaled on
   its own to fill a gap); islands too long to pack well cut into pieces; stacked
   islands pulled apart; packed with exactly the bake margin between islands.
   Faces still overlapping afterwards (folded inside an island) are cut loose and
   it is packed again.
3. The winner gives the surface the most pixels, measured per face (an area-weighted
   geometric mean, so stretched or squashed faces count against it), among layouts
   with no overlapping faces left. An existing map wins within EXISTING_BONUS of the
   best, for its hand-placed seams.
4. A heuristic search, as UVPackmaster runs one (_Packer.search): for the seconds
   given, the winner is packed again and again, a little larger each time it fits,
   varying the order islands go in, the rule for where each goes and whether they
   may turn by eighths of a turn, on a finer grid when there is time. Islands keep
   one shared texel density throughout.

The object must be active, selected and in Object Mode; it is left so, with its
seams, selection and hidden faces as they were. Each layout tried is printed to the
console.
"""
import copy
import heapq
import time
from typing import Callable, NamedTuple, Optional

import bpy
import numpy as np

SMART_ANGLE = 1.15192  # 66 degrees, Smart UV Project's default
CHART_ANGLES = (0.785398, 1.047198)  # 45 and 60 degrees: most a face in a grown chart turns from its average
MERGE_ANGLE = 1.48353  # 85 degrees: a small chart joins the neighbour facing within this of it
SMALL_CHART = 0.002  # charts with less than this share of the surface (or under 3 faces) are merged
EXISTING_BONUS = 1.05  # an existing map wins unless another layout is this much denser
MAX_OVERLAP = 0.002  # share of the surface allowed to overlap in a usable layout
SQUASHED = 1e-4  # a face with less UV area than this share of the map's average is squashed
MAX_SQUASHED = 0.01  # share of the surface allowed to be squashed in a usable map


class Layout(NamedTuple):
    label: str
    uv: np.ndarray
    density: float  # UV area per world area (0-1 UV space, scene units)
    coverage: float  # share of the texture the faces cover
    overlap: float  # share of the surface on overlapping faces
    existing: bool  # made from an existing UV map's islands


class _Geometry:
    """Per-face world areas, and what's needed to measure UV areas against them."""

    def __init__(self, obj):
        me = obj.data
        loops, polys = len(me.loops), len(me.polygons)
        co = np.empty(len(me.vertices) * 3, np.float64)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3) @ np.array(obj.matrix_world.to_3x3(), np.float64).T
        vi = np.empty(loops, np.int32)
        me.loops.foreach_get("vertex_index", vi)
        self.verts = vi
        self.starts = np.empty(polys, np.int32)
        me.polygons.foreach_get("loop_start", self.starts)
        self.totals = totals = np.empty(polys, np.int32)
        me.polygons.foreach_get("loop_total", totals)
        self.face = np.repeat(np.arange(polys), totals)  # face of each loop
        self.next = np.arange(1, loops + 1)
        self.next[self.starts + totals - 1] = self.starts
        corner = np.arange(loops) - self.starts[self.face]
        fan = (corner >= 1) & (corner <= totals[self.face] - 2)
        self.tris = np.stack([self.starts[self.face[fan]], np.nonzero(fan)[0], self.next[fan]], 1)  # loop triples
        p = co[vi]
        self.corners = p  # world position of each loop (rotation and scale; no translation)
        vector = 0.5 * np.add.reduceat(np.cross(p, p[self.next]), self.starts)
        self.area = np.linalg.norm(vector, axis=1)
        self.normal = vector / np.maximum(self.area, 1e-30)[:, None]
        self.total = float(self.area.sum())

    def uv_area(self, uv: np.ndarray) -> np.ndarray:
        u, v = uv[:, 0].astype(np.float64), uv[:, 1].astype(np.float64)
        return 0.5 * np.abs(np.add.reduceat(u * v[self.next] - u[self.next] * v, self.starts))

    def density(self, uv: np.ndarray) -> float:
        """UV area per world area over the faces, as an area-weighted geometric mean, so faces
        stretched or squashed count against it; 0 if too much of the surface is squashed."""
        if self.total <= 0.0:
            return 0.0
        uv_area = self.uv_area(uv)
        real = self.area > self.total * 1e-9
        area, ratio = self.area[real], uv_area[real] / self.area[real]
        mean = uv_area.sum() / self.total
        if mean <= 0.0:
            return 0.0
        squashed = ratio < mean * SQUASHED
        if area[squashed].sum() > MAX_SQUASHED * self.total:
            return 0.0
        return float(np.exp((area * np.log(np.maximum(ratio, mean * SQUASHED))).sum() / area.sum()))


def get_uv(me, name: str) -> np.ndarray:
    uv = np.empty(len(me.loops) * 2, np.float32)
    me.uv_layers[name].data.foreach_get("uv", uv)
    return uv.reshape(-1, 2)


def set_uv(me, name: str, uv: np.ndarray) -> None:
    me.uv_layers[name].data.foreach_set("uv", uv.astype(np.float32).ravel())


def _flags(me) -> dict:
    out = {}
    for items, key in ((me.vertices, "v"), (me.edges, "e"), (me.polygons, "p")):
        for attr in ("hide", "select"):
            a = np.empty(len(items), bool)
            items.foreach_get(attr, a)
            out[key, attr] = a
    return out


def _restore_flags(me, flags: dict) -> None:
    for items, key in ((me.vertices, "v"), (me.edges, "e"), (me.polygons, "p")):
        for attr in ("hide", "select"):
            items.foreach_set(attr, flags[key, attr])
    me.update()


def _source_maps(obj, geo: _Geometry, skip: str) -> list:
    """Existing UV maps worth packing: islands not squashed, not a copy of one already taken."""
    me, taken = obj.data, []
    for layer in me.uv_layers:
        if layer.name == skip:
            continue
        uv = get_uv(me, layer.name)
        if any(np.array_equal(uv, other) for _name, other in taken) or not _usable(uv, geo):
            continue
        taken.append((layer.name, uv))
    return taken


def _flat(corners: np.ndarray, facing: np.ndarray) -> np.ndarray:
    """These world positions projected flat along a direction, in world units."""
    n = facing / max(np.linalg.norm(facing), 1e-30)
    u = np.cross(n, (1.0, 0.0, 0.0) if abs(n[0]) < 0.9 else (0.0, 1.0, 0.0))
    u /= np.linalg.norm(u)
    return np.stack([corners @ u, corners @ np.cross(n, u)], 1)


def _usable(uv: np.ndarray, geo: _Geometry) -> bool:
    """Whether too little of the surface is squashed, with every island at one texel density
    (islands may come at any scale: a tiled map, an unwrap mixing methods)."""
    return geo.density(_Packer(uv, geo).points) > 0.0


# --- Charts ---
#
# Smart UV Project sorts faces by which of a few fixed directions they face most, so
# on a rough surface (rock, terrain, sculpts) neighbouring faces land on different
# sides of a boundary and it shatters into single-face islands, and packing those
# is mostly margin. Growing charts instead keeps neighbours together: from the
# largest face not yet taken, a chart takes in its neighbours, flattest first, while
# each stays within the chart angle (CHART_ANGLES) of the chart's average direction;
# charts too small to pack well then join the neighbour they share the longest border
# with. Each chart is then unfolded (Minimum Stretch) with seams along its borders, or
# projected flat if the unwrap can't solve it. A tighter angle gives flatter charts
# that unfold cleanly (rough surfaces), a wider one fewer seams (smooth ones).


def _face_pairs(me, geo: _Geometry, seams: np.ndarray):
    """Faces sharing an edge (exactly two faces on it, not a seam): pairs, and the edge's length."""
    edge = np.empty(len(me.loops), np.int32)
    me.loops.foreach_get("edge_index", edge)
    order = np.argsort(edge, kind="stable")
    se, sf = edge[order], geo.face[order]
    counts = np.bincount(edge, minlength=len(me.edges))
    first = (np.r_[True, se[1:] != se[:-1]])[:-1] & (se[1:] == se[:-1])
    two = first & (counts[se[:-1]] == 2) & ~seams[se[:-1]]
    a, b, e = sf[:-1][two], sf[1:][two], se[:-1][two]
    co = np.empty(len(me.vertices) * 3)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    ev = np.empty(len(me.edges) * 2, np.int32)
    me.edges.foreach_get("vertices", ev)
    ev = ev.reshape(-1, 2)
    return a, b, e, np.linalg.norm(co[ev[e, 0]] - co[ev[e, 1]], axis=1)


def _charts(me, geo: _Geometry, seams: np.ndarray, angle: float) -> np.ndarray:
    """Chart of each face, grown by direction (see above)."""
    n = len(geo.starts)
    a, b, _e, length = _face_pairs(me, geo, seams)
    neighbours = [[] for _ in range(n)]
    for f, g in zip(a.tolist(), b.tolist()):
        neighbours[f].append(g)
        neighbours[g].append(f)
    normal, area = geo.normal, geo.area
    limit = np.cos(angle)
    chart = np.full(n, -1)
    count = 0
    for seed in np.argsort(-area).tolist():
        if chart[seed] >= 0:
            continue
        chart[seed] = count
        direction = normal[seed] * area[seed]
        heap = [(-float(normal[g] @ normal[seed]), g) for g in neighbours[seed] if chart[g] < 0]
        heapq.heapify(heap)
        while heap:
            cost, f = heapq.heappop(heap)
            if chart[f] >= 0:
                continue
            unit = direction / max(np.linalg.norm(direction), 1e-30)
            dot = float(normal[f] @ unit)
            if dot < limit:
                continue
            if -dot > cost + 1e-6:  # the chart turned since this was queued: queue it as it is now
                heapq.heappush(heap, (-dot, f))
                continue
            chart[f] = count
            direction = direction + normal[f] * area[f]
            for g in neighbours[f]:
                if chart[g] < 0:
                    heapq.heappush(heap, (-float(normal[g] @ unit), g))
        count += 1
    return _merge_small(chart, count, a, b, length, geo)


def _merge_small(chart, count, a, b, length, geo: _Geometry) -> np.ndarray:
    """Join each chart too small to pack well to the neighbour it shares the longest border with
    (if that faces within MERGE_ANGLE of it), smallest first."""
    parent = np.arange(count)

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    area = np.bincount(chart, geo.area, count)
    faces = np.bincount(chart, minlength=count)
    direction = np.zeros((count, 3))
    np.add.at(direction, chart, geo.normal * geo.area[:, None])
    border = {}
    for ca, cb, l in zip(chart[a].tolist(), chart[b].tolist(), length.tolist()):
        if ca != cb:
            border.setdefault(ca, {})
            border.setdefault(cb, {})
            border[ca][cb] = border[ca].get(cb, 0.0) + l
            border[cb][ca] = border[cb].get(ca, 0.0) + l
    limit = np.cos(MERGE_ANGLE)
    small = SMALL_CHART * geo.total
    for c in np.argsort(area).tolist():
        if find(c) != c or (area[c] >= small and faces[c] >= 3):
            continue
        best, best_len = None, 0.0
        unit = direction[c] / max(np.linalg.norm(direction[c]), 1e-30)
        for other, l in border.get(c, {}).items():
            o = find(other)
            if o == c or l <= best_len:
                continue
            if direction[o] @ unit / max(np.linalg.norm(direction[o]), 1e-30) < limit:
                continue
            best, best_len = o, l
        if best is None:
            continue
        parent[c] = best
        area[best] += area[c]
        faces[best] += faces[c]
        direction[best] += direction[c]
        merged = border.setdefault(best, {})
        for other, l in border.get(c, {}).items():
            if other != best:
                merged[other] = merged.get(other, 0.0) + l
                border.setdefault(other, {})[best] = border[other].get(best, 0.0) + l
    roots = np.array([find(i) for i in range(count)])
    return roots[chart]


def _unfold_charts(obj, uv_name: str, geo: _Geometry, seams: np.ndarray, angle: float) -> Callable[[], None]:
    """Grown charts, unfolded (Minimum Stretch) along seams at their borders. Marks seams; the
    caller restores them."""
    def run():
        me = obj.data
        bpy.ops.object.mode_set(mode='OBJECT')
        chart = _charts(me, geo, seams, angle)
        edge = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("edge_index", edge)
        cut = seams.copy()
        first = np.full(len(me.edges), -1)
        first[edge[::-1]] = chart[geo.face[::-1]]  # a chart on each edge
        cut[edge[chart[geo.face] != first[edge]]] = True  # edges between two charts
        me.edges.foreach_set("use_seam", cut)
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.unwrap(method='MINIMUM_STRETCH', margin=0.0)
        bpy.ops.object.mode_set(mode='OBJECT')
        _project_failed(me, uv_name, geo, chart)
    return run


def _project_failed(me, uv_name: str, geo: _Geometry, chart: np.ndarray) -> None:
    """Charts the unwrap couldn't solve (left squashed), projected flat along their average
    direction instead: every face in a chart faces within its chart angle of it."""
    uv = get_uv(me, uv_name).astype(np.float64)
    count = int(chart.max()) + 1
    face_uv = geo.uv_area(uv)
    ratio = np.bincount(chart, face_uv, count) / np.maximum(np.bincount(chart, geo.area, count), 1e-30)
    squashed = face_uv <= SQUASHED * ratio[chart] * geo.area
    failed = np.nonzero(np.bincount(chart, geo.area * squashed, count) >
                        MAX_SQUASHED * np.bincount(chart, geo.area, count))[0]
    if not failed.size:
        return
    direction = np.zeros((count, 3))
    np.add.at(direction, chart, geo.normal * geo.area[:, None])
    loop_chart = chart[geo.face]
    for c in failed.tolist():
        sel = loop_chart == c
        uv[sel] = _flat(geo.corners[sel], direction[c])
    set_uv(me, uv_name, uv)


# --- Packing ---
#
# A bitmap packer, as UV-Packer and xatlas do it: each island is drawn into a grid
# (every cell it touches, then grown by half the gap), turned to its tightest
# bounding box, and placed largest first where its shape fits, in any of four
# quarter turns, nesting into the gaps other islands leave; the spot keeping the
# packed area smallest and squarest wins. A binary search finds the largest scale
# at which every island fits. Islands are scaled together, never one by one.

MAX_ISLANDS = 4000  # more than this, Blender's packer alone (the bitmap packer gets slow)
GRID_MIN, GRID_MAX = 128, 512
GRID_FINE = 1024  # the finest grid the search may switch to
SCALE_STEPS = 6
GUESS = 0.55  # coverage the bitmap packer tries first, with no layout to beat
COARSE, FINE = 1.03, 1.01  # how near their largest scale candidates are packed; the winner then finer
SMALL_MASK = 64  # an island covering at most this many cells is packed as its bounding rectangle
LONG = 0.9  # islands longer than this many times the side of a square of all islands get cut


def _islands(uv: np.ndarray, geo: _Geometry, groups: Optional[np.ndarray] = None) -> np.ndarray:
    """Island of each face: faces sharing an edge whose UVs match on both sides (and, given
    groups, in the same group)."""
    q = np.round(uv.astype(np.float64) * 2.0 ** 20).astype(np.int64)
    uvvert = _group(geo.verts.astype(np.int64), q[:, 0], q[:, 1])
    a, b = uvvert, uvvert[geo.next]
    edge = _group(np.minimum(a, b), np.maximum(a, b))
    order = np.argsort(edge, kind="stable")
    se, sf = edge[order], geo.face[order]
    same = se[1:] == se[:-1]
    if groups is not None:
        same &= groups[sf[1:]] == groups[sf[:-1]]
    return _components(len(geo.starts), sf[:-1][same], sf[1:][same])


def _group(*keys: np.ndarray) -> np.ndarray:
    """For rows of equal keys, one number each, from 0 (as np.unique(axis=0, return_inverse), quicker)."""
    order = np.lexsort(keys[::-1])
    new = np.zeros(len(order), bool)
    new[0:1] = True
    for k in keys:
        s = k[order]
        new[1:] |= s[1:] != s[:-1]
    out = np.empty(len(order), np.int64)
    out[order] = np.cumsum(new) - 1
    return out


def _components(count: int, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Connected components of count items joined in pairs (a[i], b[i]), numbered from 0."""
    label = np.arange(count)
    while True:
        low = np.minimum(label[a], label[b])
        new = label.copy()
        np.minimum.at(new, a, low)
        np.minimum.at(new, b, low)
        new = new[new]  # pointer jumping: follow labels to their own labels
        if np.array_equal(new, label):
            break
        label = new
    return np.unique(label, return_inverse=True)[1].ravel()


def _hull(points: np.ndarray) -> np.ndarray:
    pts = np.unique(points, axis=0)
    if len(pts) < 3:
        return pts

    def half(seq):
        out = []
        for p in seq:
            while len(out) >= 2 and (out[-1][0] - out[-2][0]) * (p[1] - out[-2][1]) - \
                    (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0]) <= 0:
                out.pop()
            out.append(p)
        return out

    seq = pts.tolist()
    return np.array(half(seq)[:-1] + half(seq[::-1])[:-1])


def _upright(points: np.ndarray) -> np.ndarray:
    """2x2 rotation turning these points to their smallest bounding box."""
    hull = _hull(points)
    if len(hull) < 3:
        return np.eye(2)
    edges = np.roll(hull, -1, axis=0) - hull
    angles = np.unique(np.mod(np.arctan2(edges[:, 1], edges[:, 0]), np.pi / 2))
    c, s = np.cos(angles), np.sin(angles)
    x = hull[:, 0][None] * c[:, None] + hull[:, 1][None] * s[:, None]
    y = -hull[:, 0][None] * s[:, None] + hull[:, 1][None] * c[:, None]
    best = np.argmin((x.max(1) - x.min(1)) * (y.max(1) - y.min(1)))
    return np.array([[c[best], s[best]], [-s[best], c[best]]])


def _cells(a, b, c, island, shapes):
    """Every grid cell each triangle touches (corners in cell units): (island, row, column) arrays."""
    lo = np.floor(np.minimum(np.minimum(a, b), c)).astype(np.int64)
    hi = np.floor(np.maximum(np.maximum(a, b), c)).astype(np.int64)
    span = (hi - lo + 1).max(1)
    sign = np.sign((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0]))
    out = []

    def test(idx, cx, cy):  # cx, cy: (n, k) cell indices for triangles idx
        keep = (cx <= hi[idx, 0, None]) & (cy <= hi[idx, 1, None])
        x, y = cx + 0.5, cy + 0.5
        for p, q in ((a, b), (b, c), (c, a)):
            d = q[idx] - p[idx]
            e = d[:, 0, None] * (y - p[idx, 1, None]) - d[:, 1, None] * (x - p[idx, 0, None])
            reach = 0.5 * (np.abs(d[:, 0]) + np.abs(d[:, 1]))[:, None]  # the cell corner furthest in
            keep &= (sign[idx, None] * e + reach >= -1e-9) | (sign[idx, None] == 0)  # flat: its bounding box
        out.append((np.broadcast_to(island[idx, None], cx.shape)[keep], cy[keep], cx[keep]))

    done = np.zeros(len(a), bool)
    for k in (1, 2, 4, 8, 16, 32):  # triangles in batches, on a k x k patch of cells
        idx = np.nonzero(~done & (span <= k))[0]
        if not idx.size:
            continue
        done[idx] = True
        gx, gy = np.meshgrid(np.arange(k), np.arange(k))
        test(idx, lo[idx, 0, None] + gx.ravel()[None], lo[idx, 1, None] + gy.ravel()[None])
    for i in np.nonzero(~done)[0]:
        gx, gy = np.meshgrid(np.arange(lo[i, 0], hi[i, 0] + 1), np.arange(lo[i, 1], hi[i, 1] + 1))
        test(np.array([i]), gx.ravel()[None], gy.ravel()[None])
    isl = np.concatenate([o[0] for o in out])
    row = np.concatenate([o[1] for o in out])
    col = np.concatenate([o[2] for o in out])
    ok = (row >= 0) & (col >= 0) & (row < shapes[isl, 0]) & (col < shapes[isl, 1])
    return isl[ok], row[ok], col[ok]


class _Packer:
    """Islands of one UV layout, ready to pack at any scale."""

    def __init__(self, uv: np.ndarray, geo: _Geometry, gap: float = 0.01, groups: Optional[np.ndarray] = None):
        self.geo = geo
        self.gap = gap
        self.island = _islands(uv, geo, groups)
        self.count = int(self.island.max()) + 1 if len(self.island) else 0
        self.grid = int(np.clip(2 ** np.ceil(np.log2(2.0 / max(gap, 1e-6))), GRID_MIN, GRID_MAX))
        self.pad = max(1, int(np.ceil(gap * self.grid / 2 - 1e-6)))  # cells each island grows by
        loop_island = self.island[geo.face]
        order = np.argsort(loop_island, kind="stable")
        bounds = np.searchsorted(loop_island[order], np.arange(self.count + 1))
        uv = uv.astype(np.float64)
        area = np.bincount(self.island, geo.area, self.count)
        ratio = np.bincount(self.island, geo.uv_area(uv), self.count) / np.maximum(area, 1e-30)
        typical = float(np.median(ratio[area > 0])) if (area > 0).any() else 0.0
        # Small islands the unwrap squashed (a face folded to a sliver, say) are laid out from
        # their own shape instead, flat along the way they face.
        for i in np.nonzero((ratio <= SQUASHED * typical) & (area < MAX_SQUASHED * geo.total))[0].tolist():
            sel = order[bounds[i]:bounds[i + 1]]
            facing = (geo.normal * geo.area[:, None])[self.island == i].sum(0)
            uv[sel] = _flat(geo.corners[sel], facing) * np.sqrt(typical)
            ratio[i] = typical
        # One texel density: each island's UV area made proportional to its world area. Islands
        # still squashed keep the typical scale, so they stay squashed rather than blow up.
        factor = np.full(self.count, 1.0 / np.sqrt(typical) if typical > 0.0 else 1.0)
        fine = ratio > SQUASHED * typical
        factor[fine] = 1.0 / np.sqrt(ratio[fine])
        self.points = np.empty_like(uv)  # each island centred, turned to its smallest box, at one density
        for i in range(self.count):
            sel = order[bounds[i]:bounds[i + 1]]
            p = uv[sel] * factor[i]
            self.points[sel] = (p - p.mean(0)) @ _upright(p).T
        self.loop_island = loop_island
        self.lo, self.hi = self._bounds(self.points)
        self.area = float(geo.uv_area(self.points).sum())
        self._tilted = None
        self._cache = {}

    def _bounds(self, points):
        lo = np.full((self.count, 2), np.inf)
        hi = np.full((self.count, 2), -np.inf)
        np.minimum.at(lo, self.loop_island, points)
        np.maximum.at(hi, self.loop_island, points)
        return lo, hi

    def _frame(self, tilt: bool):
        """The islands' points and bounds, as they are or each turned an eighth of a turn."""
        if not tilt:
            return self.points, self.lo, self.hi
        if self._tilted is None:
            c = np.sqrt(0.5)  # each island is centred on its own origin: turn them all at once
            points = self.points @ np.array([[c, c], [-c, c]])
            self._tilted = (points, *self._bounds(points))
        return self._tilted

    def cut_long(self) -> Optional[np.ndarray]:
        """Groups cutting islands too long to pack well (a strip around a cylinder, say) into
        even pieces along their length, or None if none is."""
        extent = self.hi - self.lo
        limit = LONG * np.sqrt(self.area)
        pieces = np.maximum(1, np.ceil(extent.max(1) / limit)).astype(np.int64)
        if self.area <= 0.0 or pieces.max() <= 1:
            return None
        geo = self.geo
        centre = np.add.reduceat(self.points, geo.starts) / geo.totals[:, None]
        axis = extent.argmax(1)[self.island]
        rows = np.arange(len(self.island))
        t = (centre[rows, axis] - self.lo[self.island, axis]) / np.maximum(extent[self.island, axis], 1e-30)
        n = pieces[self.island]
        return self.island * (pieces.max() + 1) + np.minimum((t * n).astype(np.int64), n - 1)

    def _masks(self, scale: float, tilt: bool = False):
        """Each island's cells at this scale, grown by the padding, and where its corner sits."""
        key = (scale, tilt)
        if key in self._cache:
            return self._cache[key]
        points, lo, hi = self._frame(tilt)
        cell = 1.0 / self.grid
        lo = lo * scale / cell
        shapes = np.maximum(1, np.ceil(hi * scale / cell - lo - 1e-9)).astype(np.int64)[:, ::-1]  # rows, cols
        tris = self.geo.tris
        pts = points * scale / cell - lo[self.loop_island]
        isl, row, col = _cells(pts[tris[:, 0]], pts[tris[:, 1]], pts[tris[:, 2]],
                               self.loop_island[tris[:, 0]], shapes)
        order = np.argsort(isl, kind="stable")
        bounds = np.searchsorted(isl[order], np.arange(self.count + 1))
        r = self.pad
        masks = []
        for i in range(self.count):
            h, w = shapes[i]
            m = np.zeros((h, w), bool)
            sel = order[bounds[i]:bounds[i + 1]]
            m[row[sel], col[sel]] = True
            grown = np.zeros((h + 2 * r, w + 2 * r), bool)
            for dy in range(2 * r + 1):
                for dx in range(2 * r + 1):
                    grown[dy:dy + h, dx:dx + w] |= m
            if grown.size <= SMALL_MASK:  # too small for nesting into others to gain: a rectangle is quicker
                grown[:] = True
            masks.append(grown)
        if len(self._cache) >= 4:
            self._cache.clear()
        self._cache[key] = masks, lo - r  # cell position of each grown mask's corner, in the island's frame
        return self._cache[key]

    def _try(self, scale: float, order=None, rule: int = 0, tilt: bool = False):
        """Place every island at this scale: (frame, turns, cell x, cell y) per island, or None.
        order: islands in the order placed (default largest first); rule: which free spot wins
        (see RULES); tilt: also try each island an eighth of a turn round (8 ways, not 4).

        Free spots: for a rectangle, where a summed-area table of the cells taken says none is
        taken under it (the table is kept up to date as islands go in); for any other shape,
        its overlap with the cells taken at every position at once, by FFT. A half turn's
        overlap is the convolution where no turn's is the correlation, so one transform of the
        island and one of it a quarter turned give all four turns. Small islands (rectangles of
        at most SMALL_MASK cells) go in last, see _place_small."""
        g = self.grid
        frames = [self._masks(scale)[0]] + ([self._masks(scale, True)[0]] if tilt else [])
        if any(max(m.shape) > g for m in frames[0]):
            return None
        if order is None:
            order = sorted(range(self.count), key=lambda i: -frames[0][i].sum())
        occ = np.zeros((g, g), np.float32)
        table = np.zeros((g + 1, g + 1))  # table[y, x]: cells taken above and left of (y, x)
        placed = [None] * self.count
        small = [i for i in order if frames[0][i].size <= SMALL_MASK]
        for i in (i for i in order if frames[0][i].size > SMALL_MASK):
            spectrum = None
            best = None
            for f, masks in enumerate(frames):
                m = masks[i]
                h, w = m.shape
                if m.all():  # a rectangle
                    for t in ((0, 1) if h != w else (0,)):
                        mh, mw = (h, w) if t == 0 else (w, h)
                        if mh > g or mw > g:
                            continue
                        hits = table[mh:, mw:] - table[:-mh, mw:] - table[mh:, :-mw] + table[:-mh, :-mw]
                        best = _better(best, hits, rule, f, t, mw, mh, g)
                    continue
                if spectrum is None:
                    spectrum = np.fft.rfft2(occ)
                pads = np.zeros((2, g, g), np.float32)
                pads[0, :h, :w] = m
                pads[1, :w, :h] = np.rot90(m, -1)
                shape = np.fft.rfft2(pads)
                out = np.fft.irfft2(np.concatenate([spectrum * np.conj(shape), spectrum * shape]), s=(g, g))
                for t in range(4):
                    mh, mw = (h, w) if t % 2 == 0 else (w, h)
                    if mh > g or mw > g:
                        continue
                    if t < 2:  # correlation: the overlap with the island's corner at (y, x)
                        hits = out[t][:g - mh + 1, :g - mw + 1]
                    else:  # convolution: the same, turned half round
                        hits = out[t][mh - 1:, mw - 1:]
                    best = _better(best, hits, rule, f, t, mw, mh, g)
            if best is None:
                return None
            _key, f, t, x, y = best
            mt = np.rot90(frames[f][i], -t)
            mh, mw = mt.shape
            occ[y:y + mh, x:x + mw] += mt
            # The table grows by the island's own summed-area table, held level past its far edges.
            own = mt.astype(np.float64).cumsum(0).cumsum(1)
            region = table[y + 1:, x + 1:]
            region[:mh, :mw] += own
            region[:mh, mw:] += own[:, -1:]
            region[mh:, :mw] += own[-1:, :]
            region[mh:, mw:] += own[-1, -1]
            placed[i] = (f, t, x, y)
        if small and not _place_small(occ, frames[0], small, placed, rule, g):
            return None
        return placed

    def finer(self) -> "_Packer":
        """The same islands on a grid twice as fine: islands rounded up less, slower to pack."""
        other = copy.copy(self)
        other.grid = self.grid * 2
        other.pad = max(1, int(np.ceil(self.gap * other.grid / 2 - 1e-6)))
        other._cache = {}
        return other

    def search(self, uv: np.ndarray, seconds: float) -> Optional[np.ndarray]:
        """A heuristic search, as UVPackmaster runs one: for the time given, pack again and again,
        each time a little larger than the best so far, varying the order islands go in, the rule
        for where each goes and whether they may turn by eighths; the largest that fits wins.
        Islands still all share one scale. If there's time for a few packs on a grid twice as
        fine (higher precision: many small islands gain most), it searches on that. The packed
        UVs, or None if nothing beat uv."""
        if self.area <= 0.0 or self.count > MAX_ISLANDS or seconds <= 0.0:
            return None
        deadline = time.monotonic() + seconds
        beat = scale = self.scale_of(uv)
        start = time.monotonic()
        if self._try(scale) is None:  # a layout from Blender's packer this grid can't match: start lower
            scale *= 0.98
        one = time.monotonic() - start
        packer = self.finer() if self.grid < GRID_FINE and 3 * 4 * one < deadline - time.monotonic() else self
        return packer._climb(scale, deadline, beat)

    def _climb(self, scale: float, deadline: float, beat: float) -> Optional[np.ndarray]:
        rng = np.random.default_rng(0)  # the same search every time
        top = 1.0 / np.sqrt(self.area)
        size = np.bincount(self.island, self.geo.uv_area(self.points), self.count)
        fit, step, tries = None, 0.03, 0
        while time.monotonic() < deadline and scale * (1.0 + step) < top:
            noise = rng.uniform(0.5, 1.5, self.count) if tries else 1.0  # largest first, then shuffled
            order = np.argsort(-size * noise, kind="stable").tolist()
            rule, tilt = (0, False) if not tries else (int(rng.integers(len(RULES))), rng.random() < 0.3)
            placed = self._try(scale * (1.0 + step), order, rule, tilt)
            tries += 1
            if placed is not None:
                scale, fit = scale * (1.0 + step), placed
                step = min(step * 1.5, 0.06)
            else:
                step = max(step * 0.7, 0.004)
        return self._apply(scale, fit) if fit is not None and scale > beat else None

    def scale_of(self, uv: np.ndarray) -> float:
        """The scale these islands have in uv (a layout of them at one density)."""
        return float(np.sqrt(self.geo.uv_area(uv).sum() / self.area)) if self.area > 0.0 else 0.0

    def pack(self, beat: float = 0.0, precision: float = FINE) -> Optional[np.ndarray]:
        """The packed UVs at the largest scale every island fits (to within precision, a ratio),
        if larger than beat; else None. With nothing to beat, it starts from a typical coverage
        (GUESS) and steps down until the islands fit."""
        if self.area <= 0.0 or self.count > MAX_ISLANDS:
            return None
        top = 1.0 / np.sqrt(self.area)
        if beat > 0.0:
            low = beat * 1.02
            fit = (low, self._try(low)) if low < top else (low, None)
            if fit[1] is None:
                return None
        else:
            fit, scale = None, min(np.sqrt(GUESS / self.area), top * 0.98)
            while fit is None and scale > top * 0.05:
                placed = self._try(scale)
                if placed is not None:
                    fit = (scale, placed)
                else:
                    top, scale = scale, scale * 0.85
            if fit is None:
                return None
        low = fit[0]
        for _ in range(SCALE_STEPS):
            if top / low < precision:
                break
            mid = (low + top) / 2 if top / low > 1.1 else np.sqrt(low * top)
            placed = self._try(mid)
            if placed is not None:
                low, fit = mid, (mid, placed)
            else:
                top = mid
        return self._apply(*fit)

    def _apply(self, scale: float, placed) -> np.ndarray:
        cell = 1.0 / self.grid
        frames = [self._frame(False), self._frame(True) if any(p[0] for p in placed) else None]
        masks = [self._masks(scale, bool(f)) if frames[f] is not None else None for f in (0, 1)]
        uv = np.empty_like(self.points)
        for i, (f, t, x, y) in enumerate(placed):
            grown, corner = masks[f]
            h, w = grown[i].shape  # grown mask, before turning
            sel = self.loop_island == i
            p = frames[f][0][sel] * scale / cell - corner[i]  # cells, from the grown mask's corner
            for _ in range(t):  # a quarter turn counterclockwise, as np.rot90(m, -1) turns the mask
                p = np.stack([h - p[:, 1], p[:, 0]], 1)
                h, w = w, h
            uv[sel] = (p + (x, y)) * cell
        return uv


def _place_small(occ, masks, small, placed, rule: int, g: int) -> bool:
    """Place small rectangular islands into occ, filling placed; False if one doesn't fit.

    Islands of one size go in together, largest sizes first: the free spots for the size (and
    for it turned) are found once from a summed-area table and sorted by the rule, then each
    island takes the first spot still free, and only spots overlapping it are struck off,
    instead of the whole grid being searched again for every island."""
    sizes = {}
    for i in small:
        h, w = masks[i].shape
        sizes.setdefault((max(h, w), min(h, w)), []).append(i)
    for a, b in sorted(sizes, key=lambda s: -s[0] * s[1]):
        table = np.zeros((g + 1, g + 1))
        table[1:, 1:] = occ.cumsum(0).cumsum(1)
        ways = []
        for oh, ow in {(a, b), (b, a)}:
            if oh > g or ow > g:
                continue
            hits = table[oh:, ow:] - table[:-oh, ow:] - table[oh:, :-ow] + table[:-oh, :-ow]
            ys, xs = np.nonzero(hits < 0.5)
            key = RULES[rule](xs, ys, ow, oh, g)
            by = np.argsort(key, kind="stable")
            ways.append([oh, ow, xs[by].tolist(), ys[by].tolist(), key[by].tolist(), 0, np.zeros(hits.shape, bool)])
        for i in sizes[(a, b)]:
            best = None
            for way in ways:
                oh, ow, xs, ys, keys, at, struck = way
                while at < len(xs) and struck[ys[at], xs[at]]:
                    at += 1
                way[5] = at
                if at < len(xs) and (best is None or keys[at] < best[0]):
                    best = (keys[at], way)
            if best is None:
                return False
            way = best[1]
            oh, ow = way[0], way[1]
            x, y = way[2][way[5]], way[3][way[5]]
            occ[y:y + oh, x:x + ow] += 1.0
            placed[i] = (0, 0 if masks[i].shape == (oh, ow) else 1, x, y)
            for other in ways:  # spots whose rectangle would overlap this one
                h2, w2, struck = other[0], other[1], other[6]
                struck[max(0, y - h2 + 1):y + oh, max(0, x - w2 + 1):x + ow] = True
    return True


def _better(best, hits, rule: int, f: int, t: int, w: int, h: int, g: int):
    """best, or this turn's best free spot if it wins: (key, frame, turns, x, y)."""
    ys, xs = np.nonzero(hits < 0.5)
    if not ys.size:
        return best
    key = RULES[rule](xs, ys, w, h, g)
    j = int(np.argmin(key))
    if best is None or key[j] < best[0]:
        return (key[j], f, t, int(xs[j]), int(ys[j]))
    return best


# Where each island goes among the free spots, lowest key first: (x, y) its corner, w x h its size.
RULES = (
    lambda x, y, w, h, g: np.maximum(x + w, y + h) * (g * g) + y * g + x,  # smallest square, then lowest
    lambda x, y, w, h, g: y * g + x,  # lowest, then leftmost
    lambda x, y, w, h, g: x * g + y,  # leftmost, then lowest
    lambda x, y, w, h, g: (x + w + y + h) * (g * g) + y * g + x,  # nearest the corner
)


def _arrange(obj, uv_name: str, uv: np.ndarray, geo: _Geometry, gap: float,
             groups: Optional[np.ndarray] = None, precision: float = FINE) -> Optional[np.ndarray]:
    """uv packed into 0-1 at one texel density, or None: overlong islands cut, then packed by
    the bitmap packer (to within precision of its largest scale), or by Blender's packer if
    there are too many islands for it."""
    packer = _Packer(uv, geo, gap, groups)
    cut = packer.cut_long()
    if cut is not None:
        packer = _Packer(uv, geo, gap, cut if groups is None else groups * (int(cut.max()) + 1) + cut)
    if packer.count <= MAX_ISLANDS:
        packed = packer.pack(0.0, precision)
        if packed is not None:
            return packed
    # Too many islands for the bitmap packer (or it failed): Blender's. Its concave packing
    # can take half a minute on detailed islands, but packs closest.
    me = obj.data
    set_uv(me, uv_name, packer.points)  # islands apart (each moved on its own), at one density
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.pack_islands(
        udim_source='CLOSEST_UDIM', rotate=True, rotate_method='ANY', scale=True, merge_overlap=False,
        margin_method='FRACTION', margin=gap / 2, pin=False, shape_method='CONCAVE',
    )
    bpy.ops.object.mode_set(mode='OBJECT')
    packed = get_uv(me, uv_name).astype(np.float64)
    packed -= np.floor((packed.min(0) + packed.max(0)) / 2)  # into the 0-1 tile, whichever UDIM tile it used
    return packed if _inside(packed) else None  # (outside: it left some island out)


def _inside(uv: np.ndarray) -> bool:
    return bool(np.isfinite(uv).all() and uv.min() >= -1e-4 and uv.max() <= 1.0 + 1e-4)


def _overlapping(obj) -> np.ndarray:
    """Faces whose UVs overlap others (UV sync selection on, Object Mode)."""
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='DESELECT')
    bpy.ops.uv.select_overlap()
    bpy.ops.object.mode_set(mode='OBJECT')
    out = np.empty(len(obj.data.polygons), bool)
    obj.data.polygons.foreach_get("select", out)
    return out


def _pack(obj, uv_name: str, geo: _Geometry, gap: float, label: str,
          unwrap: Optional[Callable[[], None]] = None, existing: bool = False,
          to_beat: float = 0.0) -> Optional[Layout]:
    """Unwrap (or keep the UVs), pack and measure it; None if the unwrap left faces squashed.
    Faces still overlapping after packing (folded within their island) are cut loose and packed
    again, unless it's already less dense than to_beat (cutting faces loose only lowers it)."""
    me = obj.data
    if unwrap is not None:
        set_uv(me, uv_name, np.zeros((len(me.loops), 2)))  # what the unwrap can't solve stays squashed
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        unwrap()
        bpy.ops.object.mode_set(mode='OBJECT')
    uv = get_uv(me, uv_name)
    if not _usable(uv, geo):
        return None
    uv = _arrange(obj, uv_name, uv, geo, gap, precision=COARSE)
    if uv is None:
        return None
    set_uv(me, uv_name, uv)
    overlapped = _overlapping(obj)
    if geo.area[overlapped].sum() > MAX_OVERLAP * geo.total and geo.density(uv) > to_beat:
        loose = np.where(overlapped, np.arange(len(overlapped)) + 1, 0)
        unfolded = _arrange(obj, uv_name, uv, geo, gap, groups=loose, precision=COARSE)
        if unfolded is not None:
            set_uv(me, uv_name, unfolded)
            again = _overlapping(obj)
            if geo.area[again].sum() < geo.area[overlapped].sum():
                label += f", {int(np.count_nonzero(overlapped))} overlapping faces cut loose"
                uv, overlapped = unfolded, again
    return Layout(
        label=label, uv=uv, density=geo.density(uv), coverage=float(geo.uv_area(uv).sum()),
        overlap=float(geo.area[overlapped].sum() / geo.total) if geo.total else 0.0, existing=existing,
    )


def _unfold_smart(angle: float) -> Callable[[], None]:
    """Smart UV Project's islands, unwrapped (Minimum Stretch) instead of flat-projected, so
    faces slanted to the projection aren't squeezed. Marks seams; the caller restores them."""
    def run():
        bpy.ops.uv.smart_project(angle_limit=angle, island_margin=0.0, area_weight=0.0)
        bpy.ops.uv.seams_from_islands(mark_seams=True, mark_sharp=False)
        bpy.ops.uv.unwrap(method='MINIMUM_STRETCH', margin=0.0)
    return run


def lay_out(context, obj, uv_name: str, gap: float, search: float = 0.0) -> Optional[Layout]:
    """Fill obj's UV map uv_name with the best packed layout (gap: UV space between islands),
    then spend up to search seconds packing it tighter."""
    me = obj.data
    geo = _Geometry(obj)
    sources = _source_maps(obj, geo, skip=uv_name)
    tools = context.scene.tool_settings
    sync = tools.use_uv_select_sync
    flags = _flags(me)
    seams = np.empty(len(me.edges), bool)
    me.edges.foreach_get("use_seam", seams)
    layouts = []
    try:
        tools.use_uv_select_sync = True  # UV selection follows the mesh: every face is packed
        for items in (me.vertices, me.edges, me.polygons):
            items.foreach_set("hide", np.zeros(len(items), bool))

        def add(label, unwrap=None, existing=False):
            me.edges.foreach_set("use_seam", seams)  # each unwrap starts from the mesh's own seams
            clean = [lay.density for lay in layouts if lay is not None and lay.overlap <= MAX_OVERLAP]
            layouts.append(_pack(obj, uv_name, geo, gap, label, unwrap, existing, max(clean, default=0.0)))

        for name, uv in sources:
            set_uv(me, uv_name, uv)
            add(f"the islands of {name}", existing=True)
        for angle in CHART_ANGLES:  # usually the best, so tried early: later ones may skip work
            add(f"charts grown to {np.degrees(angle):.0f} degrees", _unfold_charts(obj, uv_name, geo, seams, angle))
        add("Smart UV Project islands, unfolded", _unfold_smart(SMART_ANGLE))
        add("its marked seams" if seams.any() else "unwrapping it whole",
            lambda: bpy.ops.uv.unwrap(method='MINIMUM_STRETCH', margin=0.0))
    finally:
        if obj.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        me.edges.foreach_set("use_seam", seams)
        tools.use_uv_select_sync = sync
        _restore_flags(me, flags)

    layouts = [lay for lay in layouts if lay is not None and lay.density > 0.0]
    if not layouts:
        return None
    def score(lay):
        return lay.density * (EXISTING_BONUS if lay.existing else 1.0)

    clean = [lay for lay in layouts if lay.overlap <= MAX_OVERLAP]
    if clean:
        # Candidates were packed only to within COARSE: the best, and any close enough that
        # packing finer could put it ahead, are packed finer before one is chosen.
        top = max(score(lay) for lay in clean)
        for lay in [lay for lay in clean if score(lay) * COARSE ** 2 >= top]:
            packer = _Packer(lay.uv, geo, gap)
            finer = packer.pack(packer.scale_of(lay.uv), FINE)
            if finer is not None:
                done = lay._replace(uv=finer, density=geo.density(finer), coverage=float(geo.uv_area(finer).sum()))
                layouts[layouts.index(lay)] = clean[clean.index(lay)] = done
        best = max(clean, key=score)
    else:
        best = min(layouts, key=lambda lay: lay.overlap)
    tighter = _Packer(best.uv, geo, gap).search(best.uv, search)
    if tighter is not None:
        print(f"Bake UVs: {obj.name}: the search packed {best.label} from {best.coverage:.0%} "
              f"to {geo.uv_area(tighter).sum():.0%} of the texture")
        layouts[layouts.index(best)] = best = best._replace(
            uv=tighter, density=geo.density(tighter), coverage=float(geo.uv_area(tighter).sum()))
    set_uv(me, uv_name, best.uv)
    for lay in layouts:
        print(f"Bake UVs: {obj.name}: {lay.label}: {lay.coverage:.0%} of the texture, "
              f"density {lay.density:.4g}, overlap {lay.overlap:.1%}{'  <- used' if lay is best else ''}")
    return best
