from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from math import cos, floor, radians
from pathlib import Path
import re

import numpy as np
import requests
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds

from airchgis.data_input import WORKSPACE_DIR, parse_date
from airchgis.terrain.imagery import HALF_WORLD, _tile

PORTAL = "https://geoportale.agea.gov.it"
IMAGES = PORTAL + "/image/rest/services/AgEA"
COVERAGE = PORTAL + "/server/rest/services/AgEA"
MAX_ZOOM = 18
MAX_TILES = 128
CREDIT = "© AGEA – Agenzia per le Erogazioni in Agricoltura · CC BY 4.0"


@dataclass(frozen=True)
class ArchiveWindow:
    zoom: int
    cols: range
    rows: range
    step: float
    resolution: float


def _get_json(url, **params):
    response = requests.get(url, params={"f": "json", **params}, timeout=8)
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise ValueError(data["error"].get("message", "AGEA service error"))
    return data


def archive_years():
    services = _get_json(IMAGES).get("services", [])
    return sorted({int(hit[1]) for service in services
                   if (hit := re.fullmatch(r"AgEA/Ortofoto_AgEA_(20\d{2})", service["name"]))})


def archive_scenes(vertices):
    lon, lat = np.asarray(vertices, dtype=float).T
    bounds = ",".join(map(str, (lon.min(), lat.min(), lon.max(), lat.max())))
    ring = [[float(x), float(y)] for x, y in vertices]
    xy = np.column_stack((lon - lon[0], lat - lat[0]))
    if np.sum(xy[:, 0] * np.roll(xy[:, 1], -1) - xy[:, 1] * np.roll(xy[:, 0], -1)) > 0:
        ring.reverse()
    geometry = json.dumps({"rings": [ring + [ring[0]]], "spatialReference": {"wkid": 4326}})
    try:
        years = archive_years()
    except (requests.RequestException, ValueError) as exc:
        return [], [f"AGEA catalogue unavailable: {exc}"]

    def discover(year):
        try:
            data = _get_json(f"{COVERAGE}/Quadro_Unione_{year}/MapServer/identify",
                             geometry=geometry, geometryType="esriGeometryPolygon", sr=4326,
                             layers="all", tolerance=0, mapExtent=bounds, imageDisplay="600,600,96",
                             returnGeometry="false")
        except (requests.RequestException, ValueError) as exc:
            return None, f"AGEA {year} coverage could not be checked: {exc}"
        records = [{key.lower(): value for key, value in entry.get("attributes", {}).items()}
                   for entry in data.get("results", [])]
        records = [record for record in records if "elementi" in record]
        if not records:
            return None, None
        dates = sorted({str(parsed) for record in records
                        for value in re.split(r"[,; ]+", record.get("date_volo") or "")
                        if (parsed := parse_date(value))})
        return {"id": f"agea-{year}", "name": f"AGEA {year}", "label": " / ".join(dates) or str(year),
                "credit": CREDIT, "archive_year": year}, None

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(discover, years))
    return [scene for scene, _ in found if scene], [message for _, message in found if message]


def archive_window(crs, bounds, latitude, analysis_grid):
    left, bottom, right, top = transform_bounds(crs, "EPSG:3857", *bounds)
    for zoom in range(MAX_ZOOM, -1, -1):
        step = 2 * HALF_WORLD / 2 ** zoom
        resolution = step * cos(radians(latitude)) / 256
        cols = range(floor((left + HALF_WORLD) / step), floor((right + HALF_WORLD) / step) + 1)
        rows = range(floor((HALF_WORLD - top) / step), floor((HALF_WORLD - bottom) / step) + 1)
        if len(cols) * len(rows) <= MAX_TILES and (2 * resolution > analysis_grid or zoom == 0):
            return ArchiveWindow(zoom, cols, rows, step, resolution)
    raise ValueError("The field is outside the AGEA imagery grid.")


def read_archive(scene, window):
    year = scene["archive_year"]
    zoom, cols, rows, step = window.zoom, window.cols, window.rows, window.step
    template = (f"{IMAGES}/Ortofoto_AgEA_{year}/ImageServer/WMTS/tile/1.0.0/"
                f"AgEA_Ortofoto_AgEA_{year}/default/GoogleMapsCompatible/{{z}}/{{y}}/{{x}}")
    cache = Path(WORKSPACE_DIR) / "cache" / "agea"
    tiles = [(x, y) for y in rows for x in cols]
    mosaic = np.full((256 * len(rows), 256 * len(cols), 3), np.nan, dtype=np.float32)

    def fetch(pair):
        try:
            return _tile(template, zoom, *pair, cache)
        except (requests.RequestException, OSError):
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        for (x, y), tile in zip(tiles, pool.map(fetch, tiles)):
            if tile is not None and np.ptp(tile) > 0:
                r, c = 256 * (y - rows.start), 256 * (x - cols.start)
                mosaic[r:r + 256, c:c + 256] = tile / np.float32(255)
    transform = from_origin(-HALF_WORLD + cols.start * step, HALF_WORLD - rows.start * step,
                            step / 256, step / 256)
    return mosaic, transform, "EPSG:3857"
