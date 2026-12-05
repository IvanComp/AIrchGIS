"""Remove periodic stripes (resampling lattice, flight-line banding) from a DTM.

Only the fine residual (terrain minus a smooth surface) is filtered. In its Fourier
spectrum, isolated sharp peaks (a regular lattice) that rise well above their
neighbourhood are clamped back to that neighbourhood, keeping the phase. Straight
streaks are deliberately left alone: long real features such as roads and dams
produce them too. Everything else, including the smooth surface and all NoData, is unchanged.
"""

import numpy as np
from scipy import ndimage


def _tukey(n, edge=32):
    edge = min(edge, n // 4)
    win = np.ones(n)
    if edge:
        ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(edge) / edge)
        win[:edge], win[-edge:] = ramp, ramp[::-1]
    return win


def destripe(dem, min_period=2.0, max_period=40.0, peak_excess=np.log(6.0), edge_cells=10):
    a = np.asarray(dem, dtype=np.float64)
    valid = np.isfinite(a)
    if valid.sum() < 1024 or min(a.shape) < 32:
        return np.asarray(dem, dtype=np.float32), {"peaks": 0}

    weight = ndimage.gaussian_filter(valid.astype(float), 8)
    blur = ndimage.gaussian_filter(np.where(valid, a, 0.0), 8)
    filled = np.where(valid, a, np.where(weight > 1e-6, blur / np.maximum(weight, 1e-6), np.nanmean(a)))
    base = ndimage.gaussian_filter(filled, 6)
    resid = np.where(valid, filled - base, 0.0)

    h, w = resid.shape
    F = np.fft.fft2(resid)
    # detect on a tapered copy so the image borders add no false streaks
    P = np.log(np.abs(np.fft.fft2(resid * np.outer(_tukey(h), _tukey(w)))) + 1e-12)
    fy = np.fft.fftfreq(h)[:, None]
    fx = np.fft.fftfreq(w)[None, :]
    r = np.hypot(fy, fx)
    band = (r >= 1 / max_period) & (r <= 1 / min_period)

    # isolated peaks: a regular lattice left by an earlier resampling
    local = np.fft.ifftshift(ndimage.median_filter(np.fft.fftshift(P), size=15))
    peaks = band & (P - local > peak_excess)
    peaks = ndimage.binary_dilation(peaks) & band

    scale = np.where(peaks, np.minimum(1.0, np.exp(local - P)), 1.0)
    correction = np.real(np.fft.ifft2(F * scale)) - resid
    taper = np.clip(ndimage.distance_transform_edt(np.pad(valid, 1))[1:-1, 1:-1] / edge_cells, 0.0, 1.0)
    out = np.where(valid, a + correction * taper, np.nan).astype(np.float32)
    return out, {"peaks": int(peaks.sum())}
