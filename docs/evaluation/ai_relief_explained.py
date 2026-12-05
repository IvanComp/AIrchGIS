"""Figures that explain AI relief step by step, made with the same functions and defaults as the app.

1. paper/img/method/ai_relief_steps.png: the steps on the Colle San Mauro hillfort (UC1): hillshade, three of the
   seven views after local standardization, the cloud of usual relief in two views, the score and the priorities.
2. paper/img/method/ai_relief_detectors.png: how rings, bands around a hilltop and enclosures are checked against
   random placements on the same terrain, on synthetic sites (ringwork, an irregular banded hill, a bullet-shaped ditch).

Run from the repository root:  .venv_airchgis/bin/python docs/evaluation/ai_relief_explained.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Ellipse  # noqa: E402
from scipy import ndimage  # noqa: E402

from airchgis.ai import synthetic as sy  # noqa: E402
from airchgis.ai import unusual_relief as ur  # noqa: E402
from airchgis.workbench import AI_KIND_COLOURS, hillshade  # noqa: E402
from paper_figures import CASES, WIDTH, load  # noqa: E402

IMG = ROOT / "paper" / "img" / "method"
plt.rcParams.update({"font.size": 7.5, "axes.titlesize": 8})


def _crop(a, r0, c0, half):
    return a[max(0, r0 - half):r0 + half, max(0, c0 - half):c0 + half]


def steps_figure():
    dem, tr, _ = load(CASES["UC1"][1])
    res = abs(tr.a)
    score, labels, areas, _ = ur.unusual_relief(dem, res, WIDTH, transform=tr)
    X, valid, _ = ur.feature_stack(dem, res, WIDTH)
    XL = ur.local_standardize(X, valid, res, WIDTH)
    mu, cov = ur.fit_usual(XL, valid, seed=ur.DEFAULT_SEED)
    names = [k for k, _ in ur.FEATURES]
    top = areas[0]
    r0, c0, half = int(top["row"]), int(top["col"]), int(round(150 / res))
    hs = hillshade(dem, res)
    fig, ax = plt.subplots(2, 4, figsize=(7.2, 4.4))
    ax = ax.ravel()
    ax[0].imshow(_crop(hs, r0, c0, half), cmap="gray", vmin=0, vmax=1)
    ax[0].set_title("(a) Hillshade")
    for k, (key, title) in enumerate((("svf", "(b) Sky-view factor"), ("pos_openness", "(c) Positive openness"),
                                      ("slrm", "(d) Local relief model")), start=1):
        i = names.index(key)
        v = np.where(valid, XL[..., i], np.nan)
        ax[k].imshow(_crop(v, r0, c0, half), cmap="RdBu_r", vmin=-3, vmax=3)
        ax[k].set_title(title)
    # the usual relief in two views: the fitted Gaussian and the most unusual cells
    i, j = names.index("svf"), names.index("slrm")
    rng = np.random.default_rng(0)
    pool = np.argwhere(valid)
    pick = pool[rng.choice(len(pool), min(20000, len(pool)), replace=False)]
    xs, ys = XL[pick[:, 0], pick[:, 1], i], XL[pick[:, 0], pick[:, 1], j]
    sc = score[pick[:, 0], pick[:, 1]]
    cut = np.nanquantile(score[valid], 0.99)
    ax[4].scatter(xs, ys, s=0.3, c="#9a9a9a", linewidths=0, rasterized=True)
    hi = sc >= cut
    ax[4].scatter(xs[hi], ys[hi], s=1.2, c="#d62728", linewidths=0, rasterized=True)
    c2 = cov[np.ix_([i, j], [i, j])]
    vals, vecs = np.linalg.eigh(c2)
    for nsd in (1, 2, 3):
        ax[4].add_patch(Ellipse((mu[i], mu[j]), 2 * nsd * np.sqrt(vals[1]), 2 * nsd * np.sqrt(vals[0]),
                                angle=np.degrees(np.arctan2(vecs[1, 1], vecs[0, 1])), fill=False, lw=0.7, ec="k"))
    ax[4].set_xlim(-4, 4)
    ax[4].set_ylim(-4, 4)
    ax[4].set_xlabel("sky-view factor")
    ax[4].set_ylabel("local relief")
    ax[4].set_title("(e) Usual relief (ellipses)\nred: top 1% of the score")
    ax[5].imshow(_crop(np.where(valid, score, np.nan), r0, c0, half), cmap="magma", vmin=2, vmax=9)
    ax[5].set_title("(f) Score: distance\nfrom the usual relief")
    ax[6].imshow(_crop(hs, r0, c0, half), cmap="gray", vmin=0, vmax=1)
    lab = _crop(labels, r0, c0, half)
    for a in areas[:8]:
        m = lab == a["id"]
        if m.any():
            rr, cc = np.nonzero(m)
            ax[6].scatter(cc, rr, s=0.5, c=AI_KIND_COLOURS.get(a["kind"], "#d62728"), linewidths=0)
            rc, cc_ = a["row"] - max(0, r0 - half), a["col"] - max(0, c0 - half)
            if 0 <= rc < lab.shape[0] and 0 <= cc_ < lab.shape[1]:
                ax[6].text(cc_, rc, str(a["id"]), color="white", fontsize=6.5, weight="bold", ha="center", va="center",
                           bbox=dict(boxstyle="circle,pad=0.15", fc=AI_KIND_COLOURS.get(a["kind"], "#d62728"), ec="none"))
    ax[6].set_title("(g) Structures, ranked")
    ax[7].axis("off")
    text = top["note"]
    words, lines, line = text.split(), [], ""
    for w in words:
        if len(line) + len(w) > 34:
            lines.append(line)
            line = w
        else:
            line = (line + " " + w).strip()
    lines.append(line)
    ax[7].text(0, 1, "(h) Priority 1, in words:\n\n" + "\n".join(lines), va="top", fontsize=6.5, family="DejaVu Sans")
    for a_ in ax[[0, 1, 2, 3, 5, 6]]:
        a_.set_xticks([])
        a_.set_yticks([])
    fig.tight_layout(pad=0.3, h_pad=1.2)
    fig.savefig(IMG / "ai_relief_steps.png", dpi=250)
    plt.close(fig)


def _edge(valid, res):
    outside = ~valid.copy()
    outside[[0, -1], :] = True
    outside[:, [0, -1]] = True
    return (ndimage.distance_transform_edt(~outside) <= ur.EDGE_M / res) & valid


def _theta(S, s):
    sig = max(1.0, s)
    hrr = ndimage.gaussian_filter(S, sig, order=(2, 0))
    hcc = ndimage.gaussian_filter(S, sig, order=(0, 2))
    hrc = ndimage.gaussian_filter(S, sig, order=(1, 1))
    return 0.5 * np.arctan2(2 * hrc, hrr - hcc) + np.pi / 2


def _enclosure_site(seed=0):
    dem, _, _ = sy.terrain("easy", n=500, features=False, seed=seed)
    yy, xx = np.mgrid[:500, :500].astype(float)
    t = np.arctan2((yy - 230) / 55, (xx - 250) / 110)
    r = np.hypot((yy - 230) / 55, (xx - 250) / 110)
    outline = (np.abs(r - 1) * 55 < 2.0) & ~((t > 2.4) & (t < 3.1))
    return dem + 0.08 * yy - 0.6 * outline


def _hill_site(seed=0):
    """An irregular hill (not a circle) with two sunken bands that follow its shape, 6 and 11 m below the top."""
    base, _, _ = sy.terrain("easy", n=500, features=False, seed=seed)
    yy, xx = np.mgrid[0:500, 0:500].astype(float)
    ang = np.arctan2(yy - 250, xx - 250)
    hill = 30 * np.exp(-(((xx - 250) / 90) ** 2 + ((yy - 250) / 65) ** 2) * (1 + 0.15 * np.sin(3 * ang)))
    gy, gx = np.gradient(hill)
    dem = base + hill
    for drop in (6.0, 11.0):
        d = (hill - (hill.max() - drop)) / np.maximum(np.hypot(gx, gy), 1e-3)
        dem = dem - 0.6 * np.exp(-(d / 2) ** 2) * (np.abs(d) < 10)
    return dem


def detectors_figure():
    fig, ax = plt.subplots(2, 3, figsize=(7.2, 4.6))
    rng = np.random.default_rng(0)

    # rings: walk around the circle, compared with random circles of the same size
    dem, _ = sy.ringwork_site(seed=0)
    fine, valid, *_ = ur._score_at(dem, 1.0, WIDTH, 0)
    edge = _edge(valid, 1.0)
    S = np.where(valid, fine, 0.0)
    rings = ur.detect_rings(np.where(valid, fine, np.nan), valid, edge, 1.0, WIDTH)
    ring = max(rings, key=lambda q: q["excess"])
    radius, b = ring["bands"][0]
    theta = _theta(S, ur.scales(1.0, WIDTH)[0])
    u = ring["u"]
    ax[0, 0].imshow(hillshade(dem, 1.0), cmap="gray", vmin=0, vmax=1)
    ax[0, 0].imshow(np.ma.masked_where(S < u, S), cmap="magma", vmin=2, vmax=9, alpha=0.8)
    for rad, _ in ring["bands"]:
        ax[0, 0].add_patch(plt.Circle((ring["col"], ring["row"]), rad, fill=False, ec=AI_KIND_COLOURS["ring"], lw=1.2))
    ax[0, 0].set_title("(a) Ring: lines of unusual relief\nwalked around the circle")
    vr, vc = np.nonzero(valid)
    null = []
    for j in rng.choice(vr.size, 300, replace=False):
        ins, cov_, _, _ = ur._ring_coverage(S, valid, edge, int(vr[j]), int(vc[j]), radius, b, u, theta)
        if ins >= 0.7:
            null.append(cov_)
        if len(null) >= ur.RING_NULL:
            break
    ax[1, 0].hist(null, bins=20, range=(0, 1), color="#9a9a9a")
    ax[1, 0].axvline(ring["coverage"], color=AI_KIND_COLOURS["ring"], lw=2)
    ax[1, 0].set_xlabel("share of the circle followed")
    ax[1, 0].set_ylabel("random circles")
    ax[1, 0].set_title(f"(d) Ring {ring['coverage']:.2f} vs. best random {max(null):.2f}")

    # bands around a hilltop: the relief read level by level below the summit, in 90 directions
    dem = _hill_site(0)
    filled, missing = ur.metrics.finite_fill(dem)
    s = ur.metrics.target_scale_px(WIDTH, 1.0)
    dog = ndimage.gaussian_filter(filled, s) - ndimage.gaussian_filter(filled, 3 * s)
    fine, valid, *_ = ur._score_at(dem, 1.0, WIDTH, 0)
    hills = ur.detect_hill_bands(dem, valid, _edge(valid, 1.0), 1.0, WIDTH)
    hill = max(hills, key=lambda h: h["excess"])
    levels, M, _ = ur._level_profiles(filled, missing, dog, 1.0, int(hill["row"]), int(hill["col"]))
    pers, _ = ur._band_persistence(M)
    line, _, _ = ur._hill_masks(hill, dem.shape, valid)
    ax[0, 1].imshow(hillshade(dem, 1.0), cmap="gray", vmin=0, vmax=1)
    rr, cc = np.nonzero(line)
    ax[0, 1].scatter(cc, rr, s=0.4, c=AI_KIND_COLOURS["hilltop bands"], linewidths=0)
    for a in np.linspace(0, 2 * np.pi, 18, endpoint=False):
        ax[0, 1].plot([hill["col"], hill["col"] + 160 * np.sin(a)], [hill["row"], hill["row"] + 160 * np.cos(a)],
                      lw=0.3, c="w", alpha=0.6)
    ax[0, 1].set_title("(b) Hilltop bands: the relief read\nin 90 directions below the summit")
    ax[1, 1].plot(levels, pers, c=AI_KIND_COLOURS["hilltop bands"], lw=1.2)
    ax[1, 1].axhline(hill["random_best"], color="#9a9a9a", ls="--", lw=1, label="best random point")
    for bnd in hill["bands"]:
        ax[1, 1].axvline(bnd["level_m"], color="k", lw=0.5, ls=":")
    ax[1, 1].set_xlabel("drop below the summit (m)")
    ax[1, 1].set_ylabel("share of directions with a step")
    ax[1, 1].set_ylim(0, 1)
    ax[1, 1].legend(loc="lower right", fontsize=6, frameon=False)
    ax[1, 1].set_title("(e) A band = a level found all around")

    # enclosures: a smooth outline fitted to line pieces, compared with random placements of the same outline
    dem = _enclosure_site(0)
    fine, valid, *_ = ur._score_at(dem, 1.0, WIDTH, 0)
    edge = _edge(valid, 1.0)
    found = ur.detect_enclosures(np.where(valid, fine, np.nan), valid, edge, 1.0, WIDTH)
    encl = found[0]
    L = valid & (fine >= encl["u"])
    ax[0, 2].imshow(hillshade(dem, 1.0), cmap="gray", vmin=0, vmax=1)
    ax[0, 2].imshow(np.ma.masked_where(~L, np.where(L, fine, 0)), cmap="magma", vmin=2, vmax=9, alpha=0.8)
    xy = encl["xy"]
    ax[0, 2].plot(np.r_[xy[:, 0], xy[0, 0]], np.r_[xy[:, 1], xy[0, 1]], c=AI_KIND_COLOURS["enclosure"], lw=1.3)
    null = []
    shown = 0
    vr, vc = np.nonzero(valid)
    far = np.hypot(vr - encl["row"], vc - encl["col"]) >= 0.75 * encl["length_m"]
    vr, vc = vr[far], vc[far]
    for _ in range(ur.ENCL_NULL * 3):
        j = rng.integers(vr.size)
        a = rng.uniform(0, 2 * np.pi)
        rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
        p = (xy - [encl["col"], encl["row"]]) @ rot.T + [vc[j], vr[j]]
        cov_, _, ins, _ = ur._outline_coverage(L, valid, edge, p, encl["nrm"] @ rot.T, encl["band"])
        if ins >= 0.7:
            null.append(cov_)
            if shown < 3:
                ax[0, 2].plot(np.r_[p[:, 0], p[0, 0]], np.r_[p[:, 1], p[0, 1]], c="w", lw=0.6, ls="--")
                shown += 1
        if len(null) >= ur.ENCL_NULL:
            break
    ax[0, 2].set_xlim(0, dem.shape[1])
    ax[0, 2].set_ylim(dem.shape[0], 0)
    ax[0, 2].set_title("(c) Enclosure: smooth outline of the\npieces; dashed: random placements")
    ax[1, 2].hist(null, bins=20, range=(0, 1), color="#9a9a9a")
    ax[1, 2].axvline(encl["coverage"], color=AI_KIND_COLOURS["enclosure"], lw=2)
    ax[1, 2].set_xlabel("share of the outline followed")
    ax[1, 2].set_ylabel("random placements")
    ax[1, 2].set_title(f"(f) Outline {encl['coverage']:.2f} vs. best random {max(null):.2f}")
    for a_ in ax[0]:
        a_.set_xticks([])
        a_.set_yticks([])
    fig.tight_layout(pad=0.3)
    fig.savefig(IMG / "ai_relief_detectors.png", dpi=250)
    plt.close(fig)


if __name__ == "__main__":
    IMG.mkdir(parents=True, exist_ok=True)
    steps_figure()
    detectors_figure()
    print("Wrote", IMG / "ai_relief_steps.png", "and", IMG / "ai_relief_detectors.png")
