import io
import json
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
from pyproj import Transformer
from osgeo import ogr
from rasterio.io import MemoryFile
from rasterio.transform import from_origin

from airchgis.spectral.crop_marks import CropMarksWorkspace, analyse_field, field_geometry
from airchgis.spectral.italian_orthophotos import MAX_TILES, archive_scenes, archive_window
from airchgis.spectral.linear_traces import (
    Segment, _parallel_traces, _supported_paths, _traces_at_multiple_widths, trace_groups, wall_paths,
)


def rectangle(x, y, right, top):
    tx = Transformer.from_crs(32632, 4326, always_xy=True)
    return [list(tx.transform(a, b)) for a, b in [(x, y), (right, y), (right, top), (x, top)]]


def scene(seed, trace, transform):
    rng = np.random.default_rng(seed)
    values = np.clip(120 + rng.normal(0, 2, (3, 256, 256)), 0, 255).astype(np.uint8)
    if trace:
        for r, c in [(58, 68), (171, 168)]:
            values[:, r:r + 4, c:c + 52] = 59
            values[:, r + 42:r + 46, c:c + 52] = 59
            values[:, r:r + 46, c:c + 4] = 59
            values[:, r:r + 46, c + 48:c + 52] = 59
    with MemoryFile() as mem:
        with mem.open(driver="GTiff", width=256, height=256, count=3, dtype="uint8",
                      crs="EPSG:32632", transform=transform, photometric="RGB") as ds:
            ds.write(values)
        return mem.read()


class CropMarksTests(unittest.TestCase):
    def setUp(self):
        self.left, self.top = 653700, 4859700
        self.transform = from_origin(self.left, self.top, .5, .5)
        self.field = rectangle(self.left + 10, self.top - 71, self.left + 70, self.top - 10)
        self.workspace = CropMarksWorkspace()
        self.addCleanup(self.workspace.folder.cleanup)

    def add(self, date, seed, trace):
        self.workspace.add(date + ".tif", scene(seed, trace, self.transform))

    def test_single_scene_and_temporal_support_stay_inside_field(self):
        self.add("2017-05-22", 7, True)
        self.add("2020-05-22", 4, False)
        result = analyse_field(self.field, self.workspace.images.values(), False)
        self.assertTrue(result["candidates"])
        labels = {s["id"]: s["label"] for s in result["scenes"]}
        best = result["candidates"][0]
        self.assertEqual(labels[best["best"]], "2017-05-22")
        self.assertEqual(best["dates"], 1)
        self.add("2023-05-22", 8, True)
        result = analyse_field(self.field, self.workspace.images.values(), False)
        self.assertGreaterEqual(result["candidates"][0]["dates"], 2)
        area = ogr.CreateGeometryFromJson(json.dumps({"type": "Polygon", "coordinates": [self.field + self.field[:1]]}))
        for candidate in result["candidates"]:
            geom = ogr.CreateGeometryFromJson(json.dumps(candidate["geometry"]))
            self.assertTrue(area.Contains(geom))

    def test_bad_field_and_archive_failure(self):
        with self.assertRaises(ValueError):
            field_geometry([self.field[i] for i in (0, 2, 1, 3)])
        self.add("2017-05-22", 7, True)
        with patch("airchgis.spectral.italian_orthophotos.archive_scenes", return_value=([], ["Archive timeout"])):
            result = analyse_field(self.field, self.workspace.images.values())
        self.assertEqual(len(result["scenes"]), 1)
        self.assertIn("Archive timeout", result["messages"])

    def test_align_an_unreferenced_photo(self):
        rgb = Image.fromarray(np.random.default_rng(9).integers(75, 160, (256, 256, 3), dtype=np.uint8))
        buffer = io.BytesIO()
        rgb.save(buffer, format="PNG")
        self.workspace.add("field.png", buffer.getvalue())
        image = next(iter(self.workspace.images.values()))
        self.assertFalse(image["positioned"])
        transform = Transformer.from_crs(32632, 4326, always_xy=True)
        points = []
        for fx, fy in [(.1, .1), (.85, .1), (.1, .85), (.85, .85)]:
            x, y = self.transform @ (256 * fx, 256 * fy)
            points.append([fx, fy, *transform.transform(x, y)])
        self.workspace.handle({"action": "crop_marks_place", "id": image["id"], "points": points})
        self.assertFalse(self.workspace.error, self.workspace.notice)
        self.assertTrue(image["positioned"])
        result = analyse_field(self.field, self.workspace.images.values(), False)
        self.assertEqual(result["scenes"][0]["coverage"], 100)

    def test_missing_archive_with_no_photos(self):
        with patch("airchgis.spectral.italian_orthophotos.archive_scenes", return_value=([], [])):
            result = analyse_field(self.field, [])
        self.assertFalse(result["scenes"])
        self.assertFalse(result["candidates"])
        self.assertIn("no imagery", result["messages"][0])

    def test_archive_accepts_regional_metadata_capitalization(self):
        with patch("airchgis.spectral.italian_orthophotos.archive_years", return_value=[2024]), \
             patch("airchgis.spectral.italian_orthophotos._get_json", return_value={
                 "results": [{"attributes": {"Elementi": "160033", "Date_Volo": "20240728, 20240526"}}]
             }):
            sources, messages = archive_scenes(self.field)
        self.assertEqual(sources[0]["label"], "2024-05-26 / 2024-07-28")
        self.assertEqual(messages, [])

    def test_archive_adjusts_resolution_for_large_fields(self):
        crs, _, lat, bounds = field_geometry(self.field)
        self.assertEqual(archive_window(crs, bounds, lat, .25).zoom, 18)

        large_field = rectangle(self.left, self.top - 3000, self.left + 3000, self.top)
        crs, _, lat, bounds = field_geometry(large_field)
        window = archive_window(crs, bounds, lat, 3000 / 1600)
        self.assertLess(window.zoom, 18)
        self.assertLessEqual(len(window.cols) * len(window.rows), MAX_TILES)
        self.assertLessEqual(window.resolution, 2)

        source = {"id": "agea-2022", "name": "AGEA 2022", "label": "2022", "archive_year": 2022}
        with patch("airchgis.spectral.italian_orthophotos.archive_scenes", return_value=([source], [])), \
             patch("airchgis.spectral.italian_orthophotos.read_archive", side_effect=ValueError("Test window")) as read:
            result = analyse_field(large_field, [])
        self.assertEqual(read.call_args.args[1], window)
        self.assertEqual(result["messages"], ["AGEA 2022: Test window"])

    def test_round_marks_and_parallel_crop_rows_do_not_make_a_structure(self):
        y, x = np.mgrid[:160, :180]
        value = np.full((160, 180), .47, dtype=np.float32)
        for cx, cy in [(70, 52), (110, 91), (80, 125)]:
            value -= .17 * np.exp(-((x - cx) ** 2 + (y - cy) ** 2) / 95)
        value += .04 * np.cos((y - .15 * x) * np.pi / 6)
        bands = dict.fromkeys(("red", "green", "blue"), value)
        groups, _ = trace_groups(bands, np.ones(value.shape, dtype=bool), .5)
        self.assertEqual(groups, [])

    def test_trace_stops_across_a_gap_without_image_evidence(self):
        response = np.zeros((11, 40))
        response[4, 2:17] = .8
        response[6, 23:38] = .8
        paths = _supported_paths(response, 5, slice(2, 38), .5, .5)
        self.assertEqual(len(paths), 2)
        np.testing.assert_array_equal(paths[0][[0, -1]], [[2, 4], [16, 4]])
        np.testing.assert_array_equal(paths[1][[0, -1]], [[23, 6], [37, 6]])

    def test_recover_measured_parallel_side_beyond_the_nearby_search(self):
        def segment(x, y, response):
            path = np.column_stack((x, np.full(len(x), y)))
            return Segment(path[[0, -1]], 0, float(x[-1] - x[0]), response, 0, (path,))

        core = segment(np.arange(24, dtype=float), 0, .9)
        side = segment(np.arange(3, 25, dtype=float), 6, .6)
        distant = segment(np.arange(3, 25, dtype=float), 11, .8)
        weak = segment(np.arange(4, 26, dtype=float), 4, .4)
        self.assertEqual(_parallel_traces([side, distant, weak], [core]), [side])

    def test_refined_trace_stops_at_corner_and_requires_support_at_second_width(self):
        def segment(x, y, angle):
            path = np.column_stack((x, y))
            return Segment(path[[0, -1]], angle, float(np.linalg.norm(path[-1] - path[0])), .8, 0, (path,))

        axis = np.arange(0, 20, .5)
        side = segment(np.zeros(6), np.arange(0, 3, .5), 90)
        first = segment(axis + 1, np.full(len(axis), 8), 0)
        second = segment(axis + 1, np.full(len(axis), 12), 0)
        direction = np.arange(-8, 12, .5)
        cross = segment(direction, np.zeros(len(direction)), 0)
        known = [side, first, second]
        alternatives = [(1., known + [cross])]
        self.assertEqual(_traces_at_multiple_widths(known, alternatives, [first, second]), [])
        recovered = _traces_at_multiple_widths(known, alternatives, [first, second, cross])
        self.assertEqual(len(recovered), 1)
        self.assertGreaterEqual(recovered[0].paths[0][0, 0], 0)
        self.assertGreater(recovered[0].paths[0][-1, 0], 10)

    def test_wall_straightening_keeps_curves_and_only_joins_observed_corners(self):
        def segment(path, angle):
            ends = path[[0, -1]]
            return Segment(ends, angle, float(np.linalg.norm(ends[1] - ends[0])), .8, 0, (path,))

        x = np.linspace(-5, .25, 30)
        y = np.linspace(-.25, 5, 30)
        noisy = segment(np.column_stack((x, .11 * np.sin(x * 9))), 0)
        vertical = segment(np.column_stack((np.zeros(len(y)), y)), 90)
        corner, upright = wall_paths([noisy, vertical], .25)
        self.assertEqual(len(corner), 2)
        np.testing.assert_array_equal(corner[-1], upright[0])

        distant_x = x - 1.5
        separated = segment(np.column_stack((distant_x, np.zeros(len(x)))), 0)
        first, second = wall_paths([separated, vertical], .25)
        self.assertGreater(np.linalg.norm(first[-1] - second[0]), 1)

        arc = segment(np.column_stack((x, .25 * x ** 2)), 0)
        np.testing.assert_array_equal(wall_paths([arc], .25)[0], arc.paths[0])
