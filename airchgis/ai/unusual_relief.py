"""Unusual relief: an unsupervised, one-class model of the terrain of one area, read through several RVT views.

The method only re-analyses the measured terrain. It learns what the relief of this area usually looks like across
a few RVT views at the scale of the features sought, and gives each pixel a score: how far its combination of views
is from that usual relief. The most unusual places become "priorities to check". They are not sites: modern
features (drains, banks, buildings, ploughing) and data artefacts (tile seams, interpolation facets) can be unusual too.

Steps (all deterministic for a given input and seed):
1. RVT views at a radius matched to the target width W, plus two band-pass filters of the terrain.
2. Robust normalization of each layer, then standardization against its neighbourhood (window 8 s).
3. A Gaussian model (mean, covariance) of the usual relief, fitted on a random sample of the area with iterative
   trimming of the 10% most unusual pixels, so that features do not shape the model of "usual".
4. Score = Mahalanobis distance to that model, lightly smoothed; borders masked.
5. Priority areas = the most unusual share of the area (sensitivity), only where the score is also clearly high.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy as np
from scipy import ndimage

from airchgis.enhance import metrics

# Sensitivity: the largest share of the area to check, and the minimum mean score of a priority area. A pixel can be
# part of an area only if it is among that share and its score is at least PIXEL_FLOOR. The floors were set on
# synthetic natural terrain (smooth hills) so that, at the default, natural terrain gives no priority area.
SENSITIVITY = {"low": (0.005, 8.0), "medium": (0.01, 7.5), "high": (0.02, 7.0)}
PIXEL_FLOOR = 5.5
DEFAULT_SEED = 0
MAX_SAMPLES = 200_000
TRIM = 0.9
TRIM_PASSES = 5
LOCAL_WINDOW = 8.0  # x s, neighbourhood used to standardize each view
SMOOTH = 0.5  # x s, smoothing of the score
MAX_AREAS = 50
LARGE_FACTOR = 3.0  # "also look for larger structures": second pass at 3 x the feature width
LARGE_OFFSET = 3.0  # the coarse pass has a heavier tail on natural relief (fewer, larger cells): it is lowered by this
# level surfaces such as lakes: tilt at a 15 m scale below WATER_TILT_DEG, elevation spread within WATER_BAND_M,
# connected over at least WATER_MIN_AREA_M2; a buffer of WATER_BUFFER_M is excluded around them
WATER_TILT_DEG = 0.4
WATER_BAND_M = 1.0
WATER_MIN_AREA_M2 = 5000.0
WATER_BUFFER_M = 5.0
EDGE_SHARE = 0.25  # an elongated area with more than this share in the edge band runs along the boundary: dropped
EDGE_M = 25.0  # width of the edge band from missing data, water and the raster border
EDGE_DROP = 0.5  # any area with more than this share in the edge band lies mostly in it: dropped
# geometry term: priority = unusualness x (1 + GEOMETRY_WEIGHT x g)
GEOMETRY_WEIGHT = 1.0
GEOMETRY = {"ring": 1.5, "hilltop bands": 1.5, "enclosure": 1.5, "line": 0.3, "compact": 0.0, "straight line": -0.2}
STRAIGHT_MIN_M = 80.0
STRAIGHT_TOL = 0.03
RING_RADII_M = (12.0, 200.0)
RING_HOLLOW = 0.7  # at least this share of the directions must be usual relief halfway to the centre
RING_TANGENT = 0.9  # |cos| between the line's normal and the direction to the centre (about 25 degrees of tolerance)
RING_BAND = 0.08  # radial tolerance as a share of the radius (ellipses up to about 0.85 axis ratio)
RING_PEAKS = 8  # vote-map peaks checked per radius
RING_Z = 6.0  # minimum strength of a ring centre, in robust standard deviations of the vote map
RING_COVERAGE = 0.3  # minimum share of the circle followed continuously by a line of unusual relief
RING_NULL = 100  # random circles per radius used for the site-adaptive threshold
RING_MARGIN = 0.10  # a ring must beat the most continuous random circle by this share of the circle
RING_ANGLES = 36
UNUSUAL_PIXEL = 3.5  # minimum score of a pixel that counts as unusual for the ring detector
RING_QUANTILE = 0.85  # ... and it must be in the top 15% of the fine-scale score
RING_MIN_UNUSUAL = 4.0  # mean score along a ring; rings are faint lines, their evidence is mostly the geometry
RING_MIN_EXCESS = 0.3  # share of the gap between the best random circle and a complete circle that a ring must close
RING_EDGE_SHARE = 0.1  # share of a ring allowed in the edge band
RING_SINGLE_EXCESS = 0.4  # a single ring (no concentric band) needs a little more evidence
RING_SMALL_M = 20.0  # single rings smaller than this radius need stronger evidence:
RING_SMALL_EXCESS = 0.5
RING_SMALL_UNUSUAL = 5.0
# concentric bands around a hilltop
HILL_MIN_PROM_M = 8.0  # a summit must stand this much above the median of a 100 m circle around it
HILL_MAX_SUMMITS = 20
HILL_ANGLES = 90
HILL_RMAX_M = 220.0
HILL_MAX_DROP_M = 40.0
HILL_MIN_DROP_M = 3.0  # levels closer to the top belong to the dome itself
HILL_LEVEL_STEP_M = 0.5
HILL_TREND_LEVELS = 6  # smoothing (in levels) of the hill's own shape, removed before looking for bands
HILL_MIN_DATA = 0.5  # share of directions with data at a level
HILL_NULL = 40  # random points used for the site-adaptive threshold
HILL_MIN_PERS = 0.6  # a band must be present in at least 60% of the directions...
HILL_MARGIN = 0.1  # ...and beat the best random point by this share
HILL_MIN_T = 5.0
HILL_MIN_SEPARATION_M = 1.5
HILL_MIN_UNUSUAL = 3.0  # floor of the unusualness used to rank bands that are faint in the per-cell score

# enclosures: closed outlines of any shape seen whole from their centre (oval, bullet, rounded rectangle) traced by lines
# of unusual relief
ENCL_LINKS_W = (2.0, 6.0)  # gaps bridged when grouping line pieces into one outline, in feature widths
ENCL_MIN_PIECE_M = 20.0  # line pieces shorter than this are not used to build outlines
ENCL_MIN_WIDTH_M = 30.0  # smaller closed forms are left to the ring detector
ENCL_MAX_LENGTH_M = 500.0
ENCL_MIN_RATIO = 0.3  # shorter / longer axis: thinner outlines are pairs of parallel lines, not enclosures
ENCL_BAND = 0.05  # tolerance across the outline as a share of its short axis
ENCL_HARMONICS = 4  # smoothness of the outline: ovals, bullets and rounded rectangles need about four
ENCL_COVERAGE = 0.75  # share of the outline followed continuously by a line of unusual relief
ENCL_SECTORS = 7  # the line must turn: followed in at least 7 of 8 directions of the outline
ENCL_NULL = 60  # random placements and rotations of the same outline used for the site-adaptive threshold
ENCL_MIN_EXCESS = 0.5  # share of the gap between the best random placement and a complete outline it must close
ENCL_CHECK = 12  # candidates checked against random placements
ENCL_REFINE_QUANTILE = 0.75  # once an enclosure is accepted, its outline follows weaker traces down to this share
ENCL_REFINE_STEPS = 6
ENCL_REFINE_FREE = False  # follow the traces directly (median of neighbouring directions) instead of a Fourier outline
ENCL_REFINE_TOL = 1.0  # how far (in outline bands) a direction may stand out from its neighbours: points and corners
ENCL_TIGHT = 0.6  # share of the grouped line pieces lying on the outline: the outline is made of them, not around them

# a line of unusual relief broken into pieces is one structure: pieces joined by unusual relief across gaps up to
# this many feature widths are merged when together they still form a line
MERGE_GAP_W = 1.0

FEATURES = (
    ("svf", "Sky-view factor"),
    ("pos_openness", "Positive openness"),
    ("neg_openness", "Negative openness"),
    ("slrm", "Local relief model"),
    ("slope", "Slope"),
    ("dog_small", "Small-scale relief"),
    ("dog_medium", "Medium-scale relief"),
)
# plain words for a view that is higher or lower than usual in a priority area
PHRASES = {
    "svf": ("more open to the sky", "more enclosed (less sky visible)"),
    "pos_openness": ("more convex", "less convex"),
    "neg_openness": ("more concave", "less concave"),
    "slrm": ("above the local trend", "below the local trend"),
    "slope": ("steeper", "flatter"),
    "dog_small": ("raised at small scale", "sunken at small scale"),
    "dog_medium": ("raised at medium scale", "sunken at medium scale"),
}
SETTINGS = Path(__file__).resolve().parent.parent / "data" / "rvt" / "settings"


def scales(res, width_m):
    """Gaussian scale s (cells) and RVT radius r (cells) for features of width W."""
    s = metrics.target_scale_px(width_m, res)
    r = int(np.clip(round(2.0 * width_m / res), 3, 40))
    return s, r


def _norm_conv(a, w, sigma):
    num = ndimage.gaussian_filter(a * w, sigma, mode="nearest")
    den = ndimage.gaussian_filter(w, sigma, mode="nearest")
    return num / np.maximum(den, 1e-6)


def rvt_feature_views(dem, res, width_m):
    """The RVT views used by the model, at radius r: sky-view factor, positive and negative openness, simple local
    relief model and slope. Returns (views dict, filled DTM, mask of missing cells)."""
    import rvt.vis

    filled, missing = metrics.finite_fill(dem)
    f = filled.astype(np.float32)
    _, r = scales(res, width_m)
    sv = rvt.vis.sky_view_factor(f, res, compute_svf=True, compute_opns=True, svf_r_max=r, svf_n_dir=16)
    neg = rvt.vis.sky_view_factor(-f, res, compute_svf=False, compute_opns=True, svf_r_max=r, svf_n_dir=16)
    views = {
        "svf": np.asarray(sv["svf"], dtype=np.float64),
        "pos_openness": np.asarray(sv["opns"], dtype=np.float64),
        "neg_openness": np.asarray(neg["opns"], dtype=np.float64),
        "slrm": np.asarray(rvt.vis.slrm(f, radius_cell=max(10, 2 * r)), dtype=np.float64),
        "slope": np.asarray(rvt.vis.slope_aspect(f, res, res, output_units="degree")["slope"], dtype=np.float64),
    }
    return views, filled, missing


def feature_stack(dem, res, width_m):
    """Per-pixel features (h, w, p), the valid mask (borders and missing cells excluded) and the raw SLRM."""
    s, r = scales(res, width_m)
    views, filled, missing = rvt_feature_views(dem, res, width_m)
    views["dog_small"] = ndimage.gaussian_filter(filled, s) - ndimage.gaussian_filter(filled, 3 * s)
    views["dog_medium"] = ndimage.gaussian_filter(filled, 2 * s) - ndimage.gaussian_filter(filled, 6 * s)
    margin = int(max(r, np.ceil(3 * s)))
    valid = ~missing
    if margin > 0:
        valid = ndimage.binary_erosion(valid, iterations=margin, border_value=0)
    if valid.sum() < 100:
        raise ValueError("The terrain is too small for this feature width: enlarge the area or reduce the width.")
    layers = []
    for key, _ in FEATURES:
        a = np.asarray(views[key], dtype=np.float64)
        a = np.where(valid & np.isfinite(a), a, np.nan)
        layers.append(np.nan_to_num(metrics.robust_normalize(a, clip=4.0)))
    return np.stack(layers, axis=-1), valid, views["slrm"]


def local_standardize(X, valid, res, width_m):
    """Each feature relative to its neighbourhood: removes slow changes of the natural landscape."""
    s, _ = scales(res, width_m)
    sigma = LOCAL_WINDOW * s
    w = valid.astype(np.float64)
    out = np.zeros_like(X)
    for i in range(X.shape[-1]):
        m = _norm_conv(X[..., i], w, sigma)
        d = X[..., i] - m
        v = _norm_conv(d * d, w, sigma)
        out[..., i] = np.where(valid, d / np.sqrt(v + 1e-6), 0.0)
    return out


def fit_usual(X, valid, seed=DEFAULT_SEED):
    """Mean and covariance of the usual relief, from a seeded random sample with iterative trimming."""
    p = X.shape[-1]
    pool = X[valid]
    rng = np.random.default_rng(seed)
    if pool.shape[0] > MAX_SAMPLES:
        pool = pool[rng.choice(pool.shape[0], MAX_SAMPLES, replace=False)]
    keep = np.ones(pool.shape[0], dtype=bool)
    for _ in range(TRIM_PASSES):
        mu = pool[keep].mean(axis=0)
        cov = np.cov(pool[keep].T) + 1e-6 * np.eye(p)
        ci = np.linalg.inv(cov)
        d = pool - mu
        q = np.einsum("ij,jk,ik->i", d, ci, d)
        keep = q <= np.quantile(q, TRIM)
    mu = pool[keep].mean(axis=0)
    cov = np.cov(pool[keep].T) + 1e-6 * np.eye(p)
    return mu, cov


def mahalanobis(X, mu, cov):
    """Distance d and per-feature contributions c_i = z_i (C^-1 z)_i, which sum to d^2."""
    ci = np.linalg.inv(cov)
    z = X - mu
    v = z @ ci.T
    contrib = z * v
    d = np.sqrt(np.maximum(contrib.sum(axis=-1), 0.0))
    return d, contrib, z


def _area_shape(rows, cols, res):
    if rows.size < 3:
        return res * max(1, rows.size), res, 0.0
    c = np.cov(np.vstack([cols, -rows]).astype(np.float64)) + 1e-9 * np.eye(2)
    vals, vecs = np.linalg.eigh(c)
    length = 4.0 * np.sqrt(vals[1]) * res
    width = 4.0 * np.sqrt(max(vals[0], 0.0)) * res
    vx, vy = vecs[:, 1]
    bearing = float(np.degrees(np.arctan2(vx, vy)) % 180.0)
    return float(max(length, res)), float(max(width, res)), bearing


def _describe(area, res):
    kind = area.get("kind") or ("line" if area["length_m"] >= 3 * area["width_m"] else "compact")
    form = "raised" if area["relief_m"] > 0 else "sunken"
    linear = kind in ("line", "straight line")
    size = (f"about {area['length_m']:.0f} m long and {area['width_m']:.0f} m wide" if linear
            else f"about {area['length_m']:.0f} × {area['width_m']:.0f} m")
    drivers = " and ".join(d["phrase"] for d in area["drivers"][:2])
    shape = {"line": "curved line", "straight line": "straight line"}.get(kind, "compact form")
    text = f"A {form} {shape}, {size}" + (f": {drivers} than the surrounding terrain." if drivers else ".")
    if kind == "straight line":
        text += " Long and straight: often a modern road, track, drain or field boundary, ranked lower."
    if area.get("near_edge"):
        text += " Near the edge of the data: check for artefacts."
    return text


def _classify_shape(rr, cc, res, length, width, width_m):
    """Kind of a priority area from its geometry: a curved line, a straight line or a compact form. Straight lines
    are measured by the largest offset of the area's centre line from a straight axis."""
    if length < 3 * width or length < 4 * width_m:
        return "compact", 0.0, 0.0
    pts = np.vstack([cc, -rr]).astype(np.float64)
    pts -= pts.mean(axis=1, keepdims=True)
    _, vecs = np.linalg.eigh(np.cov(pts) + 1e-9 * np.eye(2))
    along, across = vecs[:, 1] @ pts, vecs[:, 0] @ pts
    bins = np.linspace(along.min(), along.max() + 1e-9, 7)
    idx = np.digitize(along, bins) - 1
    offs = [across[idx == b].mean() for b in range(6) if np.any(idx == b)]
    dev = float((max(offs) - min(offs)) * res) if offs else 0.0
    if length >= STRAIGHT_MIN_M and dev <= max(3.0, STRAIGHT_TOL * length):
        return "straight line", GEOMETRY["straight line"], dev
    return "line", GEOMETRY["line"], dev


def priority_areas(score, valid, contrib, z, slrm, res, width_m, transform=None, sensitivity="medium", edge_band=None):
    """Label the priority areas and describe each one in plain words."""
    share, area_floor = SENSITIVITY[sensitivity]
    floor = PIXEL_FLOOR
    vals = score[valid & np.isfinite(score)]
    cut = max(float(np.quantile(vals, 1.0 - share)), floor) if vals.size else np.inf
    cand = valid & np.isfinite(score) & (score >= cut)
    labels, n = ndimage.label(cand, structure=np.ones((3, 3), dtype=bool))
    min_px = max(4, int(round(0.5 * (width_m / res) ** 2)))
    areas = []
    n_edge = 0
    if n:
        idx = np.arange(1, n + 1)
        sizes = ndimage.sum(cand, labels, idx)
        means = ndimage.mean(score, labels, idx)
        peaks = ndimage.maximum(score, labels, idx)
        on_edge = (ndimage.mean(edge_band.astype(np.float64), labels, idx) if edge_band is not None
                   else np.zeros(n))
        def hugs_edge(i):
            # an area is a likely edge artefact if it lies mostly in the edge strip, or if it is a line running
            # inside the strip (along the boundary); a compact, well-formed area just touching the strip is kept
            if on_edge[i] > EDGE_DROP:
                return True
            if on_edge[i] <= EDGE_SHARE:
                return False
            rr_, cc_ = np.nonzero(labels == idx[i])
            length_, width_, _ = _area_shape(rr_, cc_, res)
            return length_ >= 3 * width_

        big = [i for i in range(n) if sizes[i] >= min_px and means[i] >= area_floor]
        dropped = {i for i in big if hugs_edge(i)}
        n_edge = len(dropped)
        order = [i for i in np.argsort(-means) if sizes[i] >= min_px and means[i] >= area_floor and i not in dropped]
        keep = np.zeros(n + 1, dtype=bool)
        names = dict(FEATURES)
        for rank, i in enumerate(order, 1):
            lab = int(idx[i])
            keep[lab] = True
            if rank > MAX_AREAS:
                continue
            rr, cc = np.nonzero(labels == lab)
            length, width, bearing = _area_shape(rr, cc, res)
            c_mean = contrib[rr, cc].mean(axis=0)
            # direction of each view: inside the area against a ring of width W around it
            pad = max(2, int(round(width_m / res)))
            r0, c0 = max(0, rr.min() - pad - 1), max(0, cc.min() - pad - 1)
            r1, c1 = min(labels.shape[0], rr.max() + pad + 2), min(labels.shape[1], cc.max() + pad + 2)
            inside = labels[r0:r1, c0:c1] == lab
            ring = (ndimage.binary_dilation(inside, iterations=pad) & ~ndimage.binary_dilation(inside, iterations=1)
                    & valid[r0:r1, c0:c1])
            win = z[r0:r1, c0:c1]
            z_mean = (win[inside].mean(axis=0) - (win[ring].mean(axis=0) if ring.any() else 0.0))
            total = float(np.clip(c_mean, 0, None).sum()) or 1.0
            drivers = []
            for k in np.argsort(-c_mean)[:3]:
                if c_mean[k] <= 0:
                    continue
                key = FEATURES[k][0]
                drivers.append({"view": names[key], "share": round(float(c_mean[k]) / total, 2),
                                "phrase": PHRASES[key][0 if z_mean[k] > 0 else 1]})
            row, col = float(rr.mean()), float(cc.mean())
            kind, geom, dev = _classify_shape(rr, cc, res, length, width, width_m)
            area = {"id": rank, "row": row, "col": col, "pixels": int(rr.size), "area_m2": float(rr.size * res * res),
                    "mean_score": float(means[i]), "peak_score": float(peaks[i]), "length_m": length, "width_m": width,
                    "bearing_deg": bearing, "relief_m": float(np.nanmean(slrm[rr, cc])), "drivers": drivers,
                    "bbox": [int(rr.min()), int(cc.min()), int(rr.max()), int(cc.max())], "kind": kind,
                    "geometry": geom, "axis_offset_m": dev, "label": lab, "near_edge": bool(on_edge[i] > 0)}
            if transform is not None:
                x, y = transform * (col + 0.5, row + 0.5)
                area["x"], area["y"] = float(x), float(y)
            area["note"] = _describe(area, res)
            areas.append(area)
        labels = np.where(keep[labels], labels, 0)
        # renumber so that area ids follow the ranking
        remap = np.zeros(n + 1, dtype=np.int32)
        for rank, i in enumerate(order, 1):
            remap[int(idx[i])] = rank
        labels = remap[labels]
    flagged = float((labels > 0)[valid].mean()) if valid.any() else 0.0
    return labels.astype(np.int32), areas, {"share": share, "pixel_floor": floor, "area_floor": area_floor,
                                            "cut": float(cut), "flagged_share": flagged, "min_area_px": min_px,
                                            "edge_areas_dropped": int(n_edge)}


def _unusual_relief_single(dem, res, width_m, sensitivity="medium", seed=DEFAULT_SEED, transform=None):
    """First version, one scale and no masks; kept for comparison in the evaluation."""
    """Run the whole method on a terrain array. Returns the score, the priority labels, the areas and a report."""
    if sensitivity not in SENSITIVITY:
        raise ValueError(f"Sensitivity must be one of {', '.join(SENSITIVITY)}.")
    dem = np.asarray(dem, dtype=np.float64)
    X, valid, slrm = feature_stack(dem, res, width_m)
    XL = local_standardize(X, valid, res, width_m)
    mu, cov = fit_usual(XL, valid, seed=seed)
    d, contrib, z = mahalanobis(XL, mu, cov)
    s, _ = scales(res, width_m)
    score = _norm_conv(np.where(valid, d, 0.0), valid.astype(np.float64), SMOOTH * s)
    score = np.where(valid, score, np.nan).astype(np.float32)
    # area descriptions compare the robustly normalized views (same direction as the raw RVT values) with their ring
    labels, areas, stats = priority_areas(score, valid, contrib, X, slrm, res, width_m, transform, sensitivity)
    report = {
        "method": "Unusual relief (one-class Gaussian model of the local terrain over RVT views)",
        "target_width_m": float(width_m), "cell_m": float(res), "sensitivity": sensitivity, "seed": int(seed),
        "views": [n for _, n in FEATURES], "scale_cells": float(s), "rvt_radius_cells": scales(res, width_m)[1],
        "valid_share": float(valid.mean()), **stats, "n_areas": int(labels.max()),
        "model": {"mean": [float(v) for v in mu], "covariance": np.round(cov, 6).tolist()},
    }
    report["note"] = summary_sentence(report)
    return score, labels, areas, report


def water_mask(dem, res, tilt_deg=WATER_TILT_DEG, band_m=WATER_BAND_M, min_area_m2=WATER_MIN_AREA_M2):
    """Level surfaces such as lakes or the sea: large connected areas whose tilt at a 15 m scale is almost zero and
    whose elevation stays within a narrow band. Gently sloping fields are kept because they tilt."""
    filled, missing = metrics.finite_fill(dem)
    g = ndimage.gaussian_filter(filled, max(1.0, 15.0 / res))
    gy, gx = np.gradient(g, res)
    cand = (np.degrees(np.arctan(np.hypot(gx, gy))) < tilt_deg) & ~missing
    lab, n = ndimage.label(cand)
    water = np.zeros(np.shape(dem), dtype=bool)
    if not n:
        return water
    min_px = min_area_m2 / (res * res)
    sizes = ndimage.sum(cand, lab, np.arange(1, n + 1))
    for i, sl in enumerate(ndimage.find_objects(lab), 1):
        if sl is None or sizes[i - 1] < min_px:
            continue
        m = lab[sl] == i
        v = filled[sl][m]
        if np.percentile(v, 98) - np.percentile(v, 2) <= band_m:
            water[sl] |= m
            # grow the water body up to its shore: neighbouring cells at the same level, within 40 m
            level = float(np.median(v))
            reach = int(round(40.0 / res))
            r0, r1 = max(0, sl[0].start - reach), min(water.shape[0], sl[0].stop + reach)
            c0, c1 = max(0, sl[1].start - reach), min(water.shape[1], sl[1].stop + reach)
            seed_ = np.zeros((r1 - r0, c1 - c0), dtype=bool)
            seed_[sl[0].start - r0: sl[0].stop - r0, sl[1].start - c0: sl[1].stop - c0] = m
            same = (np.abs(filled[r0:r1, c0:c1] - level) <= band_m / 2) & ~missing[r0:r1, c0:c1]
            near = ndimage.binary_dilation(seed_, iterations=reach)
            water[r0:r1, c0:c1] |= ndimage.binary_propagation(seed_, mask=(same & near) | seed_)
    return ndimage.binary_fill_holes(water) & ~missing


def _block_mean(a, f):
    h, w = (a.shape[0] // f) * f, (a.shape[1] // f) * f
    blk = a[:h, :w].reshape(h // f, f, w // f, f)
    with np.errstate(invalid="ignore"):
        cnt = np.isfinite(blk).sum(axis=(1, 3))
        out = np.nansum(blk, axis=(1, 3)) / np.maximum(cnt, 1)
    out[cnt < f * f / 2] = np.nan
    return out


def _upsample(a, f, shape):
    big = np.repeat(np.repeat(a, f, axis=0), f, axis=1)
    out = np.full(shape, np.nan, dtype=big.dtype)
    h, w = min(shape[0], big.shape[0]), min(shape[1], big.shape[1])
    out[:h, :w] = big[:h, :w]
    return out


def _score_at(dem, res, width_m, seed):
    X, valid, slrm = feature_stack(dem, res, width_m)
    XL = local_standardize(X, valid, res, width_m)
    mu, cov = fit_usual(XL, valid, seed=seed)
    d, contrib, _ = mahalanobis(XL, mu, cov)
    s, _ = scales(res, width_m)
    score = _norm_conv(np.where(valid, d, 0.0), valid.astype(np.float64), SMOOTH * s)
    return np.where(valid, score, np.nan), valid, contrib, X, slrm, (mu, cov)


def _drivers(mask, around, contrib, X):
    names = dict(FEATURES)
    c_mean = contrib[mask].mean(axis=0)
    z_mean = X[mask].mean(axis=0) - (X[around].mean(axis=0) if around.any() else 0.0)
    total = float(np.clip(c_mean, 0, None).sum()) or 1.0
    out = []
    for k in np.argsort(-c_mean)[:3]:
        if c_mean[k] <= 0:
            continue
        key = FEATURES[k][0]
        out.append({"view": names[key], "share": round(float(c_mean[k]) / total, 2),
                    "phrase": PHRASES[key][0 if z_mean[k] > 0 else 1]})
    return out


def _n_angles(radius, band):
    return int(np.clip(2 * np.pi * radius / max(1.0, 1.5 * band), RING_ANGLES, 240))


def _circle_samples(r0, c0, radius, band, shape, n=RING_ANGLES):
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    offs = np.arange(-band, band + 1)
    rr = np.rint(r0 + (radius + offs[None, :]) * np.cos(ang)[:, None]).astype(int)
    cc = np.rint(c0 + (radius + offs[None, :]) * np.sin(ang)[:, None]).astype(int)
    inb = (rr >= 0) & (rr < shape[0]) & (cc >= 0) & (cc < shape[1])
    return np.clip(rr, 0, shape[0] - 1), np.clip(cc, 0, shape[1] - 1), inb


def _ring_coverage(S, valid, edge, r0, c0, radius, band, u, normal=None):
    """Share of the 36 directions with data, share of those crossed by unusual relief running along the circle,
    their mean score, and the share of the circle in the edge band."""
    n = _n_angles(radius, band)
    rr, cc, inb = _circle_samples(r0, c0, radius, band, S.shape, n)
    ok = inb & valid[rr, cc]
    has = ok.sum(axis=1) >= max(1, ok.shape[1] // 2)
    sv = np.where(ok, S[rr, cc], -np.inf)
    if normal is not None:
        # the line of unusual relief must run along the circle: its normal points to the centre
        ang = np.linspace(0, 2 * np.pi, n, endpoint=False)[:, None]
        along = np.abs(np.cos(normal[rr, cc] - ang)) >= RING_TANGENT
        sv = np.where(along, sv, -np.inf)
    vals = sv.max(axis=1)
    off = sv.argmax(axis=1)
    hit = has & (vals >= u)
    inside = float(has.mean())
    # continuity: neighbouring directions both crossed by the same line (similar distance from the centre)
    nxt = np.roll(np.arange(n), -1)
    cont = hit & hit[nxt] & (np.abs(off - off[nxt]) <= max(1, band))
    cover = float(cont.sum() / max(1, has.sum()))
    mean = float(vals[hit].mean()) if hit.any() else 0.0
    on_edge = float((edge[rr, cc] & inb).any(axis=1)[has].mean()) if has.any() else 1.0
    # a ring is hollow: halfway to the centre the relief must be mostly usual
    ri, ci, inb_i = _circle_samples(r0, c0, 0.5 * radius, 0, S.shape, RING_ANGLES)
    ok_i = inb_i[:, 0] & valid[ri[:, 0], ci[:, 0]]
    hollow = 1.0 - float((S[ri[:, 0], ci[:, 0]][ok_i] >= u).mean()) if ok_i.any() else 0.0
    if hollow < RING_HOLLOW:
        cover = 0.0
    return inside, cover, mean, on_edge


def detect_rings(score, valid, edge, res, width_m, seed=DEFAULT_SEED):
    """Rings, arcs and concentric bands of unusual relief. Every unusual pixel lying on a line of unusual relief votes
    for the points at distance R on both sides, across the line; a ring makes the votes meet at its centre. Centres
    are then checked by walking around the circle: the relief must be unusual along at least half of it."""
    h, w = score.shape
    s, _ = scales(res, width_m)
    S = np.where(valid, score, 0.0).astype(np.float64)
    vals = score[valid]
    if vals.size < 100:
        return []
    u = max(float(np.quantile(vals, RING_QUANTILE)), UNUSUAL_PIXEL)
    sig = max(1.0, s)
    hrr = ndimage.gaussian_filter(S, sig, order=(2, 0))
    hcc = ndimage.gaussian_filter(S, sig, order=(0, 2))
    hrc = ndimage.gaussian_filter(S, sig, order=(1, 1))
    lam_min = (hrr + hcc) / 2 - np.sqrt(((hrr - hcc) / 2) ** 2 + hrc ** 2)
    theta = 0.5 * np.arctan2(2 * hrc, hrr - hcc) + np.pi / 2
    vr, vc = np.nonzero(valid & (S >= u) & (lam_min < 0))
    if vr.size < 20:
        return []
    if vr.size > 300_000:
        pick = np.random.default_rng(seed).choice(vr.size, 300_000, replace=False)
        vr, vc = vr[pick], vc[pick]
    wv = S[vr, vc] - u + 1.0
    dr, dc = np.cos(theta[vr, vc]), np.sin(theta[vr, vc])
    rmin = RING_RADII_M[0] / res
    rmax = min(RING_RADII_M[1] / res, 0.45 * min(h, w))
    if rmax <= rmin:
        return []
    radii = np.geomspace(rmin, rmax, 24)
    # candidate centres: the strongest vote peaks of each radius separately, so that small rings are not hidden by
    # the votes of long lines at large radii
    candidates = []
    for k, radius in enumerate(radii):
        acc = np.zeros((h, w))
        for sign in (1.0, -1.0):
            rr = np.rint(vr + sign * radius * dr).astype(int)
            cc = np.rint(vc + sign * radius * dc).astype(int)
            ok = (rr >= 0) & (rr < h) & (cc >= 0) & (cc < w)
            np.add.at(acc, (rr[ok], cc[ok]), wv[ok])
        acc = ndimage.gaussian_filter(acc, max(1.0, 0.08 * radius))
        ref = acc[valid]
        med = float(np.median(ref))
        mad = 1.4826 * float(np.median(np.abs(ref - med))) or 1e-9
        z = (acc - med) / mad
        pk = (acc == ndimage.maximum_filter(acc, size=int(max(3, radius)) | 1)) & (z >= RING_Z) & valid
        pr, pc = np.nonzero(pk)
        for i in np.argsort(-z[pr, pc])[:RING_PEAKS]:
            candidates.append((float(z[pr[i], pc[i]]), int(pr[i]), int(pc[i]), k))
    candidates.sort(reverse=True)
    band = int(max(2, round(0.6 * width_m / res)))
    # site-adaptive threshold: a ring must be more continuous than every one of RING_NULL random circles of the
    # same size drawn on this terrain
    def best_fit(r0, c0, radius, b):
        # the same small search around the centre for candidates and for random circles, so the test is fair
        step = max(1, int(round(0.06 * radius)))
        best_c = None
        for dr in (-step, 0, step):
            for dc in (-step, 0, step):
                res_ = _ring_coverage(S, valid, edge, r0 + dr, c0 + dc, radius, b, u, theta)
                if best_c is None or res_[1] > best_c[0][1]:
                    best_c = (res_, r0 + dr, c0 + dc)
        return best_c

    rng = np.random.default_rng(seed)
    vr_all, vc_all = np.nonzero(valid)
    threshold, nullmax = {}, {}
    for radius in radii:
        b = int(max(band, round(RING_BAND * radius)))
        if radius < 2.5 * b:
            continue
        null = []
        for j in rng.choice(vr_all.size, min(vr_all.size, RING_NULL * 3), replace=False):
            (ins, cov, _, _), _, _ = best_fit(int(vr_all[j]), int(vc_all[j]), radius, b)
            if ins >= 0.7:
                null.append(cov)
            if len(null) >= RING_NULL:
                break
        nullmax[radius] = max(null) if null else 0.0
        threshold[radius] = max(RING_COVERAGE, nullmax[radius] + RING_MARGIN)
    rings = []

    def passes(r0, c0, radius):
        if radius not in threshold:
            return None
        b = int(max(band, round(RING_BAND * radius)))
        (inside, cover, mean, on_edge), rc, cc_ = best_fit(r0, c0, radius, b)
        if inside >= 0.7 and cover >= threshold[radius] and on_edge <= RING_EDGE_SHARE:
            return (radius, cover, mean, b, rc, cc_)
        return None

    for zval, r0, c0, k in candidates:
        if any(np.hypot(r0 - q["row"], c0 - q["col"]) < 0.3 * max(radii[k], q["radius_px"])
               and max(radii[k], q["radius_px"]) / min(radii[k], q["radius_px"]) < 1.5 for q in rings):
            continue
        first = [p for p in (passes(r0, c0, radii[j]) for j in (k - 1, k, k + 1) if 0 <= j < len(radii)) if p]
        if not first:
            continue
        r0, c0 = max(first, key=lambda t: t[1])[4:6]
        found = [p for p in (passes(r0, c0, radius) for radius in radii) if p]
        if not found:
            continue
        r0, c0 = max(found, key=lambda t: t[1])[4:6]
        found = [f_[:4] for f_ in found]
        top = max(found, key=lambda t: (t[1], t[2]))
        found = [f_ for f_ in found if top[0] / 3.0 <= f_[0] <= top[0] * 3.0]
        # merge neighbouring radii into bands: keep the best-covered radius of each run
        bands, run = [], [found[0]]
        for f_ in found[1:]:
            if f_[0] - run[-1][0] <= max(run[-1][3], 2) * 1.5 + 1:
                run.append(f_)
            else:
                bands.append(max(run, key=lambda t: (t[1], t[2])))
                run = [f_]
        bands.append(max(run, key=lambda t: (t[1], t[2])))
        main = max(bands, key=lambda t: (t[1], t[2]))
        outer = max(t[0] for t in bands)
        if any(np.hypot(r0 - q["row"], c0 - q["col"]) < 0.3 * max(main[0], q["radius_px"])
               and max(main[0], q["radius_px"]) / min(main[0], q["radius_px"]) < 1.5 for q in rings):
            continue
        # how far the ring beats the most continuous random circle of the same size (0 = equal, 1 = complete circle)
        excess = max(0.0, (main[1] - nullmax[main[0]]) / max(1e-6, 1.0 - nullmax[main[0]]))
        rings.append({"row": float(r0), "col": float(c0), "radius_px": float(main[0]), "outer_px": float(outer),
                      "coverage": float(main[1]), "excess": float(excess), "random_best": float(nullmax[main[0]]),
                      "unusual": float(np.mean([t[2] for t in bands])),
                      "bands": [(float(t[0]), int(t[3])) for t in bands], "z": float(zval), "u": u})
    # one structure, one ring: drop rings that overlap a stronger one
    kept = []
    for q in sorted(rings, key=lambda t: -(t["excess"] + 0.25 * len(t["bands"]))):
        if any(np.hypot(q["row"] - p["row"], q["col"] - p["col"]) < max(q["outer_px"], p["outer_px"])
               and max(q["radius_px"], p["radius_px"]) / min(q["radius_px"], p["radius_px"]) < 3.0 for p in kept):
            continue
        kept.append(q)
    return kept


def _ring_masks(ring, shape, S, u):
    yy, xx = np.ogrid[:shape[0], :shape[1]]
    dist = np.hypot(yy - ring["row"], xx - ring["col"])
    line = np.zeros(shape, dtype=bool)
    hit = np.zeros(shape, dtype=bool)
    around = np.zeros(shape, dtype=bool)
    for radius, b in ring["bands"]:
        line |= np.abs(dist - radius) <= 1.0
        near = np.abs(dist - radius) <= b
        hit |= near & (S >= u)
        around |= (np.abs(dist - radius) <= 3 * b) & ~near
    return line, hit, around


def _outline(pts, step=1.0, sectors=72):
    """Closed outline traced by a group of line pixels (rows, cols): in each of `sectors` directions around their
    centre, the median distance of the pixels, so that short spurs leaving the outline are ignored; then a smooth
    radius (ENCL_HARMONICS harmonics) fitted to those directions, which also bridges the directions without pixels. Returns points about every `step` cells in (col, row) order,
    their outward unit normals and the enclosed area in cells."""
    r0, c0 = pts[:, 0].mean(), pts[:, 1].mean()
    ang = np.arctan2(pts[:, 1] - c0, pts[:, 0] - r0)
    dist = np.hypot(pts[:, 0] - r0, pts[:, 1] - c0)
    k = ((ang + np.pi) / (2 * np.pi) * sectors).astype(int) % sectors
    rad = np.full(sectors, np.nan)
    for i in range(sectors):
        if (k == i).any():
            rad[i] = np.median(dist[k == i])
    have = np.isfinite(rad)
    if have.sum() < sectors // 3:
        raise ValueError("too few directions")
    idx = np.arange(sectors)
    a = -np.pi + (idx + 0.5) / sectors * 2 * np.pi
    # a smooth outline: the radius as a short Fourier series fitted to the directions with pixels, so that the outline
    # cannot bend around every piece of line (walls and ditches run smoothly; a tangle of gullies and tracks does not)
    basis = np.column_stack([np.ones(sectors)] + [f(h * a) for h in range(1, ENCL_HARMONICS + 1)
                                                  for f in (np.cos, np.sin)])
    coef, *_ = np.linalg.lstsq(basis[have], rad[have], rcond=None)
    rad = basis @ coef
    if (rad <= 1).any():
        raise ValueError("outline through its centre")
    rows, cols = r0 + rad * np.cos(a), c0 + rad * np.sin(a)
    out = []
    for i in range(sectors):
        j = (i + 1) % sectors
        n = max(1, int(np.ceil(np.hypot(rows[j] - rows[i], cols[j] - cols[i]) / step)))
        t = np.arange(n) / n
        out.append(np.stack([cols[i] + t * (cols[j] - cols[i]), rows[i] + t * (rows[j] - rows[i])], 1))
    xy = np.vstack(out)
    tan = np.roll(xy, -1, axis=0) - np.roll(xy, 1, axis=0)
    nrm = np.stack([tan[:, 1], -tan[:, 0]], 1)
    nrm /= np.maximum(np.hypot(nrm[:, 0], nrm[:, 1]), 1e-9)[:, None]
    outward = ((xy - [c0, r0]) * nrm).sum(axis=1)
    nrm[outward < 0] *= -1
    area = 0.5 * abs(float(np.dot(xy[:, 0], np.roll(xy[:, 1], 1)) - np.dot(xy[:, 1], np.roll(xy[:, 0], 1))))
    return xy, nrm, area


def _outline_coverage(L, valid, edge, xy, nrm, band):
    """Share of the outline (with data) followed continuously by unusual relief, the number of its 8 directions
    followed, the share with data and the share in the edge band."""
    h, w = L.shape
    offs = np.arange(-band, band + 1)
    xs = np.rint(xy[:, 0][:, None] - offs[None] * nrm[:, 0][:, None]).astype(int)
    ys = np.rint(xy[:, 1][:, None] - offs[None] * nrm[:, 1][:, None]).astype(int)
    inb = (xs >= 0) & (xs < w) & (ys >= 0) & (ys < h)
    xs, ys = np.clip(xs, 0, w - 1), np.clip(ys, 0, h - 1)
    ok = inb & valid[ys, xs]
    has = ok.sum(axis=1) >= max(1, ok.shape[1] // 2)
    hit = (ok & L[ys, xs]).any(axis=1) & has
    cont = hit & np.roll(hit, -1)
    cover = float(cont.sum() / max(1, has.sum()))
    sector = ((np.degrees(np.arctan2(nrm[:, 1], nrm[:, 0])) + 382.5) % 360 // 45).astype(int)
    turned = sum(1 for k in range(8) if (sector == k).any() and cont[sector == k].mean() >= 0.5)
    on_edge = float((edge[ys, xs] & inb).any(axis=1)[has].mean()) if has.any() else 1.0
    return cover, turned, float(has.mean()), on_edge


def detect_enclosures(score, valid, edge, res, width_m, seed=DEFAULT_SEED):
    """Closed outlines of any shape traced by lines of unusual relief: the walls or ditches of an enclosed
    settlement, a fort or a field. Pieces of unusual line are grouped across small gaps; the outline traced by each
    group around its centre must be followed by unusual relief along most of its length and in nearly every direction, be hollow, and
    beat every one of ENCL_NULL random placements and rotations of the same outline on this terrain."""
    vals = score[valid]
    if vals.size < 100:
        return []
    u = max(float(np.quantile(vals, RING_QUANTILE)), UNUSUAL_PIXEL)
    L = valid & np.isfinite(score) & (score >= u)
    lab, n = ndimage.label(L, structure=np.ones((3, 3), dtype=bool))
    if not n:
        return []
    objs = ndimage.find_objects(lab)
    pieces = [i for i, sl in enumerate(objs, 1)
              if max(sl[0].stop - sl[0].start, sl[1].stop - sl[1].start) * res >= ENCL_MIN_PIECE_M]
    if not pieces:
        return []
    used = np.isin(lab, pieces)
    groups = {(i,) for i in pieces}
    for k in ENCL_LINKS_W:
        g = max(1, int(round(k * width_m / res / 2)))
        cl, _ = ndimage.label(ndimage.binary_dilation(used, iterations=g), structure=np.ones((3, 3), dtype=bool))
        members = {}
        for i in pieces:
            sl = objs[i - 1]
            members.setdefault(int(cl[sl][lab[sl] == i][0]), []).append(i)
        groups |= {tuple(sorted(v)) for v in members.values() if len(v) > 1}
    cands = []
    for grp in sorted(groups):
        rr, cc = [], []
        for i in grp:
            sl = objs[i - 1]
            r, c = np.nonzero(lab[sl] == i)
            rr.append(r + sl[0].start)
            cc.append(c + sl[1].start)
        rr, cc = np.concatenate(rr), np.concatenate(cc)
        vals_ = np.linalg.eigvalsh(np.cov(np.vstack([cc, rr]).astype(np.float64)) + 1e-9 * np.eye(2))
        length, width = 4 * np.sqrt(vals_[1]) * res, 4 * np.sqrt(max(vals_[0], 0.0)) * res
        if width < ENCL_MIN_WIDTH_M or length > ENCL_MAX_LENGTH_M or width < ENCL_MIN_RATIO * length:
            continue
        try:
            xy, nrm, area = _outline(np.stack([rr, cc], 1).astype(np.float64))
        except Exception:  # degenerate (collinear) group
            continue
        band = int(max(2, round(0.6 * width_m / res), round(ENCL_BAND * width / res)))
        cover, turned, inside, on_edge = _outline_coverage(L, valid, edge, xy, nrm, band)
        if inside < 0.7 or on_edge > RING_EDGE_SHARE or cover < ENCL_COVERAGE or turned < ENCL_SECTORS:
            continue
        ring_px = np.zeros(L.shape, dtype=bool)
        ring_px[np.clip(np.rint(xy[:, 1]).astype(int), 0, L.shape[0] - 1),
                np.clip(np.rint(xy[:, 0]).astype(int), 0, L.shape[1] - 1)] = True
        on_line = ndimage.distance_transform_edt(~ring_px)[rr, cc] <= 2 * band
        tight = float(on_line.mean())
        if tight < ENCL_TIGHT:
            continue
        cy, cx = float(xy[:, 1].mean()), float(xy[:, 0].mean())
        hr = np.clip(np.rint(cy + 0.5 * (xy[:, 1] - cy)).astype(int), 0, L.shape[0] - 1)
        hc = np.clip(np.rint(cx + 0.5 * (xy[:, 0] - cx)).astype(int), 0, L.shape[1] - 1)
        ok = valid[hr, hc]
        hollow = 1.0 - float(L[hr, hc][ok].mean()) if ok.any() else 0.0
        if hollow < RING_HOLLOW:
            continue
        cands.append({"row": cy, "col": cx, "xy": xy, "nrm": nrm, "band": band, "coverage": cover, "tight": tight,
                      "length_m": length, "width_m": width, "area_m2": area * res * res, "u": u})
    cands.sort(key=lambda c: -c["coverage"] * c["tight"])
    rng = np.random.default_rng(seed)
    vr, vc = np.nonzero(valid)
    found = []
    for c in cands[:ENCL_CHECK]:
        if any(abs(c["row"] - f["row"]) * res < 0.25 * f["length_m"] and abs(c["col"] - f["col"]) * res
               < 0.25 * f["length_m"] for f in found):
            continue  # the same outline built from a slightly different group of pieces
        null = []
        far = np.hypot(vr - c["row"], vc - c["col"]) * res >= 0.75 * c["length_m"]  # random placements off the outline
        fr, fc = vr[far], vc[far]
        for _ in range(ENCL_NULL * 3 if fr.size else 0):
            j = rng.integers(fr.size)
            a = rng.uniform(0, 2 * np.pi)
            rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
            p = (c["xy"] - [c["col"], c["row"]]) @ rot.T + [fc[j], fr[j]]
            cov_, _, ins, _ = _outline_coverage(L, valid, edge, p, c["nrm"] @ rot.T, c["band"])
            if ins >= 0.7:
                null.append(cov_)
            if len(null) >= ENCL_NULL:
                break
        best = max(null) if null else 0.0
        excess = max(0.0, (c["coverage"] - best) / max(1e-6, 1.0 - best))
        if excess < ENCL_MIN_EXCESS:
            continue
        c.update(excess=float(excess), random_best=float(best))
        c.update(_refine_outline(c, score, valid, res))
        found.append(c)
    return found


def _line_image(xy, shape):
    m = np.zeros(shape, dtype=bool)
    m[np.clip(np.rint(xy[:, 1]).astype(int), 0, shape[0] - 1), np.clip(np.rint(xy[:, 0]).astype(int), 0, shape[1] - 1)] = True
    return m


def _refine_outline(c, score, valid, res, sectors=144, harmonics=14):
    """The outline that decided the test is smooth and drawn from the strongest traces only; walls fade in places and
    end in points (a bullet or whale shape). For the outline shown and measured, it is moved, direction by direction,
    to the nearest piece of weaker trace (top 25% of the score), up to a third of the width away, and fitted again with
    more freedom, a few times; inner lines are not followed because the nearest trace is kept. Directions are read in
    a frame stretched across the outline's long axis, so that the narrow ends of a long outline get as many directions
    as its sides and a pointed end can be reached. The decision is unchanged."""
    vals = score[valid & np.isfinite(score)]
    weak = valid & np.isfinite(score) & (score >= np.quantile(vals, ENCL_REFINE_QUANTILE))
    lab, n = ndimage.label(weak, structure=np.ones((3, 3), dtype=bool))
    # pieces of trace at least two outline bands long (not specks), wherever they are along the outline
    objs = ndimage.find_objects(lab)
    pieces = np.zeros(n + 1, dtype=bool)
    for i, sl in enumerate(objs, 1):
        pieces[i] = max(sl[0].stop - sl[0].start, sl[1].stop - sl[1].start) >= 2 * c["band"]
    traces = pieces[lab]
    # frame: origin at the centre, u along the long axis, v across it stretched to the same spread
    rc = np.stack([c["xy"][:, 1], c["xy"][:, 0]], 1)
    centre = rc.mean(axis=0)
    vals_, vecs = np.linalg.eigh(np.cov((rc - centre).T) + 1e-9 * np.eye(2))
    e_long, e_short = vecs[:, 1], vecs[:, 0]
    stretch = float(np.sqrt(vals_[1] / max(vals_[0], 1e-9)))

    def to_polar(r, col):
        q = np.stack([r, col], -1) - centre
        u, v = q @ e_long, (q @ e_short) * stretch
        return np.arctan2(v, u), np.hypot(u, v)

    def to_image(a, rad):
        u, v = rad * np.cos(a), rad * np.sin(a) / stretch
        q = centre + u[:, None] * e_long + v[:, None] * e_short
        return np.stack([q[:, 1], q[:, 0]], 1)  # (col, row)

    ang = -np.pi + (np.arange(sectors) + 0.5) / sectors * 2 * np.pi
    basis = np.column_stack([np.ones(sectors)] + [f(h * ang) for h in range(1, harmonics + 1)
                                                  for f in (np.cos, np.sin)])
    a0, r0_ = to_polar(rc[:, 0], rc[:, 1])
    order = np.argsort(a0)
    rad = np.interp(ang, a0[order], r0_[order], period=2 * np.pi)
    reach = 0.35 * c["width_m"] / res
    tol = c["band"] * stretch  # a band across the outline, in the stretched frame at its widest
    for _ in range(ENCL_REFINE_STEPS):
        d = ndimage.distance_transform_edt(~_line_image(to_image(ang, rad), score.shape))
        pr, pc = np.nonzero(traces & (d <= reach))
        if pr.size < 20:
            break
        pa, pd = to_polar(pr.astype(np.float64), pc.astype(np.float64))
        k = ((pa + np.pi) / (2 * np.pi) * sectors).astype(int) % sectors
        new = np.full(sectors, np.nan)
        for i in np.unique(k):
            dd = pd[k == i]
            near_i = dd[np.argmin(np.abs(dd - rad[i]))]
            # the trace nearest to the current outline in this direction, at its middle
            near = dd[np.abs(dd - near_i) <= tol]
            new[i] = float(np.median(near)) if near.size else near_i
        # a direction that disagrees with its neighbours (a stray piece in a gap of the wall) is not followed
        have = np.isfinite(new)
        if have.sum() >= 7:
            idx = np.arange(sectors)
            filled = np.interp(idx, idx[have], new[have], period=sectors)
            smooth = ndimage.median_filter(filled, size=9, mode="wrap")
            new[np.abs(new - smooth) > ENCL_REFINE_TOL * tol] = np.nan
        have = np.isfinite(new)
        if have.sum() < sectors // 3:
            break
        if ENCL_REFINE_FREE:
            idx = np.arange(sectors)
            filled = np.interp(idx, idx[have], new[have], period=sectors)
            rad = np.maximum(ndimage.gaussian_filter1d(ndimage.median_filter(filled, size=5, mode="wrap"), 1.5,
                                                       mode="wrap"), 2.0)
        else:
            coef, *_ = np.linalg.lstsq(basis[have], new[have], rcond=None)
            rad = np.maximum(basis @ coef, 2.0)
    fine_ang = np.linspace(-np.pi, np.pi, int(max(sectors, 2 * np.pi * rad.max() * stretch)), endpoint=False)
    xy = to_image(fine_ang, np.interp(fine_ang, ang, rad, period=2 * np.pi))
    xy = _extend_ends(xy, traces, e_long, centre, c["band"], 0.5 * c["width_m"] / res, score.shape)
    pts = xy - xy.mean(axis=0)
    _, vecs2 = np.linalg.eigh(np.cov(pts.T) + 1e-9 * np.eye(2))
    along, across = pts @ vecs2[:, 1], pts @ vecs2[:, 0]
    return {"xy_shown": xy, "length_shown_m": float(np.ptp(along) * res), "width_shown_m": float(np.ptp(across) * res)}


def _extend_ends(xy, traces, axis, centre, band, reach, shape):
    """Walls that converge to a point (the end of a bullet or whale shape) are often a broad smear of unusual relief
    rather than two thin lines, so the outline stops where they meet. At each end of the long axis, the trace pieces
    that touch the outline and run on beyond it are added, and the end is redrawn as the convex hull of the outline's
    last quarter and those pieces: a pointed end where the traces point, unchanged otherwise. Returns outline pixels
    (col, row)."""
    from scipy.spatial import ConvexHull

    line = _line_image(xy, shape)
    inside = ndimage.binary_fill_holes(ndimage.binary_dilation(line))
    d = ndimage.distance_transform_edt(~line)
    lab, _ = ndimage.label(traces, structure=np.ones((3, 3), dtype=bool))
    touching = np.unique(lab[traces & (d <= band)])
    touching = touching[touching > 0]
    outside = np.isin(lab, touching) & ~inside & (d <= reach)
    rc = np.stack([xy[:, 1], xy[:, 0]], 1)
    along = (rc - centre) @ axis
    lo, hi = along.min(), along.max()
    region = inside.copy()
    pr, pc = np.nonzero(outside)
    if pr.size:
        q = np.stack([pr, pc], 1) - centre
        p_along = q @ axis
        across_axis = np.array([-axis[1], axis[0]])
        p_across = q @ across_axis
        o_across = (rc - centre) @ across_axis
        for end, beyond in ((hi, p_along > hi + band), (lo, p_along < lo - band)):
            # only traces that continue the end itself: within the end's own width, not a line leaving sideways
            near_end = (along > hi - 0.2 * (hi - lo)) if end == hi else (along < lo + 0.2 * (hi - lo))
            a_lo, a_hi = o_across[near_end].min(), o_across[near_end].max()
            beyond &= (p_across >= a_lo) & (p_across <= a_hi)
            if beyond.sum() < 2 * band * band:
                continue  # a substantial body of trace, not a few stray cells
            tail = rc[(along > hi - 0.25 * (hi - lo)) if end == hi else (along < lo + 0.25 * (hi - lo))]
            pts = np.vstack([tail, np.stack([pr[beyond], pc[beyond]], 1)]).astype(np.float64)
            try:
                hull = ConvexHull(pts[:, ::-1])
            except Exception:
                continue
            v = pts[:, ::-1][hull.vertices]
            seg = [v[i] + (v[(i + 1) % len(v)] - v[i]) * t[:, None]
                   for i in range(len(v)) for t in [np.linspace(0, 1, int(np.hypot(*(v[(i + 1) % len(v)] - v[i]))) + 2)]]
            region |= ndimage.binary_fill_holes(ndimage.binary_dilation(_line_image(np.vstack(seg), shape)))
    region = ndimage.binary_opening(region, iterations=2)
    edge_px = region & ~ndimage.binary_erosion(region)
    r_, c_ = np.nonzero(edge_px)
    return np.stack([c_, r_], 1).astype(np.float64) if r_.size else xy


def _enclosure_masks(encl, shape, S, valid):
    line = _line_image(encl["xy"], shape)
    shown = _line_image(encl.get("xy_shown", encl["xy"]), shape)
    inside = ndimage.binary_fill_holes(ndimage.binary_dilation(shown))
    near = ndimage.binary_dilation(line, iterations=encl["band"])
    hit = near & (S >= encl["u"]) & valid
    around = ndimage.binary_dilation(line, iterations=3 * encl["band"]) & ~near & valid
    return shown & valid, hit, around, inside


def _describe_enclosure(area):
    drivers = " and ".join(d["phrase"] for d in area["drivers"][:2])
    return (f"An enclosure about {area['length_m']:.0f} × {area['width_m']:.0f} m: a closed outline of unusual relief, "
            f"followed along {100 * area['coverage']:.0f}% of its length, with usual relief inside"
            + (f"; the outline is {drivers} than the surrounding terrain" if drivers else "")
            + ". The walls or ditches of a settlement, fort or enclosed field can look like this.")


def _describe_ring(area):
    diam = sorted(round(2 * r) for r in area["radii_m"])
    text = f"A ring-shaped form about {diam[-1]:.0f} m across"
    if len(diam) > 1:
        text += f", with {len(diam)} concentric bands ({', '.join(f'{d:.0f}' for d in diam)} m)"
    drivers = " and ".join(d["phrase"] for d in area["drivers"][:2])
    return (f"{text}; the relief is unusual along {100 * area['coverage']:.0f}% of the circle"
            + (f", {drivers} than the surrounding terrain." if drivers else "."))


def _summits(filled, missing, res):
    """Summits and promontories: local maxima of the terrain smoothed at 15 m, at least HILL_MIN_PROM_M above the
    median of a 100 m circle around them, away from missing data."""
    g = ndimage.gaussian_filter(filled, max(1.0, 15.0 / res))
    size = int(round(100.0 / res)) | 1
    far = ~ndimage.binary_dilation(missing, iterations=max(1, int(round(30.0 / res))))
    pk = (g == ndimage.maximum_filter(g, size=size)) & far
    ang = np.linspace(0, 2 * np.pi, 36, endpoint=False)
    out = []
    for r, c in zip(*np.nonzero(pk)):
        radius = 100.0 / res
        pr = np.clip(np.rint(r + radius * np.cos(ang)).astype(int), 0, g.shape[0] - 1)
        pc = np.clip(np.rint(c + radius * np.sin(ang)).astype(int), 0, g.shape[1] - 1)
        prom = float(g[r, c] - np.median(g[pr, pc]))
        if prom >= HILL_MIN_PROM_M:
            out.append((prom, int(r), int(c)))
    out.sort(reverse=True)
    return out[:HILL_MAX_SUMMITS]


def _level_profiles(filled, missing, dog, res, r0, c0):
    """Unwrap the terrain around a point: in each of HILL_ANGLES directions, the small-scale relief as a function of
    the drop below the point (a contour-following frame: a band at one level follows the shape of the hill).
    Returns the levels, the matrix (directions x levels), and for each direction the distance of each level."""
    radius = np.arange(0, HILL_RMAX_M / res)
    ang = np.linspace(0, 2 * np.pi, HILL_ANGLES, endpoint=False)
    rr = np.clip(r0 + radius[None, :] * np.cos(ang)[:, None], 0, filled.shape[0] - 1)
    cc = np.clip(c0 + radius[None, :] * np.sin(ang)[:, None], 0, filled.shape[1] - 1)
    z = ndimage.map_coordinates(filled, [rr, cc], order=1)
    v = ndimage.map_coordinates(dog, [rr, cc], order=1)
    bad = ndimage.map_coordinates(missing.astype(np.float64), [rr, cc], order=0) > 0
    drop = np.maximum.accumulate(z[:, :1] - z, axis=1)
    levels = np.arange(1.0, HILL_MAX_DROP_M, HILL_LEVEL_STEP_M)
    M = np.full((HILL_ANGLES, levels.size), np.nan)
    dist = np.full((HILL_ANGLES, levels.size), np.nan)
    for i in range(HILL_ANGLES):
        ok = ~bad[i]
        if ok.sum() < 10:
            continue
        d, val, rad = drop[i][ok], v[i][ok], radius[ok]
        _, u = np.unique(d, return_index=True)
        if u.size < 5:
            continue
        M[i] = np.interp(levels, d[u], val[u], left=np.nan, right=np.nan)
        dist[i] = np.interp(levels, d[u], rad[u], left=np.nan, right=np.nan)
    # remove the smooth shape of the hill: only steps, ditches and banks remain
    trend = ndimage.gaussian_filter1d(np.nan_to_num(M), HILL_TREND_LEVELS, axis=1, mode="nearest")
    M = np.where(np.isfinite(M), M - trend, np.nan)
    M[:, levels < HILL_MIN_DROP_M] = np.nan
    return levels, M, dist


def _band_persistence(M):
    """For each level: the share of directions where the small-scale relief has the same sign as the mean and is
    clearly away from zero (persistence), and the t-statistic of the mean."""
    n = np.isfinite(M).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.nanmean(M, axis=0)
        t = mean / (np.nanstd(M, axis=0) / np.sqrt(np.maximum(n, 1)) + 1e-9)
    sig = float(np.nanstd(M)) if np.isfinite(M).any() else 1.0
    sig = sig or 1.0
    pers = np.nanmean((np.sign(M) == np.sign(mean)) & (np.abs(M) > sig), axis=0)
    short = n < HILL_MIN_DATA * M.shape[0]
    t = np.where(short | ~np.isfinite(t), 0.0, t)
    pers = np.where(short | ~np.isfinite(pers), 0.0, pers)
    return pers, t


def detect_hill_bands(work, valid, edge, res, width_m, seed=DEFAULT_SEED):
    """Concentric bands around a hilltop (terraces, ditch-and-bank lines of a hillfort or castle mound) that follow
    the shape of the hill instead of a circle. Around each summit, the terrain is read level by level below the top;
    a band is a level at which a step, ditch or bank appears in most directions. It must be more persistent than the
    same statistic around random points of the same terrain."""
    filled, missing = metrics.finite_fill(work)
    s = metrics.target_scale_px(width_m, res)
    dog = ndimage.gaussian_filter(filled, s) - ndimage.gaussian_filter(filled, 3 * s)
    tops = _summits(filled, missing, res)
    if not tops:
        return []
    rng = np.random.default_rng(seed)
    vr, vc = np.nonzero(valid)
    null = []
    for j in rng.choice(vr.size, min(vr.size, HILL_NULL), replace=False):
        _, M, _ = _level_profiles(filled, missing, dog, res, int(vr[j]), int(vc[j]))
        null.append(float(_band_persistence(M)[0].max()))
    null_max = max(null) if null else 0.0
    thr = max(HILL_MIN_PERS, null_max + HILL_MARGIN)
    found = []
    for prom, r0, c0 in tops:
        levels, M, dist = _level_profiles(filled, missing, dog, res, r0, c0)
        pers, t = _band_persistence(M)
        ok = (pers >= thr) & (np.abs(t) >= HILL_MIN_T)
        peaks = ok & (pers == ndimage.maximum_filter1d(pers, int(round(HILL_MIN_SEPARATION_M / HILL_LEVEL_STEP_M)) | 1))
        idx = list(np.nonzero(peaks)[0])
        if not idx:
            continue
        bands = []
        for k in idx:
            radii = dist[:, k]
            if np.isfinite(radii).mean() < HILL_MIN_DATA:
                continue
            bands.append({"level_m": float(levels[k]), "persistence": float(pers[k]), "t": float(t[k]),
                          "sunken": bool(t[k] < 0), "radii_px": radii})
        if not bands:
            continue
        excess = max(0.0, (max(b["persistence"] for b in bands) - null_max) / max(1e-6, 1.0 - null_max))
        found.append({"row": float(r0), "col": float(c0), "prominence_m": prom, "bands": bands, "excess": excess,
                      "random_best": null_max})
    return found


def _hill_masks(hill, shape, valid):
    """Outline of each band (its contour-following line) and the cells near it."""
    line = np.zeros(shape, dtype=bool)
    ang = np.linspace(0, 2 * np.pi, HILL_ANGLES, endpoint=False)
    for b in hill["bands"]:
        rad = b["radii_px"]
        pts = [(hill["row"] + r * np.cos(a), hill["col"] + r * np.sin(a)) for a, r in zip(ang, rad) if np.isfinite(r)]
        for (r1, c1), (r2, c2) in zip(pts, pts[1:] + pts[:1]):
            n = int(max(abs(r2 - r1), abs(c2 - c1))) + 1
            if n > 4 * max(shape):
                continue
            rr = np.clip(np.rint(np.linspace(r1, r2, n)).astype(int), 0, shape[0] - 1)
            cc = np.clip(np.rint(np.linspace(c1, c2, n)).astype(int), 0, shape[1] - 1)
            line[rr, cc] = True
    line &= valid
    near = ndimage.binary_dilation(line, iterations=2) & valid
    around = ndimage.binary_dilation(line, iterations=8) & ~near & valid
    return line, near, around


def _describe_hill(area):
    n = len(area["levels_m"])
    sunk = sum(area["sunken"])
    kind = ("ditches or sunken steps" if sunk == n else "banks or raised steps" if sunk == 0 else "steps, ditches and banks")
    levels = ", ".join(f"{lv:.1f}" for lv in area["levels_m"])
    return (f"{n} stepped band{'s' if n != 1 else ''} around a summit, traced over {100 * area['coverage']:.0f}% of its "
            f"perimeter, about {area['length_m']:.0f} m across ({kind}; {levels} m below the top). They follow the "
            "shape of the hill, as terraces or the ditches of a hillfort or castle mound would.")


def _axis(rr, cc):
    pts = np.vstack([cc, -rr]).astype(np.float64)
    mid = pts.mean(axis=1, keepdims=True)
    _, vecs = np.linalg.eigh(np.cov(pts) + 1e-9 * np.eye(2))
    return mid, vecs, vecs[:, 1] @ (pts - mid)


def _merge_line_pieces(blobs, blob_labels, score, valid, u, res, width_m):
    """Pieces of one line of unusual relief (a road, a wall, a ditch) cut by short gaps become one structure.
    Pieces joined by unusual relief (bridging gaps of up to MERGE_GAP_W feature widths) are chained, starting from the
    longest line, while each new piece lies on the course of the chain; the chain is kept if it still forms a line no wider
    than twice its widest piece. Returns the blobs with merged entries and the label image updated."""
    if len(blobs) < 2:
        return blobs, blob_labels
    net = valid & np.isfinite(score) & (score >= u)
    for b in blobs:
        net |= blob_labels == b["id"]
    g = max(1, int(round(MERGE_GAP_W * width_m / res / 2)))
    comp, _ = ndimage.label(ndimage.binary_closing(net, iterations=g) | net, structure=np.ones((3, 3), dtype=bool))
    by_comp = {}
    for b in blobs:
        m = blob_labels == b["id"]
        k = int(np.bincount(comp[m]).argmax()) if m.any() else 0
        if k:
            by_comp.setdefault(k, []).append(b)
    merged_ids, out = set(), []
    for parts in by_comp.values():
        if len(parts) < 2:
            continue
        rest = sorted(parts, key=lambda p: -p["length_m"])
        if rest[0]["kind"] not in ("line", "straight line"):
            continue  # a chain starts from a line
        chain = [rest.pop(0)]
        grown = True
        while grown and rest:
            grown = False
            m = np.isin(blob_labels, [p["id"] for p in chain])
            rr, cc = np.nonzero(m)
            length, width, _ = _area_shape(rr, cc, res)
            _, _, dev = _classify_shape(rr, cc, res, length, width, width_m)
            mid, vecs, _ = _axis(rr, cc)
            tol = (0.5 * width + dev + width_m) / res
            for b in list(rest):
                q = np.array([[b["col"]], [-b["row"]]]) - mid
                a_, c_ = float((vecs[:, 1] @ q)[0]), float((vecs[:, 0] @ q)[0])
                # pieces are already joined by unusual relief (same network): they only need to lie on the course
                if abs(c_) <= tol:
                    chain.append(b)
                    rest.remove(b)
                    grown = True
        if len(chain) < 2:
            continue
        m = np.isin(blob_labels, [p["id"] for p in chain])
        rr, cc = np.nonzero(m)
        length, width, bearing = _area_shape(rr, cc, res)
        if length < 3 * width or width > 2.0 * max(p["width_m"] for p in chain):
            continue  # the pieces do not line up: keep them apart
        kind, geom, dev = _classify_shape(rr, cc, res, length, width, width_m)
        best = max(chain, key=lambda p: p["mean_score"])
        new = dict(best)
        new.update(pixels=int(rr.size), area_m2=float(rr.size * res * res), length_m=length, width_m=width,
                   bearing_deg=bearing, kind=kind, geometry=geom, axis_offset_m=dev, parts=len(chain),
                   peak_score=max(p["peak_score"] for p in chain),
                   bbox=[int(rr.min()), int(cc.min()), int(rr.max()), int(cc.max())])
        blob_labels = np.where(m, best["id"], blob_labels)
        merged_ids.update(p["id"] for p in chain)
        out.append(new)
    return [b for b in blobs if b["id"] not in merged_ids] + out, blob_labels


def unusual_relief(dem, res, width_m, sensitivity="medium", seed=DEFAULT_SEED, transform=None, larger=True,
                   mask_water=True, water_tilt_deg=WATER_TILT_DEG, water_min_area_m2=WATER_MIN_AREA_M2, hill_bands=True,
                   edge_m=EDGE_M, enclosures=True):
    """Run the whole method on a terrain array. Returns the score, the priority labels, the areas and a report.

    1. Exclude level water surfaces and a buffer around missing data and the data boundary.
    2. Score the unusualness at the feature width and, if `larger`, at 3x the width on a coarser grid; keep the higher.
    3. Find rings and concentric bands of unusual relief, bands around hilltops, enclosures of any shape, and
       the unusual areas, lines and straight lines (pieces of one line cut by short gaps are merged).
    4. Rank them by unusualness x (1 + geometry weight); drop areas that hug the edge of the data.
    """
    if sensitivity not in SENSITIVITY:
        raise ValueError(f"Sensitivity must be one of {', '.join(SENSITIVITY)}.")
    dem = np.asarray(dem, dtype=np.float64)
    missing = ~np.isfinite(dem)
    water = water_mask(dem, res, water_tilt_deg, WATER_BAND_M, water_min_area_m2) if mask_water else np.zeros_like(missing)
    if water.any():
        water = ndimage.binary_dilation(water, iterations=max(1, int(round(WATER_BUFFER_M / res)))) & ~missing
    work = np.where(water, np.nan, dem)
    if np.isfinite(work).sum() < 400:
        raise ValueError("Almost all of this terrain is missing or level water: there is nothing to analyse.")
    score, valid, contrib, X, slrm, model = _score_at(work, res, width_m, seed)
    fine = score.copy()
    scale_used = np.zeros(dem.shape, dtype=np.uint8)
    if larger:
        f = int(LARGE_FACTOR)
        small = _block_mean(work, f)
        if min(small.shape) >= 60:
            try:
                sc_l, valid_l, _, _, _, _ = _score_at(small, res * f, width_m * LARGE_FACTOR, seed)
                big = _upsample(np.where(valid_l, sc_l, np.nan), f, dem.shape) - LARGE_OFFSET
                better = valid & np.isfinite(big) & (big > score)
                score = np.where(better, big, score)
                scale_used[better] = 1
            except ValueError:
                pass
    s, rho = scales(res, width_m)
    # clipped DTMs often carry a strip of interpolated or stretched data along the boundary: the edge band is measured
    # from missing data, level water and the raster border, and reaches EDGE_M or twice the largest filter radius
    outside = ~np.isfinite(work)
    outside[[0, -1], :] = True
    outside[:, [0, -1]] = True
    edge_px = float(edge_m) / res if edge_m < EDGE_M else max(float(edge_m) / res, 2 * max(rho, np.ceil(3 * s)))
    edge = (ndimage.distance_transform_edt(~outside) <= edge_px) & valid
    score = np.where(valid, score, np.nan).astype(np.float32)
    blob_labels, blobs, stats = priority_areas(score, valid, contrib, X, slrm, res, width_m, transform, sensitivity,
                                               edge_band=edge)
    share, area_floor = SENSITIVITY[sensitivity]
    # rings are made of narrow ditches and banks: they are traced on the fine-scale score
    S = np.where(valid, fine, 0.0)
    u_line = max(float(np.quantile(fine[valid], RING_QUANTILE)), UNUSUAL_PIXEL) if valid.any() else np.inf
    for b in blobs:
        b["label"] = b["id"]
    blobs, blob_labels = _merge_line_pieces(blobs, blob_labels, fine, valid, u_line, res, width_m)
    rings_raw = detect_rings(np.where(valid, fine, np.nan), valid, edge, res, width_m, seed)
    items = []
    absorbed = set()
    for ring in rings_raw:
        min_excess = RING_MIN_EXCESS if len(ring["bands"]) > 1 else RING_SINGLE_EXCESS
        if ring["unusual"] < RING_MIN_UNUSUAL or ring["excess"] < min_excess:
            continue
        if (len(ring["bands"]) == 1 and ring["radius_px"] * res < RING_SMALL_M
                and (ring["excess"] < RING_SMALL_EXCESS or ring["unusual"] < RING_SMALL_UNUSUAL)):
            continue  # small single rings must be clearly better than chance: natural bumps make many of them
        line, hit, around = _ring_masks(ring, dem.shape, S, ring["u"])
        line &= valid
        hit &= valid
        if not hit.any():
            continue
        radii_m = [r * res for r, _ in ring["bands"]]
        g = min(2.0, GEOMETRY["ring"] * (0.3 + 2.0 * ring["excess"]) + 0.25 * (len(radii_m) - 1))
        area = {"row": ring["row"], "col": ring["col"], "pixels": int(line.sum()),
                "area_m2": float(np.pi * (ring["outer_px"] * res) ** 2), "mean_score": ring["unusual"],
                "peak_score": float(S[hit].max()), "length_m": 2 * ring["outer_px"] * res,
                "width_m": 2 * ring["outer_px"] * res, "bearing_deg": 0.0, "relief_m": float(np.nanmean(slrm[hit])),
                "drivers": _drivers(hit, around & valid, contrib, X), "kind": "ring", "geometry": g,
                "coverage": ring["coverage"], "radii_m": radii_m, "mask": line,
                "bbox": [int(ring["row"] - ring["outer_px"]), int(ring["col"] - ring["outer_px"]),
                         int(ring["row"] + ring["outer_px"]), int(ring["col"] + ring["outer_px"])]}
        area["note"] = _describe_ring(area)
        for b in blobs:
            if np.hypot(b["row"] - ring["row"], b["col"] - ring["col"]) <= ring["outer_px"] + 2 * ring["bands"][-1][1]:
                absorbed.add(b["label"])
        items.append(area)
    hills = detect_hill_bands(work, valid, edge, res, width_m, seed) if hill_bands else []
    for hill in hills:
        line, near, around = _hill_masks(hill, dem.shape, valid)
        if not near.any() or (edge & line).sum() > RING_EDGE_SHARE * max(1, line.sum()) * 3:
            continue
        outer = max(hill["bands"], key=lambda b: b["level_m"])
        radius_m = float(np.nanmedian(outer["radii_px"])) * res
        cover = max(b["persistence"] for b in hill["bands"])
        g = min(2.0, GEOMETRY["hilltop bands"] * (0.3 + 2.0 * hill["excess"]) + 0.25 * (len(hill["bands"]) - 1))
        u = float(np.nanmean(S[near])) if near.any() else 0.0
        area = {"row": hill["row"], "col": hill["col"], "pixels": int(line.sum()),
                "area_m2": float(np.pi * radius_m ** 2), "mean_score": max(u, HILL_MIN_UNUSUAL),
                "peak_score": float(S[near].max()), "length_m": 2 * radius_m, "width_m": 2 * radius_m,
                "bearing_deg": 0.0, "relief_m": float(np.nanmean(slrm[near])),
                "drivers": _drivers(near, around, contrib, X), "kind": "hilltop bands", "geometry": g,
                "coverage": cover, "levels_m": [b["level_m"] for b in hill["bands"]],
                "sunken": [b["sunken"] for b in hill["bands"]], "prominence_m": hill["prominence_m"],
                "excess": hill["excess"], "mask": line,
                "bbox": [int(hill["row"] - radius_m / res), int(hill["col"] - radius_m / res),
                         int(hill["row"] + radius_m / res), int(hill["col"] + radius_m / res)]}
        area["note"] = _describe_hill(area)
        for b in blobs:
            if np.hypot(b["row"] - hill["row"], b["col"] - hill["col"]) * res <= radius_m + width_m:
                absorbed.add(b["label"])
        items.append(area)
    for encl in (detect_enclosures(np.where(valid, fine, np.nan), valid, edge, res, width_m, seed)
                 if enclosures else []):
        line, hit, around, inside = _enclosure_masks(encl, dem.shape, S, valid)
        if not hit.any() or float(S[hit].mean()) < RING_MIN_UNUSUAL:
            continue  # like rings, the outline must be clearly unusual on average
        # a ring or hilltop band already describes the same structure
        if any(inside[int(round(it["row"])), int(round(it["col"]))] and it["length_m"] >= 0.5 * encl["length_m"]
               for it in items):
            continue
        g = min(2.0, GEOMETRY["enclosure"] * (0.3 + 2.0 * encl["excess"]))
        area = {"row": encl["row"], "col": encl["col"], "pixels": int(line.sum()), "area_m2": encl["area_m2"],
                "mean_score": float(S[hit].mean()), "peak_score": float(S[hit].max()),
                "length_m": encl["length_shown_m"], "width_m": encl["width_shown_m"], "bearing_deg": 0.0,
                "relief_m": float(np.nanmean(slrm[hit])), "drivers": _drivers(hit, around, contrib, X),
                "kind": "enclosure", "geometry": g, "coverage": encl["coverage"], "excess": encl["excess"],
                "mask": line, "bbox": [int(np.nonzero(inside)[0].min()), int(np.nonzero(inside)[1].min()),
                                       int(np.nonzero(inside)[0].max()), int(np.nonzero(inside)[1].max())]}
        area["note"] = _describe_enclosure(area)
        near = ndimage.binary_dilation(line, iterations=2 * encl["band"])
        # pieces of the outline (areas, lines and rings fitted to one of its bends) are part of the enclosure
        for b in blobs:
            m = blob_labels == b["id"]
            if m.any() and (near & m).sum() >= 0.5 * m.sum():
                absorbed.add(b["label"])
        items = [it for it in items if it["kind"] != "ring" or (near & it["mask"]).sum() < 0.3 * it["mask"].sum()]
        items.append(area)
    for b in blobs:
        if b["label"] in absorbed:
            continue
        b = dict(b)
        b["mask"] = blob_labels == b["id"]
        b["note"] = _describe(b, res)
        if b.get("parts", 1) > 1:
            b["note"] += f" Traced as one line across {b['parts']} pieces."
        items.append(b)
    for it in items:
        it["priority"] = float(it["mean_score"] * (1.0 + GEOMETRY_WEIGHT * it["geometry"]))
    items.sort(key=lambda a: -a["priority"])
    labels = np.zeros(dem.shape, dtype=np.int32)
    areas = []
    for rank, it in enumerate(items[:MAX_AREAS], 1):
        m = it.pop("mask") & (labels == 0)
        labels[m] = rank
        it.pop("label", None)
        it["id"] = rank
        if transform is not None:
            x, y = transform * (it["col"] + 0.5, it["row"] + 0.5)
            it["x"], it["y"] = float(x), float(y)
        areas.append(it)
    excluded = np.zeros(dem.shape, dtype=np.uint8)
    excluded[(~valid | edge) & ~missing] = 2
    excluded[water] = 1
    data = ~missing
    report = {
        "method": "Unusual relief (one-class Gaussian model of the local terrain over RVT views, with ring detection)",
        "target_width_m": float(width_m), "cell_m": float(res), "sensitivity": sensitivity, "seed": int(seed),
        "larger_structures": bool(larger), "views": [n for _, n in FEATURES], "scale_cells": float(s),
        "rvt_radius_cells": rho, "valid_share": float(valid.mean()), **stats,
        "flagged_share": float((labels > 0)[valid].mean()) if valid.any() else 0.0,
        "n_areas": len(areas), "n_rings": sum(1 for a in areas if a["kind"] == "ring"),
        "n_hills": sum(1 for a in areas if a["kind"] == "hilltop bands"),
        "n_enclosures": sum(1 for a in areas if a["kind"] == "enclosure"),
        "water_share": float(water[data].mean()) if data.any() else 0.0,
        "edge_share": float((excluded == 2)[data].mean()) if data.any() else 0.0,
        "large_scale_share": float(scale_used[valid].mean()) if valid.any() else 0.0,
        "model": {"mean": [float(v) for v in model[0]], "covariance": np.round(model[1], 6).tolist()},
        "excluded_mask": excluded,
    }
    report["note"] = summary_sentence(report)
    return score, labels, areas, report


def summary_sentence(report):
    n = report["n_areas"]
    rings = report.get("n_rings", 0)
    encl = report.get("n_enclosures", 0)
    shaped = [t for t in (f"{rings} ring-shaped" if rings else "", f"{encl} enclosure{'s' if encl != 1 else ''}"
                          if encl else "") if t]
    what = (f"{n} priority area{'s' if n != 1 else ''} to check"
            + (f", including {' and '.join(shaped)}" if shaped else "")
            if n else "no priority area: nothing in this terrain is clearly more unusual than the rest")
    return (f"Unusual relief for features about {report['target_width_m']:g} m wide"
            + (" and larger structures" if report.get("larger_structures") else "") + f": {what}. "
            "Bright places do not look like the rest of this terrain when several RVT views are read together; "
            "rings, enclosures and curved lines rank first, long straight lines last. "
            + "These are priorities to check, not sites: modern features and data artefacts can show up too.")


# ---------------------------------------------------------------- comparison with RVT views and known features

def _gray(a):
    a = np.asarray(a, dtype=np.float64)
    if a.ndim == 3:
        if a.shape[0] == 3:
            a = np.moveaxis(a, 0, -1)
        return 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]
    return a


def vat(dem, res, terrain="general"):
    """RVT's "Archaeological (VAT)" blend with its default settings, as a greyscale image."""
    import rvt.default
    from rvt.blend import BlenderCombination, TerrainSettings

    combos = json.loads((SETTINGS / "default_blender_combinations.json").read_text())["combinations"]
    terrains = json.loads((SETTINGS / "default_terrains_settings.json").read_text())["terrains_settings"]
    cfg = next(c for c in combos if c["combination"]["name"] == "Archaeological (VAT)")
    comb = BlenderCombination(dem_arr=np.asarray(dem, dtype=np.float32).copy(), dem_resolution=res)
    comb.read_from_json(copy.deepcopy(cfg))
    st = rvt.default.DefaultValues()
    ts = TerrainSettings()
    ts.read_from_json(copy.deepcopy(next(t for t in terrains if t["terrain_settings"]["name"] == terrain)))
    ts.apply_terrain(st, comb)
    return _gray(comb.render_all_images(default=st, no_data=np.nan))


def e3mstp(dem, res):
    """RVT's enhanced multi-scale topographic position (e3MSTP), as a greyscale image."""
    import rvt.blend

    return _gray(rvt.blend.e3mstp(np.asarray(dem, dtype=np.float32), res))


def baseline_views(dem, res, width_m, blends=True):
    """The RVT views the AI layer is compared with: single views at radius r, and RVT's VAT and e3MSTP blends."""
    import rvt.vis

    views, filled, _ = rvt_feature_views(dem, res, width_m)
    f = filled.astype(np.float32)
    out = {"Hillshade": np.asarray(rvt.vis.hillshade(f, res, res), dtype=np.float64), "Slope": views["slope"],
           "Sky-view factor": views["svf"], "Positive openness": views["pos_openness"],
           "Negative openness": views["neg_openness"], "Local relief model": views["slrm"]}
    if blends:
        out["VAT (RVT blend)"] = vat(f, res)
        out["e3MSTP (RVT blend)"] = e3mstp(f, res)
    return out


def _window_max(a, radius):
    return ndimage.maximum_filter(a, size=2 * radius + 1, mode="nearest")


def known_feature_scores(layer, site_px, valid, res, width_m, signed=True, n_controls=2000, seed=DEFAULT_SEED):
    """AUC of one layer against known features (points): value at each site (max within W) against random controls
    farther than 3 W from every site. Signed views are compared by their absolute robust z."""
    a = np.asarray(layer, dtype=np.float64)
    a = np.where(valid, a, np.nan)
    a = np.abs(metrics.robust_normalize(a, clip=8.0)) if signed else a
    a = np.nan_to_num(a, nan=-np.inf)
    radius = max(1, int(round(width_m / res)))
    wmax = _window_max(a, radius)
    h, w = a.shape
    pts = [(int(round(r)), int(round(c))) for r, c in site_px if 0 <= round(r) < h and 0 <= round(c) < w]
    pts = [p for p in pts if valid[p]]
    if not pts:
        return None
    near = np.zeros((h, w), dtype=bool)
    for r, c in pts:
        near[r, c] = True
    near = ndimage.binary_dilation(near, iterations=max(1, int(round(3 * width_m / res))))
    pool = np.argwhere(valid & ~near)
    if pool.shape[0] == 0:
        return None
    rng = np.random.default_rng(seed)
    ctrl = pool[rng.choice(pool.shape[0], min(n_controls, pool.shape[0]), replace=False)]
    return metrics.auc([wmax[p] for p in pts], [wmax[r, c] for r, c in ctrl])


def known_feature_report(labels, site_px, res, width_m):
    """Precision at k (share of priority areas within W of a known feature) and hit rate (share of known features
    within W of a priority area)."""
    h, w = labels.shape
    radius = max(1, int(round(width_m / res)))
    pts = [(int(round(r)), int(round(c))) for r, c in site_px if 0 <= round(r) < h and 0 <= round(c) < w]
    if not pts:
        return {"n_sites": 0}
    grown = ndimage.grey_dilation(labels, size=2 * radius + 1)
    hit_ids = {int(grown[p]) for p in pts if grown[p] > 0}
    n_areas = int(labels.max())
    return {"n_sites": len(pts), "n_areas": n_areas,
            "precision_at_k": (len(hit_ids) / n_areas) if n_areas else None,
            "hit_rate": sum(1 for p in pts if grown[p] > 0) / len(pts)}


def compare_with_rvt(dem, res, width_m, score, labels, site_px, blends=True):
    """Compare the AI layer with each RVT view and with VAT and e3MSTP on the known features."""
    valid = np.isfinite(score)
    rows = [{"layer": "Unusual relief (AI)",
             "auc": known_feature_scores(score, site_px, valid, res, width_m, signed=False)}]
    for name, view in baseline_views(dem, res, width_m, blends=blends).items():
        rows.append({"layer": name, "auc": known_feature_scores(view, site_px, valid, res, width_m)})
    rep = known_feature_report(labels, site_px, res, width_m)
    singles = [r for r in rows[1:] if r["auc"] is not None and "blend" not in r["layer"]]
    best = max(singles, key=lambda r: r["auc"]) if singles else None
    ai = rows[0]["auc"]
    blend_rows = {r["layer"]: r["auc"] for r in rows if "blend" in r["layer"]}
    if ai is None or best is None:
        verdict ="The known features fall outside the analysed area, so the comparison could not be made."
    else:
        beats = best is None or ai > best["auc"]
        beats_blends = all(v is None or ai > v for v in blend_rows.values())
        verdict = (f"On your {rep['n_sites']} known features, the AI layer separates them from the rest with AUC "
                   f"{ai:.2f}, against {best['auc']:.2f} for the best single RVT view ({best['layer']})"
                   + "".join(f", {v:.2f} for {k.split(' (')[0]}" for k, v in blend_rows.items() if v is not None) + ". "
                   + ("It does better than all of them here." if beats and beats_blends else
                      "It does not beat every RVT view here: rely on the RVT views for this area."))
    if rep.get("n_areas"):
        verdict += (f" {round((rep['precision_at_k'] or 0) * rep['n_areas'])} of {rep['n_areas']} priority areas are "
                    f"within {width_m:g} m of a known feature; {100 * rep['hit_rate']:.0f}% of the known features are "
                    "inside or near a priority area.")
    return {"rows": rows, "known": rep, "verdict": verdict}
