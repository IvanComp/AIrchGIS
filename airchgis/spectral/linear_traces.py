from dataclasses import dataclass, replace
from itertools import combinations
import math

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

from airchgis.spectral import local_engine


@dataclass
class Segment:
    endpoints: np.ndarray
    angle: float
    length: float
    response: float
    band: int
    paths: tuple


def _distance(a, b):
    return abs((a - b + 90) % 180 - 90)


def _corner(a, b):
    directions = np.column_stack((a.endpoints[1] - a.endpoints[0], b.endpoints[0] - b.endpoints[1]))
    position = np.linalg.solve(directions, b.endpoints[0] - a.endpoints[0])
    ends = np.rint(position).clip(0, 1).astype(int)
    error = np.abs(position - ends) * (a.length, b.length)
    if error.max() <= 3.6:
        return ends[0], ends[1], np.linalg.norm(error)
    return None


def _parallel_overlap(a, b):
    axis = (a.endpoints[1] - a.endpoints[0]) / a.length
    left, right = a.endpoints @ axis
    start, end = sorted(b.endpoints @ axis)
    return max(0, min(end, right) - max(start, left)), abs(np.linalg.det(
        np.stack((axis, b.endpoints.mean(axis=0) - a.endpoints.mean(axis=0)))))


def _distinct_segments(proposals):
    kept = []
    for seg in sorted(proposals, key=lambda s: s.response, reverse=True):
        for existing in kept:
            if _distance(seg.angle, existing.angle) > 10:
                continue
            overlap, separation = _parallel_overlap(seg, existing)
            if separation < 1.6 and overlap > .55 * min(seg.length, existing.length):
                break
        else:
            kept.append(seg)
            if len(kept) == 240:
                break
    return kept


def _inputs(bands, valid, gsd):
    indices = local_engine.indices(bands)
    veg_index, vegetation = local_engine.vegetation_index(indices)
    brightness = indices["Brightness"]
    valid_float = valid.astype(np.float32)

    def smooth(values, width):
        weights = ndimage.gaussian_filter(valid_float, width / gsd)
        return ndimage.gaussian_filter(np.where(valid, values, 0), width / gsd) / np.maximum(weights, 1e-5)

    light = smooth(brightness, .65)
    shadow = valid & (light < np.median(light[valid]) * .69)
    interior = ndimage.distance_transform_edt(np.pad(valid, 1))[1:-1, 1:-1] * gsd
    support = valid & (interior > max(2.5, 3 * gsd))
    if shadow.any():
        shadow_core = ndimage.distance_transform_edt(shadow) * gsd >= 1.8
        if shadow_core.any():
            support &= ndimage.distance_transform_edt(~shadow_core) * gsd > 3.0
    values = []
    for a, min_sd in ((brightness, .012), (vegetation, .025)):
        smoothed = smooth(a, .39)
        smoothed[~valid] = np.nan
        contrast = local_engine.local_z(smoothed, max(3, round(12 / gsd)), min_sd)
        values.append(np.where(support, np.clip(np.nan_to_num(contrast), -4, 4), 0))
    return np.asarray(values, dtype=np.float32), support, veg_index


def _stripe_response(values, mask, width, length):
    before = np.roll(values, width, axis=1)
    after = np.roll(values, -width, axis=1)
    valid = mask & np.roll(mask, width, axis=0) & np.roll(mask, -width, axis=0)
    valid[:width] = valid[-width:] = False
    left = ndimage.uniform_filter1d((values - before) * valid, size=length, axis=2)
    right = ndimage.uniform_filter1d((values - after) * valid, size=length, axis=2)
    bilateral = np.where(left * right > 0, np.minimum(np.abs(left), np.abs(right)), 0)
    support = ndimage.uniform_filter1d(valid.astype(np.float32), size=length, axis=1) >= .85
    return np.where(support, bilateral.max(axis=0), 0), bilateral.argmax(axis=0), valid


def _supported_paths(response, row, interval, gsd, cutoff):
    radius = max(1, round(.7 / gsd))
    lower = max(0, row - radius)
    upper = min(response.shape[0], row + radius + 1)
    columns = np.arange(interval.start, interval.stop)
    stripe = response[lower:upper, interval]
    across = stripe.argmax(axis=0) + lower
    strength = response[across, columns]
    supported = strength >= cutoff
    if supported.mean() < .58:
        return ()
    paths = []
    for (run,) in ndimage.find_objects(ndimage.label(supported)[0]):
        if (run.stop - run.start - 1) * gsd < 2.8:
            continue
        points = np.column_stack((columns[run], across[run]))
        jumps = np.flatnonzero(np.abs(np.diff(points[:, 1])) * gsd > 1.0) + 1
        for path in np.split(points, jumps):
            if (len(path) - 1) * gsd >= 2.8:
                paths.append(path)
    return tuple(paths)


def _segment_banks(values, mask, gsd):
    centre = (np.asarray(mask.shape[::-1]) - 1) / 2
    window = max(3, round(9 / gsd))
    peaks_width = max(3, round(1.5 / gsd))
    gap = max(1, round(1.25 / gsd))
    widths = [frozenset(max(2, round(distance / gsd)) for distance in distances)
              for distances in ((.9, 1.65), (.7, 1.2, 1.75), (.85, 1.35, 1.95))]
    offsets = sorted(set.union(*map(set, widths)))
    proposals = []
    for degree in np.arange(0, 180, 7.5):
        rad = math.radians(degree)
        rotation = np.array([[math.cos(rad), math.sin(rad)], [-math.sin(rad), math.cos(rad)]])
        channels = ndimage.rotate(values, degree, axes=(1, 2), order=1, prefilter=False)
        rotated = ndimage.rotate(mask, degree, order=0, prefilter=False)
        y, x = (np.asarray(rotated.shape) - 1) / 2
        for width in offsets:
            contrast, driver, valid = _stripe_response(channels, rotated, width, window)
            if not valid.any():
                continue
            cut = max(.34, float(np.percentile(contrast[valid], 97)))
            local, _, _ = _stripe_response(channels, rotated, width, max(3, round(2.5 / gsd)))
            widened = ndimage.maximum_filter1d(contrast, size=peaks_width, axis=0)
            peak = (contrast >= widened) & (contrast > .25)
            for row in np.flatnonzero(np.any(peak & (contrast > cut), axis=1)):
                contiguous = ndimage.binary_closing(widened[row] > cut * .76, iterations=gap)
                for (interval,) in ndimage.find_objects(ndimage.label(contiguous)[0]):
                    i, j = interval.start, interval.stop
                    length = (j - i - 1) * gsd
                    if not 7 <= length <= 90 or peak[row, interval].mean() < .18:
                        continue
                    response = contrast[row, interval]
                    if response.max() < cut:
                        continue
                    paths = _supported_paths(local, row, interval, gsd, max(.29, cut * .62))
                    if not paths or sum(len(path) for path in paths) / (j - i) < .44:
                        continue
                    weight = (.65 * response.mean() + .35 * np.percentile(response, 80))
                    weight *= min(1.3, (length / 10) ** .24)
                    ends = np.array([[i - x, row - y], [j - 1 - x, row - y]])
                    points = tuple(((path - (x, y)) @ rotation + centre) * gsd for path in paths)
                    proposals.append((width, Segment((ends @ rotation + centre) * gsd, degree, length,
                                                     float(weight), int(driver[row, i + response.argmax()]), points)))
    banks = {bank: _distinct_segments(seg for width, seg in proposals if width in bank)
             for bank in dict.fromkeys(widths)}
    return tuple(banks[bank] for bank in widths)


def _row_direction(segments):
    angles = np.arange(0, 180, 7.5)
    longer = [s for s in segments if s.length >= 8 and s.response >= .48]
    families = [[s for s in longer if _distance(s.angle, a) <= 10] for a in angles]
    counts = [sum(min(35, s.length) * s.response ** 2 for s in family) for family in families]
    mode = int(np.argmax(counts))
    if counts[mode] <= .13 * sum(counts):
        return None
    for base in families[mode][:10]:
        axis = (base.endpoints[1] - base.endpoints[0]) / base.length
        perpendicular = np.array([-axis[1], axis[0]])
        offsets = [0.0]
        for s in families[mode]:
            offset = (s.endpoints.mean(axis=0) - base.endpoints.mean(axis=0)) @ perpendicular
            overlap, _ = _parallel_overlap(base, s)
            if abs(offset) <= 22 and overlap >= .35 * min(base.length, s.length):
                if all(abs(offset - old) > 2.5 for old in offsets):
                    offsets.append(offset)
        if len(offsets) >= 4:
            return angles[mode]
    return None


def _angular_groups(segments):
    row_direction = _row_direction(segments)
    if row_direction is not None:
        filtered = [s for s in segments if _distance(s.angle, row_direction) >= 17]
    else:
        filtered = segments
    if len(filtered) < 2:
        return []
    centers = np.asarray([s.endpoints.mean(axis=0) for s in filtered])
    scores = []
    for i, j in combinations(range(len(filtered)), 2):
        a, b = filtered[i], filtered[j]
        if abs(90 - _distance(a.angle, b.angle)) > 15:
            continue
        if np.linalg.norm(centers[i] - centers[j]) > .5 * (a.length + b.length) + 5.1:
            continue
        join = _corner(a, b)
        if join is None or max(a.length, b.length) < 10:
            continue
        third = None
        for parallel, connector, endpoint in ((a, b, join[1]), (b, a, join[0])):
            for k, c in enumerate(filtered):
                if c is a or c is b or _distance(c.angle, parallel.angle) > 10:
                    continue
                if np.linalg.norm(centers[k] - connector.endpoints[1 - endpoint]) > .5 * c.length + 5.1:
                    continue
                next_join = _corner(connector, c)
                if next_join is None or next_join[0] == endpoint:
                    continue
                overlap, separation = _parallel_overlap(parallel, c)
                if overlap >= .40 * min(parallel.length, c.length) and 4.5 <= separation <= 65:
                    if third is None or c.response > filtered[third].response:
                        third = k
        if third is None and (join[2] > 1.85 or min(a.length, b.length) < 9.5
                              or min(a.response, b.response) < .60):
            continue
        traces = (i, j) if third is None else (i, j, third)
        legs = [filtered[k] for k in traces]
        response = float(np.exp(np.mean(np.log([s.response for s in legs]))))
        evidence = response * (min(40, sum(s.length for s in legs)) / 20) ** .32
        evidence *= (1.2 if third is not None else 1) / (1 + .08 * join[2])
        if evidence >= .67:
            scores.append((evidence, traces, legs))
    kept = []
    ordered = sorted(scores, key=lambda s: s[0], reverse=True)
    if not ordered:
        return []
    minimum = max(.70, .90 * ordered[0][0])
    for score, members, legs in ordered:
        if score < minimum:
            break
        if any(len(set(members) & used) >= 2 for _, used, _ in kept):
            continue
        kept.append((score, set(members), legs))
        if len(kept) == 4:
            break
    return [(score, legs) for score, _, legs in kept]


def _nearby_traces(segments, legs):
    samples = np.concatenate([path for leg in legs for path in leg.paths])
    centre = samples.mean(axis=0)
    nearby = [s for s in segments if s.response >= .48 and s.length >= 9.5
              and not any(s is leg for leg in legs) and np.linalg.norm(s.endpoints.mean(axis=0) - centre) < 25]
    if not nearby:
        return []

    def axis_distance(a, b):
        return abs((a - b + 45) % 90 - 45)

    angles = [a for a in np.arange(0, 90, 7.5) if min(axis_distance(a, leg.angle) for leg in legs) <= 9]
    direction = max(angles, key=lambda a: sum(s.length * s.response * max(0, 1 - axis_distance(a, s.angle) / 11)
                                             for s in nearby))
    tree = cKDTree(samples)
    extra = []
    for s in nearby:
        if s.response < .53 or axis_distance(direction, s.angle) > 8:
            continue
        distance, _ = tree.query(np.concatenate(s.paths))
        if distance.min() <= 4.5 and np.mean(distance < 1.6) <= .55:
            extra.append(s)
            if len(extra) == 3:
                break
    return extra


def _parallel_traces(segments, legs):
    samples = np.concatenate([path for leg in legs for path in leg.paths])
    tree = cKDTree(samples)
    candidates = []
    for segment in segments:
        if segment.length < 15 or segment.response < .50 or any(segment is leg for leg in legs):
            continue
        alignment = 0
        for leg in legs:
            if _distance(segment.angle, leg.angle) > 7.5:
                continue
            overlap, separation = _parallel_overlap(leg, segment)
            if 2.7 <= separation <= 9.5:
                alignment = max(alignment, overlap / min(segment.length, leg.length))
        if alignment < .65:
            continue
        distance, _ = tree.query(np.concatenate(segment.paths))
        if distance.min() <= 10 and np.mean(distance < 1.6) <= .35:
            strength = segment.response * (1 + .035 * min(segment.length, 30)) * alignment ** .35
            candidates.append((strength, segment))
    return [segment for _, segment in sorted(candidates, key=lambda item: item[0], reverse=True)[:2]]


def _expanded_groups(segments):
    groups = []
    for score, legs in _angular_groups(segments):
        expanded = legs + _nearby_traces(segments, legs)
        groups.append((score, expanded + _parallel_traces(segments, expanded)))
    return groups


def _samples(legs):
    return np.concatenate([path for leg in legs for path in leg.paths])


def _corner_limit(segment, legs, existing):
    axis = (segment.endpoints[1] - segment.endpoints[0]) / segment.length
    samples = _samples([segment])
    for leg in legs:
        if abs(90 - _distance(segment.angle, leg.angle)) > 15:
            continue
        distance = cKDTree(_samples([leg])).query(samples)[0]
        nearest = distance.argmin()
        contact = samples[nearest]
        if distance[nearest] > 1.1 or np.linalg.norm(leg.endpoints - contact, axis=1).min() > 3.5:
            continue
        positions = (samples - contact) @ axis
        if positions.min() > -3 or positions.max() < 3:
            continue
        inward = np.mean((existing - contact) @ axis > 0)
        if inward >= .74 or inward <= .26:
            return contact, axis if inward >= .74 else -axis
    return None


def _traces_at_multiple_widths(legs, alternatives, checks):
    existing = _samples(legs)
    viewed = cKDTree(existing)
    matches = (((viewed.query(_samples(group))[0] < 2).mean(), group) for _, group in alternatives)
    overlap, nearest = max(matches, key=lambda match: match[0])
    if overlap < .30:
        return []
    extra = []
    for segment in nearest:
        matching = [line for check in checks if _distance(check.angle, segment.angle) <= 7.5
                    for line in check.paths]
        if not matching:
            continue
        samples = _samples([segment])
        distances = viewed.query(samples)[0]
        confirmed = cKDTree(np.concatenate(matching))
        if distances.min() > 6 or np.mean(distances < 1) >= .94 or np.mean(confirmed.query(samples)[0] < 1.3) < .30:
            continue
        corner = _corner_limit(segment, legs, existing)
        parts = []
        for path in segment.paths:
            available = (confirmed.query(path)[0] <= 1.3) & (viewed.query(path)[0] > .8)
            if corner is not None:
                contact, inward = corner
                available &= (path - contact) @ inward >= -.25
            for (run,) in ndimage.find_objects(ndimage.label(available)[0]):
                part = path[run]
                if len(part) >= 6 and np.linalg.norm(part[-1] - part[0]) >= 2.6:
                    parts.append(part)
        if parts:
            extra.append(replace(segment, paths=tuple(parts)))
            viewed = cKDTree(np.concatenate((existing, _samples(extra))))
    return extra


def trace_groups(bands, valid, gsd):
    values, support, index = _inputs(bands, valid, gsd)
    if support.sum() < 40:
        return [], index
    primary, narrower, checks = _segment_banks(values, support, gsd)
    groups = _expanded_groups(primary)
    if not groups or narrower is primary or narrower is checks:
        return groups, index
    alternatives = _expanded_groups(narrower)
    if alternatives and checks:
        groups = [(score, legs + _traces_at_multiple_widths(legs, alternatives, checks))
                  for score, legs in groups]
    return groups, index


def _straight_wall(path, tolerance):
    centre = path.mean(axis=0)
    offsets = path - centre
    _, vectors = np.linalg.eigh(offsets.T @ offsets)
    direction = vectors[:, -1]
    stations = offsets @ direction
    residuals = np.abs(offsets @ vectors[:, 0])
    if np.quantile(residuals, .9) > .67 * tolerance or residuals.max() > tolerance:
        return path
    return centre + stations[[0, -1], None] * direction


def wall_paths(legs, gsd):
    tolerance = min(.85, max(.52, 2 * gsd))
    samples = [path for leg in legs for path in leg.paths]
    walls = [_straight_wall(path, tolerance) for path in samples]
    straight = [i for i, wall in enumerate(walls) if len(wall) == 2]
    for i, j in combinations(straight, 2):
        first, second = walls[i], walls[j]
        direction = first[1] - first[0]
        crossing = second[1] - second[0]
        lengths = np.linalg.norm([direction, crossing], axis=1)
        if abs(direction @ crossing) > .65 * lengths.prod():
            continue
        position = np.linalg.solve(np.column_stack((direction, -crossing)), second[0] - first[0])
        if not np.all((position >= 0) & (position <= 1)):
            continue
        ends = np.rint(position).astype(int)
        if np.max(np.abs(position - ends) * lengths) > tolerance:
            continue
        corner = first[0] + position[0] * direction
        if any(np.linalg.norm(samples[k] - corner, axis=1).min() > tolerance for k in (i, j)):
            continue
        first[ends[0]] = second[ends[1]] = corner
    return walls
