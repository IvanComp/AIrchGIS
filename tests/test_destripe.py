import unittest

import numpy as np

from airchgis.terrain.destripe import destripe


def terrain(n=400):
    rng = np.random.default_rng(0)
    yy, xx = np.mgrid[:n, :n]
    z = (np.sin(xx / 40) + np.cos(yy / 55)) * 5 + rng.normal(0, 0.02, (n, n))
    z[(xx - 200) ** 2 + (yy - 200) ** 2 < 30 ** 2] += 0.5
    return z, yy, xx


class DestripeTests(unittest.TestCase):
    def test_removes_periodic_stripes_and_keeps_terrain(self):
        z, yy, xx = terrain()
        striped = z + 0.08 * np.sin(2 * np.pi * (yy * np.cos(.03) + xx * np.sin(.03)) / 9.3)
        striped[:30, :50] = np.nan
        clean, info = destripe(striped)
        inner = (slice(40, -40), slice(40, -40))
        self.assertTrue(info["peaks"])
        self.assertLess(np.std((clean - z)[inner]), 0.4 * np.std((striped - z)[inner]))
        self.assertTrue(np.isnan(clean[:30, :50]).all())
        self.assertTrue(np.isfinite(clean[30:, 50:]).all())
        self.assertAlmostEqual(np.nanmean(clean[170:230, 170:230] - z[170:230, 170:230]), 0, places=2)

    def test_leaves_clean_terrain_almost_unchanged(self):
        z, _, _ = terrain()
        clean, _ = destripe(z)
        self.assertLess(np.abs(clean - z)[40:-40, 40:-40].max(), 0.06)

    def test_pure_noise_is_untouched(self):
        z = np.random.default_rng(1).normal(0, 0.02, (300, 300))
        clean, info = destripe(z)
        self.assertEqual(info, {"peaks": 0})
        np.testing.assert_allclose(clean, z, atol=1e-6)


if __name__ == "__main__":
    unittest.main()
