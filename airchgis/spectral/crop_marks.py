from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
import requests
from affine import Affine
from osgeo import ogr
from pyproj import Transformer
from rasterio.enums import ColorInterp, Resampling
from rasterio.features import geometry_mask
from rasterio.transform import from_origin
from rasterio.vrt import WarpedVRT
from rasterio.warp import reproject

from airchgis.data_input import parse_date, roles_from_descriptions
from airchgis.map.view import _png_b64, _to_lonlat
from airchgis.spectral import italian_orthophotos
from airchgis.spectral.linear_traces import trace_groups, wall_paths

PROFILE = {"id": "crop_marks", "name": "Crop Marks",
           "description": "Compare imagery within a field and review possible traces."}
MAX_SIDE = 1600
MAX_UPLOADS = 12
MAX_GSD = 2.0
IMAGE_DRIVERS = {".tif": "GTiff", ".tiff": "GTiff", ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG",
                 ".jp2": "JP2OpenJPEG"}


def field_geometry(vertices):
    xy = np.asarray(vertices, dtype=float)
    if xy.ndim != 2 or xy.shape[1] != 2 or not 3 <= len(xy) <= 256 or not np.isfinite(xy).all():
        raise ValueError("Draw an area with at least three distinct points.")
    lon, lat = xy.mean(axis=0)
    if not ((np.abs(xy[:, 0]) <= 180).all() and (np.abs(xy[:, 1]) <= 84).all()):
        raise ValueError("The polygon contains invalid coordinates.")
    zone = min(60, int((lon + 180) // 6) + 1)
    crs = f"EPSG:{(32600 if lat >= 0 else 32700) + zone}"
    to_metric = Transformer.from_crs(4326, crs, always_xy=True)
    ring = list(zip(*to_metric.transform(*xy.T)))
    polygon = ogr.CreateGeometryFromJson(json.dumps({"type": "Polygon", "coordinates": [ring + [ring[0]]]}))
    if len(set(ring)) != len(ring) or not polygon.IsValid() or polygon.GetArea() < 25:
        raise ValueError("Use a field polygon of at least 25 m² with a continuous, non-crossing boundary.")
    left, right, bottom, top = polygon.GetEnvelope()
    if max(right - left, top - bottom) > MAX_SIDE * MAX_GSD:
        raise ValueError("Select a field up to 3.2 km across to keep enough image detail.")
    return crs, polygon, float(lat), (left, bottom, right, top)


def _band_positions(src):
    positions = {role.name: i for i, role in enumerate(src.colorinterp, 1)
                 if role in (ColorInterp.red, ColorInterp.green, ColorInterp.blue)}
    positions.update({k: v for k, v in roles_from_descriptions(src.descriptions).items() if k == "nir"})
    if len(positions.keys() & {"red", "green", "blue"}) != 3:
        positions.update(zip(("red", "green", "blue"), (1, 2, 3) if src.count >= 3 else (1, 1, 1)))
    return positions


def _preview(bands, transform, crs):
    bands, bounds = _to_lonlat(bands, transform, crs, max_side=640)
    rgb = np.stack(bands, axis=-1)
    valid = np.isfinite(rgb).all(axis=-1)
    rgba = np.empty((*valid.shape, 4), dtype=np.uint8)
    rgba[..., :3] = np.rint(np.clip(np.nan_to_num(rgb), 0, 1) * 255).astype(np.uint8)
    rgba[..., 3] = 255 * valid
    return {"image": "data:image/png;base64," + _png_b64(rgba), "bounds": bounds}


def _label(filename, tags):
    date_text = tags.get("ACQUISITION_DATES_TILE", "")
    if date_text:
        return " / ".join(x.strip() for x in date_text.split(","))
    capture = parse_date(filename) or parse_date(tags.get("TIFFTAG_DATETIME", "").replace(":", "-", 2))
    if capture:
        return str(capture)
    match = re.search(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", filename)
    return match[1] if match else ""


def _registration(image, points):
    data = np.asarray(points, dtype=float)
    if data.ndim != 2 or data.shape[1] != 4 or not 3 <= len(data) <= 12 or not np.isfinite(data).all():
        raise ValueError("Match at least three points between the photo and the map.")
    if not ((0 <= data[:, :2]).all() and (data[:, :2] <= 1).all()
            and (np.abs(data[:, 2]) <= 180).all() and (np.abs(data[:, 3]) <= 84).all()):
        raise ValueError("The control points are outside the photo or map.")
    lon, lat = data[:, 2:].mean(axis=0)
    zone = min(60, int((lon + 180) // 6) + 1)
    crs = f"EPSG:{(32600 if lat >= 0 else 32700) + zone}"
    x, y = Transformer.from_crs(4326, crs, always_xy=True).transform(data[:, 2], data[:, 3])
    image_xy = np.column_stack((data[:, :2], np.ones(len(data))))
    coefficients, _, rank, singular = np.linalg.lstsq(image_xy, np.column_stack([x, y]), rcond=None)
    transform = Affine(*coefficients.T.ravel()) @ Affine.scale(1 / image["width"], 1 / image["height"])
    if rank < 3 or singular[-1] < .04 or abs(transform.determinant) < 1e-10:
        raise ValueError("Spread the matching points across the image and the map.")
    errors = np.linalg.norm(image_xy @ coefficients - np.column_stack([x, y]), axis=1)
    if errors.max() > 5:
        raise ValueError(f"One or more matching points differ by {errors.max():.1f} m. Check their placement.")
    return crs, transform


def _source_grid(src, image):
    return image.get("crs") or src.crs, image.get("transform") or src.transform


def _resolution(src, image, crs):
    source_crs, a = _source_grid(src, image)
    c, r = src.width / 2, src.height / 2
    points = [a @ p for p in ((c, r), (c + 1, r), (c, r + 1))]
    x, y = Transformer.from_crs(source_crs, crs, always_xy=True).transform(*zip(*points))
    return max(math.hypot(x[i] - x[0], y[i] - y[0]) for i in (1, 2))


def _read_image(scene, crs, transform, width, height):
    if "archive_year" in scene:
        array, src_transform, src_crs = italian_orthophotos.read_archive(scene, scene["window"])
        dst = np.full((3, height, width), np.nan, dtype=np.float32)
        reproject(np.moveaxis(array, -1, 0), dst, src_transform=src_transform, src_crs=src_crs,
                  dst_transform=transform, dst_crs=crs, src_nodata=np.nan, dst_nodata=np.nan,
                  resampling=Resampling.bilinear)
        return dict(zip(("red", "green", "blue"), dst))
    with rasterio.open(scene["path"]) as src:
        src_crs, src_transform = _source_grid(src, scene)
        options = dict(src_crs=src_crs, src_transform=src_transform, crs=crs, transform=transform,
                       width=width, height=height, nodata=np.nan, dtype="float32", resampling=Resampling.bilinear)
        positions = _band_positions(src)
        with WarpedVRT(src, **options) as vrt:
            bands = {role: vrt.read(pos, masked=True).filled(np.nan) for role, pos in positions.items()}
        if src.dtypes[0] == "uint8":
            return {key: value / 255 for key, value in bands.items()}
        finite = np.concatenate([a[np.isfinite(a)] for a in bands.values()])
        limit = float(np.percentile(finite, 99.9)) if finite.size else 1.0
        return {key: value / max(1, limit) for key, value in bands.items()}


def _candidate_shapes(bands, valid, transform, gsd):
    groups, vegetation = trace_groups(bands, valid, gsd)
    for score, legs in groups:
        coordinates = [[transform @ (x / gsd + .5, y / gsd + .5) for x, y in path] for path in wall_paths(legs, gsd)]
        geometry = ogr.CreateGeometryFromJson(json.dumps({"type": "MultiLineString", "coordinates": coordinates}))
        geometry = geometry.Simplify(max(.18, gsd * .52))
        index = vegetation if sum(seg.band for seg in legs) > len(legs) / 2 else "brightness"
        yield score, geometry, index


def _independent_dates(scenes):
    groups = []
    for scene in scenes:
        dates = set(re.findall(r"\b(?:19|20)\d{2}(?:-\d{2}-\d{2})?\b", scene["label"]))
        if not dates:
            continue
        overlapping = [group for group in groups if any(a.startswith(b) or b.startswith(a) for a in dates for b in group)]
        for group in overlapping:
            dates.update(group)
            groups.remove(group)
        groups.append(dates)
    return len(groups)


def _line_parts(geometry):
    if geometry.GetGeometryName() == "LINESTRING":
        return [geometry.GetPoints()]
    return [line for part in geometry for line in _line_parts(part)]


def _mapped_trace(shape, polygon, to_lonlat):
    lines = [line for segment in shape for line in _line_parts(segment.Intersection(polygon))]
    if not lines:
        return None
    coordinates = [list(zip(*to_lonlat.transform(*zip(*line)))) for line in lines]
    longest = max(lines, key=lambda line: math.dist(line[0], line[-1]))
    midpoint = tuple((a + b) / 2 for a, b in zip(longest[0], longest[-1]))
    return {"geometry": {"type": "MultiLineString", "coordinates": coordinates},
            "location": to_lonlat.transform(*midpoint), "segments": len(lines),
            "length": round(sum(math.dist(line[0], line[-1]) for line in lines))}


def _priorities(detections, crs, polygon):
    grouped = []
    for score, shape, index, scene in sorted(detections, key=lambda hit: hit[0], reverse=True):
        buffer = shape.Buffer(2)
        group = next((g for g in grouped if g["match"].Intersects(shape) and
                      shape.Intersection(g["match"]).Length() >= .55 * shape.Length() and
                      g["shape"].Intersection(buffer).Length() >= .50 * g["shape"].Length()), None)
        if group is None:
            grouped.append(dict(score=score, shape=shape, match=buffer, index=index,
                                observations={scene["id"]: (scene, shape)}))
        else:
            group["observations"].setdefault(scene["id"], (scene, shape))
    for g in grouped:
        g["dates"] = _independent_dates(scene for scene, _ in g["observations"].values())
        g["priority"] = g["score"] + .18 * min(3, max(0, g["dates"] - 1))
    to_lonlat = Transformer.from_crs(crs, 4326, always_xy=True)
    results = []
    for g in sorted(grouped, key=lambda g: g["priority"], reverse=True):
        traces = {sid: trace for sid, (_, shape) in g["observations"].items()
                  if (trace := _mapped_trace(shape, polygon, to_lonlat))}
        if not traces:
            continue
        best = next(iter(traces))
        results.append({**traces[best], "traces": traces,
                        "score": round(g["priority"], 2),
                        "best": best, "evidence": list(traces), "dates": g["dates"],
                        "reason": f"Narrow aligned traces visible in {g['index']} contrast"})
    return results


def analyse_field(vertices, images, use_archive=True):
    crs, polygon, lat, bounds = field_geometry(vertices)
    left, bottom, right, top = bounds
    min_grid = max(.25, (right - left) / MAX_SIDE, (top - bottom) / MAX_SIDE)
    messages = []
    potential = [image.copy() for image in images if image["positioned"]]
    if any(not image["positioned"] for image in images):
        messages.append("Unplaced photos were skipped. Match them to the map to include them.")
    if use_archive:
        archives, messages_from_archive = italian_orthophotos.archive_scenes(vertices)
        potential += archives
        messages += messages_from_archive
        if not archives and not messages_from_archive:
            messages.append("The national AGEA archive has no imagery for this field. You can add dated images.")
    sources = []
    for scene in potential:
        try:
            if "archive_year" in scene:
                scene["window"] = italian_orthophotos.archive_window(crs, bounds, lat, min_grid)
                native = scene["window"].resolution
            else:
                with rasterio.open(scene["path"]) as src:
                    native = _resolution(src, scene, crs)
            if not np.isfinite(native) or native > MAX_GSD:
                messages.append(f"{scene['name']}: imagery is too coarse for detailed traces (limit {MAX_GSD:g} m).")
            else:
                sources.append((native, scene))
        except (rasterio.errors.RasterioError, ValueError) as exc:
            messages.append(f"{scene['name']}: {exc}")
    if not sources:
        return {"scenes": [], "candidates": [], "messages": messages}
    geometry = json.loads(polygon.ExportToJson())
    scenes, detections = [], []
    for native, scene in sources:
        gsd = max(native, min_grid)
        width, height = math.ceil((right - left) / gsd), math.ceil((top - bottom) / gsd)
        transform = from_origin(left, top, gsd, gsd)
        mask = geometry_mask([geometry], (height, width), transform, invert=True)
        try:
            bands = _read_image(scene, crs, transform, width, height)
        except (rasterio.errors.RasterioError, requests.RequestException, OSError, ValueError) as exc:
            messages.append(f"{scene['name']}: {exc}")
            continue
        rgb = [bands[role] for role in ("red", "green", "blue")]
        valid = mask & np.logical_and.reduce([np.isfinite(a) for a in bands.values()])
        if valid.sum() < max(30, .08 * mask.sum()):
            messages.append(f"{scene['name']}: too little usable coverage inside the field.")
            continue
        for a in bands.values():
            a[~valid] = np.nan
        preview = {k: scene[k] for k in ("id", "name", "label", "credit") if k in scene}
        preview.update(_preview(rgb, transform, crs), gsd=round(gsd, 2),
                       coverage=round(100 * valid.sum() / mask.sum()),
                       manual=bool(scene.get("points") or scene.get("approximate")))
        scenes.append(preview)
        if gsd > 1.25:
            messages.append(f"{scene['name']}: detail is too low for narrow traces. Draw a smaller field or add a sharper image.")
            continue
        for score, trace, index in _candidate_shapes(bands, valid, transform, gsd):
            detections.append((score, trace, index, preview))
    candidates = _priorities(detections, crs, polygon)
    uploaded = {s["id"] for s in scenes if not s["id"].startswith("agea-")}
    default_scene = next((scene for c in candidates for scene in c["evidence"] if scene in uploaded), None)
    return {"scenes": sorted(scenes, key=lambda s: (not bool(s["label"]), s["label"], s["id"])),
            "candidates": candidates, "default_scene": default_scene, "messages": messages}


class CropMarksWorkspace:
    def __init__(self):
        self.folder = TemporaryDirectory(prefix="airchgis-field-")
        self.images = {}
        self.result = None
        self.vertices = None
        self.use_archive = True
        self.notice = ""
        self.error = False
        self.done = None

    def snapshot(self):
        return {"images": [{k: v for k, v in scene.items() if k not in ("path", "crs", "transform")}
                           for scene in self.images.values()],
                "result": self.result, "vertices": self.vertices, "archive": self.use_archive,
                "notice": self.notice, "error": self.error}

    def add(self, filename, contents):
        suffix = Path(filename).suffix.lower()
        if suffix not in IMAGE_DRIVERS:
            raise ValueError("Choose a GeoTIFF, JP2, JPG or PNG image.")
        ident = hashlib.sha256(contents).hexdigest()[:24]
        if ident in self.images:
            return
        if len(self.images) >= MAX_UPLOADS:
            raise ValueError(f"Add up to {MAX_UPLOADS} images per session.")
        path = Path(self.folder.name) / (ident + suffix)
        path.write_bytes(contents)
        try:
            with rasterio.open(path, driver=IMAGE_DRIVERS[suffix]) as src:
                tags = src.tags()
                scene = {"id": ident, "path": str(path), "name": Path(filename).stem,
                         "label": _label(filename, tags), "positioned": bool(src.crs and src.transform != Affine.identity()),
                         "width": src.width, "height": src.height}
                if tags.get("COPYRIGHT"):
                    scene["credit"] = tags["COPYRIGHT"]
                if tags.get("GEOREFERENCE") == "approximate":
                    scene["approximate"] = True
                if not scene["positioned"]:
                    scale = min(1, 480 / max(src.width, src.height))
                    positions = _band_positions(src)
                    rgb = src.read([positions[role] for role in ("red", "green", "blue")],
                                   out_shape=(3, max(1, round(src.height * scale)), max(1, round(src.width * scale))),
                                   resampling=Resampling.average)
                    if rgb.dtype != np.uint8:
                        rgb = (np.clip(rgb / max(1, np.percentile(rgb, 99.5)), 0, 1) * 255).astype(np.uint8)
                    scene["photo"] = "data:image/png;base64," + _png_b64(np.moveaxis(rgb, 0, -1))
        except Exception:
            path.unlink(missing_ok=True)
            raise
        self.images[ident] = scene
        self.result = None

    def handle(self, event):
        self.notice, self.error = "", False
        try:
            action = event["action"]
            if action == "crop_marks_run":
                self.result = None
                result = analyse_field(event["vertices"], self.images.values(), bool(event.get("archive", True)))
                self.vertices, self.use_archive, self.result = event["vertices"], bool(event.get("archive", True)), result
            elif action == "crop_marks_remove":
                scene = self.images.pop(event["id"])
                Path(scene["path"]).unlink(missing_ok=True)
                self.result = None
            elif action == "crop_marks_date":
                value = event.get("date", "")
                scene = self.images[event["id"]]
                if value != scene["label"]:
                    if value and not re.fullmatch(r"(19|20)\d{2}", value):
                        date.fromisoformat(value)
                    scene["label"] = value
                    self.result = None
            elif action == "crop_marks_place":
                scene = self.images[event["id"]]
                scene["crs"], scene["transform"] = _registration(scene, event["points"])
                scene["positioned"] = True
                scene["points"] = event["points"]
                self.result = None
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, rasterio.errors.RasterioError) as exc:
            self.notice, self.error = str(exc), True
        finally:
            self.done = event.get("nonce")
