"""Palette bake: color a big object with a tiny palette image instead of a texture.

Large objects with few colors (terrain, rocks, stylized props) waste a texture: most
pixels repeat a handful of colors, and at a sensible size each face gets only a few
pixels, so the bake comes out noisy. Game artists use a palette atlas instead: a
small image of color swatches, with each face's UVs moved onto the swatch of its
color. Recoloring a swatch recolors every face using it.

Here every swatch is a strip, STRIP_W x STRIP_H pixels:
- a flat strip is one palette color: a face whose corners all fit one color has
  all its UVs at the strip's centre;
- a gradient strip runs from one palette color to another: a face whose corners
  lie between two colors has each corner's UV placed along the strip where its
  color is, and the UVs interpolating across the face blend the two smoothly.

From the colors sampled at every face corner (by a bake to a color attribute, or
read from an earlier baked image):
1. Clean up: specks smoothed away (gradients: corner colors averaged with
   neighbouring vertices; flat: a face unlike all its neighbours takes theirs).
2. Palette: the colors grouped into `count` (k-means, weighted by surface area,
   in display sRGB so steps look even).
3. Strips: each face picks the strip that fits its corners best, flat strips
   preferred unless a gradient fits clearly better (GRADIENT_GAIN); only the
   MAX_GRADIENTS gradients covering the most surface are kept, and faces whose
   gradient was dropped pick again among those kept.
4. The image (sRGB, a few KB) and each corner's UV on it.
"""
from typing import NamedTuple

import numpy as np

STRIP_W, STRIP_H = 32, 8  # pixels per strip: tall enough that mipmaps don't mix neighbouring strips at once
PER_ROW = 8  # strips per row of the image (256 px wide)
MAX_GRADIENTS = 64
SPECK_TOLERANCE = 0.1  # a lone face takes its neighbours' color only if that is at most this much further off (sRGB 0-1)
GRADIENT_GAIN = 0.6  # a gradient is used only if its error is below this share of the best flat color's
FIT_SAMPLE = 200_000  # corners sampled to fit the palette on (all are assigned afterwards)


class Palette(NamedTuple):
    pixels: np.ndarray   # (height, width, 4) sRGB, for Image.pixels
    uv: np.ndarray       # (loops, 2)
    colors: int          # palette colors used
    gradients: int       # gradient strips used
    error: float         # typical color error, in 0-255 sRGB steps


def srgb(linear: np.ndarray) -> np.ndarray:
    x = np.clip(linear, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1 / 2.4) - 0.055)


class Mesh(NamedTuple):
    loop_face: np.ndarray
    loop_vert: np.ndarray
    loop_edge: np.ndarray
    face_area: np.ndarray
    edges: np.ndarray   # (edges, 2) vertex indices
    verts: int


def read_mesh(me) -> Mesh:
    nf, nl = len(me.polygons), len(me.loops)
    starts = np.empty(nf, np.int32)
    totals = np.empty(nf, np.int32)
    me.polygons.foreach_get("loop_start", starts)
    me.polygons.foreach_get("loop_total", totals)
    loop_face = np.empty(nl, np.int64)
    loop_face[np.repeat(starts, totals) + _ramp(totals)] = np.repeat(np.arange(nf), totals)
    loop_vert = np.empty(nl, np.int32)
    loop_edge = np.empty(nl, np.int32)
    me.loops.foreach_get("vertex_index", loop_vert)
    me.loops.foreach_get("edge_index", loop_edge)
    area = np.empty(nf, np.float32)
    me.polygons.foreach_get("area", area)
    edges = np.empty(len(me.edges) * 2, np.int32)
    me.edges.foreach_get("vertices", edges)
    return Mesh(loop_face, loop_vert, loop_edge, area.astype(np.float64), edges.reshape(-1, 2), len(me.vertices))


def _ramp(totals: np.ndarray) -> np.ndarray:
    """0, 1, .. totals[i]-1 for each i, concatenated."""
    ends = np.cumsum(totals)
    return np.arange(ends[-1] if len(ends) else 0) - np.repeat(ends - totals, totals)


def build(mesh: Mesh, corners: np.ndarray, count: int, gradients: bool, cleanup: int) -> Palette:
    """The palette image and UVs for these corner colors ((loops, 3), display sRGB 0-1)."""
    c = np.clip(corners.astype(np.float64), 0.0, 1.0)
    nf = len(mesh.face_area)
    face_corners = np.bincount(mesh.loop_face, minlength=nf).astype(np.float64)
    loop_weight = mesh.face_area[mesh.loop_face] / np.maximum(face_corners[mesh.loop_face], 1)

    if gradients:
        for _ in range(cleanup):
            c = _smooth(mesh, c)
        palette, _labels = _kmeans(c, loop_weight, count)
        strips, strip_of, t = _fit_strips(mesh, c, palette)
    else:
        face_color = np.stack([np.bincount(mesh.loop_face, c[:, i], nf) for i in range(3)], 1)
        face_color /= np.maximum(face_corners, 1)[:, None]
        palette, labels = _kmeans(face_color, mesh.face_area, count)
        for _ in range(cleanup):
            labels = _despeckle(mesh, labels, palette, face_color)
        used = np.unique(labels)
        strips = [(int(a), int(a)) for a in used]
        lookup = np.full(len(palette), -1)
        lookup[used] = np.arange(len(used))
        strip_of = lookup[labels]
        t = np.full(len(c), 0.5)

    # Error: each corner against the color its UV lands on.
    a = palette[[s[0] for s in strips]][strip_of[mesh.loop_face]]
    b = palette[[s[1] for s in strips]][strip_of[mesh.loop_face]]
    fit = a + t[:, None] * (b - a)
    err = np.sqrt(np.average(((c - fit) ** 2).sum(1), weights=loop_weight)) * 255 if len(c) else 0.0

    pixels, uv = _atlas(palette, strips, strip_of[mesh.loop_face], t)
    return Palette(pixels, uv, len({i for s in strips for i in s}), sum(a != b for a, b in strips), float(err))


# --- Clean up ---

def _smooth(mesh: Mesh, c: np.ndarray) -> np.ndarray:
    """Each corner halfway to the average color around its vertex and the vertices next to it."""
    v = mesh.loop_vert
    n = np.maximum(np.bincount(v, minlength=mesh.verts), 1)
    vert = np.stack([np.bincount(v, c[:, i], mesh.verts) for i in range(3)], 1) / n[:, None]
    e0, e1 = mesh.edges[:, 0], mesh.edges[:, 1]
    acc = vert.copy()
    for i in range(3):
        acc[:, i] += np.bincount(e0, vert[e1, i], mesh.verts) + np.bincount(e1, vert[e0, i], mesh.verts)
    deg = 1 + np.bincount(e0, minlength=mesh.verts) + np.bincount(e1, minlength=mesh.verts)
    return 0.5 * c + 0.5 * (acc / deg[:, None])[v]


def _face_pairs(mesh: Mesh):
    """Faces sharing an edge, as two arrays."""
    order = np.argsort(mesh.loop_edge, kind="stable")
    edge = mesh.loop_edge[order]
    face = mesh.loop_face[order]
    same = edge[1:] == edge[:-1]
    fa, fb = face[:-1][same], face[1:][same]
    keep = fa != fb
    return fa[keep], fb[keep]


def _despeckle(mesh: Mesh, labels: np.ndarray, palette: np.ndarray, face_color: np.ndarray) -> np.ndarray:
    """A face whose color no neighbour shares takes its neighbours' most common color, if that
    is near enough its own (within SPECK_TOLERANCE of the color it had)."""
    k = len(palette)
    fa, fb = _face_pairs(mesh)
    nf = len(labels)
    same = labels[fa] == labels[fb]
    shared = np.bincount(fa[same], minlength=nf) + np.bincount(fb[same], minlength=nf)
    has_neighbour = np.bincount(fa, minlength=nf) + np.bincount(fb, minlength=nf) > 0
    lone = (shared == 0) & has_neighbour
    if not lone.any():
        return labels
    face = np.concatenate([fa, fb])
    other = np.concatenate([labels[fb], labels[fa]])
    pick = lone[face]
    keys, counts = np.unique(face[pick] * k + other[pick], return_counts=True)
    faces, colors = keys // k, keys % k
    order = np.lexsort((-counts, faces))  # per face, the most common neighbour color first
    first = np.ones(len(order), bool)
    first[1:] = faces[order][1:] != faces[order][:-1]
    faces, colors = faces[order][first], colors[order][first]
    near = np.linalg.norm(face_color[faces] - palette[colors], axis=1) <= \
        np.linalg.norm(face_color[faces] - palette[labels[faces]], axis=1) + SPECK_TOLERANCE
    out = labels.copy()
    out[faces[near]] = colors[near]
    return out


# --- Palette ---

def _kmeans(x: np.ndarray, w: np.ndarray, k: int, iters: int = 30):
    """k colors fitting x (weighted by w), and each row's color: (palette, labels)."""
    rng = np.random.default_rng(0)  # the same palette every time
    w = np.maximum(w, 0) + 1e-12
    fit_x, fit_w = x, w
    if len(x) > FIT_SAMPLE:
        pick = rng.choice(len(x), FIT_SAMPLE, replace=False, p=w / w.sum())
        fit_x, fit_w = x[pick], np.ones(FIT_SAMPLE)
    k = max(1, min(k, len(np.unique(np.round(fit_x * 255), axis=0))))
    centers = [fit_x[rng.choice(len(fit_x), p=fit_w / fit_w.sum())]]
    d = ((fit_x - centers[0]) ** 2).sum(1)
    for _ in range(1, k):  # k-means++: each next center far from those chosen
        p = d * fit_w
        if p.sum() <= 0:
            break
        centers.append(fit_x[rng.choice(len(fit_x), p=p / p.sum())])
        d = np.minimum(d, ((fit_x - centers[-1]) ** 2).sum(1))
    centers = np.array(centers)
    for _ in range(iters):
        labels = _nearest(fit_x, centers)
        total = np.bincount(labels, fit_w, len(centers))
        new = np.stack([np.bincount(labels, fit_w * fit_x[:, i], len(centers)) for i in range(3)], 1)
        live = total > 0
        new = new[live] / total[live][:, None]
        if len(new) == len(centers) and np.abs(new - centers).max() < 1e-5:
            centers = new
            break
        centers = new
    labels = _nearest(x, centers)
    used = np.unique(labels)  # drop colors no row ended up with
    lookup = np.zeros(len(centers), np.int64)
    lookup[used] = np.arange(len(used))
    return centers[used], lookup[labels]


def _nearest(x: np.ndarray, centers: np.ndarray) -> np.ndarray:
    out = np.empty(len(x), np.int64)
    for s in range(0, len(x), 500_000):
        chunk = x[s:s + 500_000]
        out[s:s + 500_000] = ((chunk[:, None, :] - centers[None]) ** 2).sum(2).argmin(1)
    return out


# --- Strips ---

def _fit(c, loop_face, nf, palette, a, b):
    """Per face, how badly strip a -> b fits its corners, and each corner's place along it."""
    start = palette[a]
    span = palette[b] - start
    length = float(span @ span)
    t = np.clip((c - start) @ span / length, 0.0, 1.0) if length > 1e-12 else np.full(len(c), 0.5)
    r = c - start - t[:, None] * span
    return np.bincount(loop_face, (r * r).sum(1), nf), t


def _fit_strips(mesh: Mesh, c: np.ndarray, palette: np.ndarray):
    """The strips used, each face's strip and each corner's place along it."""
    nf, k = len(mesh.face_area), len(palette)
    flats = [(i, i) for i in range(k)]
    ramps = [(i, j) for i in range(k) for j in range(i + 1, k)]

    def best_of(candidates):
        best_err = np.full(nf, np.inf)
        best = np.zeros(nf, np.int64)
        for n, (a, b) in enumerate(candidates):
            err, _t = _fit(c, mesh.loop_face, nf, palette, a, b)
            if a != b:
                err = err / GRADIENT_GAIN
            better = err < best_err
            best_err[better] = err[better]
            best[better] = n
        return best

    strip = best_of(flats + ramps)
    # Keep the gradients covering the most surface; faces of the others choose again.
    cover = np.bincount(strip, mesh.face_area, len(flats) + len(ramps))[len(flats):]
    kept = [ramps[i] for i in np.argsort(-cover)[:MAX_GRADIENTS] if cover[i] > 0]
    candidates = flats + kept
    strip = best_of(candidates)
    used = np.unique(strip)
    lookup = np.zeros(len(candidates), np.int64)
    lookup[used] = np.arange(len(used))
    strips = [candidates[i] for i in used]
    strip = lookup[strip]

    a = np.array([s[0] for s in strips])[strip[mesh.loop_face]]
    b = np.array([s[1] for s in strips])[strip[mesh.loop_face]]
    start = palette[a]
    span = palette[b] - start
    length = (span * span).sum(1)
    flat = length < 1e-12
    t = np.where(flat, 0.5, np.clip(((c - start) * span).sum(1) / np.where(flat, 1.0, length), 0.0, 1.0))
    return strips, strip, t


def _atlas(palette: np.ndarray, strips, loop_strip: np.ndarray, t: np.ndarray):
    """The image holding the strips, and each corner's UV on it."""
    rows = -(-len(strips) // PER_ROW)
    width = STRIP_W * min(PER_ROW, _pow2(len(strips)))
    height = _pow2(rows * STRIP_H)
    pixels = np.zeros((height, width, 4))
    pixels[..., 3] = 1.0
    ramp = np.linspace(0.0, 1.0, STRIP_W)
    origin = np.zeros((len(strips), 2))
    for s, (a, b) in enumerate(strips):
        x0, y0 = (s % PER_ROW) * STRIP_W, (s // PER_ROW) * STRIP_H
        origin[s] = x0, y0
        row = palette[a] + ramp[:, None] * (palette[b] - palette[a])
        pixels[y0:y0 + STRIP_H, x0:x0 + STRIP_W, :3] = row[None]
    # Pixel centres hold the strip's ends exactly, so UVs between them blend linearly.
    u = (origin[loop_strip, 0] + 0.5 + t * (STRIP_W - 1)) / width
    v = (origin[loop_strip, 1] + STRIP_H / 2) / height
    return pixels, np.stack([u, v], 1)


def _pow2(n: int) -> int:
    return 1 << max(0, int(np.ceil(np.log2(max(n, 1)))))
