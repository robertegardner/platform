import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import goes_gallery as gg  # noqa: E402

NUMPY = gg.np is not None

# Registration ground truth (validated repeatedly this project): Cape Girardeau
# (37.30, -89.52) sits at pixel (2104.8, 875.6) on the 5424^2 ABI fixed grid.
CAPE = (37.30, -89.52)
CAPE_PX = (2104.8, 875.6)


class SyntheticCfgTest(unittest.TestCase):
    def test_cape_ground_truth(self):
        f = gg.projector(gg._synthetic_fd_cfg())
        col, row = f(*CAPE)
        self.assertAlmostEqual(col, CAPE_PX[0], delta=1.5)
        self.assertAlmostEqual(row, CAPE_PX[1], delta=1.5)


@unittest.skipUnless(NUMPY, "numpy required")
class VectorizedScanTest(unittest.TestCase):
    def test_matches_scalar_on_and_off_disk(self):
        lats = [0.0, 15.5, 37.3, 51.9, -33.0, 80.0]
        lons = [-75.0, -89.52, -130.0, -60.0, 100.0, 179.0]  # 100/179 E: off-disk
        for lat in lats:
            for lon in lons:
                s = gg.latlon_to_scan(lat, lon)
                x, y, vis = gg.latlon_to_scan_np(lat, lon)
                if s is None:
                    self.assertFalse(bool(vis), f"{lat},{lon} should be off-disk")
                else:
                    self.assertTrue(bool(vis), f"{lat},{lon} should be visible")
                    self.assertAlmostEqual(float(x), s[0], places=9)
                    self.assertAlmostEqual(float(y), s[1], places=9)

    def test_broadcasts(self):
        lat, lon = gg._wxgrid()
        x, y, vis = gg.latlon_to_scan_np(lat[:4, None], lon[None, :5])
        self.assertEqual(x.shape, (4, 5))
        self.assertEqual(vis.shape, (4, 5))


@unittest.skipUnless(NUMPY, "numpy required")
class MercatorGridTest(unittest.TestCase):
    def test_shape_aspect(self):
        w, h = gg.wxlayer_shape()
        self.assertEqual(w, gg.WXLAYER_W)
        expect = w * (gg._merc_y(gg.WXL_N) - gg._merc_y(gg.WXL_S)) \
            / math.radians(gg.WXL_EAST - gg.WXL_WEST)
        self.assertAlmostEqual(h, expect, delta=1)

    def test_rows_are_mercator_spaced_not_linear_lat(self):
        lat, lon = gg._wxgrid()
        w, h = gg.wxlayer_shape()
        self.assertEqual(len(lat), h)
        self.assertEqual(len(lon), w)
        # endpoints ~half a pixel inside the bounds
        self.assertGreater(lat[0], lat[-1])          # top row first (north)
        self.assertLess(abs(lat[0] - gg.WXL_N), 0.05)
        self.assertLess(abs(lat[-1] - gg.WXL_S), 0.05)
        # the middle row must be the inverse-mercator midpoint, NOT the
        # arithmetic mid-latitude (guards a linear-in-lat regression)
        mid_merc = (gg._merc_y(gg.WXL_N) + gg._merc_y(gg.WXL_S)) / 2.0
        mid_lat = math.degrees(2.0 * math.atan(math.exp(mid_merc)) - math.pi / 2.0)
        self.assertAlmostEqual(lat[h // 2], mid_lat, delta=0.05)
        self.assertNotAlmostEqual(lat[h // 2], (gg.WXL_N + gg.WXL_S) / 2.0, delta=0.3)


@unittest.skipUnless(NUMPY, "numpy required")
class MappingCacheTest(unittest.TestCase):
    def test_cache_identity_and_distinctness(self):
        cfg = gg._synthetic_fd_cfg()
        m1 = gg._warp_mapping(cfg)
        m2 = gg._warp_mapping(dict(cfg))          # equal params -> same object
        self.assertIs(m1[0], m2[0])
        small = dict(cfg, width=339, height=339,
                     scalar_x=cfg["scalar_x"] * 16, scalar_y=cfg["scalar_y"] * 16)
        m3 = gg._warp_mapping(small)
        self.assertIsNot(m1[0], m3[0])
        self.assertLessEqual(int(m3[1].max()), 338)

    def test_cape_lands_on_cape_pixel(self):
        cfg = gg._synthetic_fd_cfg()
        rows, cols, mask = gg._warp_mapping(cfg)
        lat, lon = gg._wxgrid()
        w, h = gg.wxlayer_shape()
        # output pixel containing Cape
        oc = int(round((CAPE[1] - gg.WXL_WEST) / (gg.WXL_EAST - gg.WXL_WEST) * w))
        orow = int(round((gg._merc_y(gg.WXL_N) - gg._merc_y(CAPE[0]))
                         / (gg._merc_y(gg.WXL_N) - gg._merc_y(gg.WXL_S)) * h))
        self.assertTrue(bool(mask[orow, oc]))
        self.assertAlmostEqual(int(cols[orow, oc]), CAPE_PX[0], delta=3)
        self.assertAlmostEqual(int(rows[orow, oc]), CAPE_PX[1], delta=3)


@unittest.skipUnless(NUMPY, "numpy required")
class WarpRoundtripTest(unittest.TestCase):
    """Runs with a WIDENED window (west edge 179 W) so the NW corner falls
    beyond the GOES-East limb — the default window is entirely on-disk, so
    the alpha masking needs a limb-crossing window to be observable."""

    def setUp(self):
        self._west = gg.WXL_WEST
        gg.WXL_WEST = -179.0
        gg._WXGRID.clear()
        gg._WMAP.clear()

    def tearDown(self):
        gg.WXL_WEST = self._west
        gg._WXGRID.clear()
        gg._WMAP.clear()

    def test_marker_pixel_and_offdisk_alpha(self):
        from PIL import Image
        # small synthetic grid: 339^2 (5424/16), scalars x16 -> same geometry
        cfg = gg._synthetic_fd_cfg()
        cfg = dict(cfg, width=339, height=339,
                   scalar_x=cfg["scalar_x"] * 16, scalar_y=cfg["scalar_y"] * 16)
        mr, mc = int(round(CAPE_PX[1] / 16)), int(round(CAPE_PX[0] / 16))
        src = Image.new("RGB", (339, 339), (10, 20, 30))
        for dr in (-1, 0, 1):                    # 3x3 marker survives sampling
            for dc in (-1, 0, 1):
                src.putpixel((mc + dc, mr + dr), (250, 40, 40))

        tmp = tempfile.mkdtemp()
        srcp = os.path.join(tmp, "marker.png")
        src.save(srcp)
        rows, cols, mask = gg._warp_mapping(cfg)
        arr = gg.np.asarray(src)
        px = arr[rows, cols]
        px[~mask] = 0
        rgba = gg.np.dstack([px, gg.np.where(mask, 255, 0).astype(gg.np.uint8)])

        w, h = gg.wxlayer_shape()
        oc = int(round((CAPE[1] - gg.WXL_WEST) / (gg.WXL_EAST - gg.WXL_WEST) * w))
        orow = int(round((gg._merc_y(gg.WXL_N) - gg._merc_y(CAPE[0]))
                         / (gg._merc_y(gg.WXL_N) - gg._merc_y(gg.WXL_S)) * h))
        r, g, b, a = (int(v) for v in rgba[orow, oc])
        self.assertEqual(a, 255)
        self.assertGreater(r, 200, "Cape output pixel should carry the marker color")
        # NW corner of the widened window (52N, 179W) lies beyond the limb -> masked
        self.assertEqual(int(rgba[0, 0, 3]), 0)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(NUMPY, "numpy required")
class NoDataAlphaTest(unittest.TestCase):
    def _px(self):
        np_ = gg.np
        px = np_.zeros((2, 3, 4), dtype=np_.uint8)
        px[0, 0] = (0, 0, 0, 255)       # pure black, opaque (L2 no-retrieval)
        px[0, 1] = (137, 254, 0, 255)   # valid LUT color
        px[0, 2] = (0, 0, 0, 0)         # source-transparent (off-disk in src)
        px[1, 0] = (0, 0, 1, 255)       # near-black but VALID (not keyed)
        px[1, 1] = (80, 80, 80, 255)
        px[1, 2] = (10, 10, 10, 255)
        mask = np_.ones((2, 3), dtype=bool)
        mask[1, 2] = False              # outside window/limb
        return px, mask

    def test_l2_black_keys_to_transparent(self):
        px, mask = self._px()
        rgba = gg._warp_rgba(px, mask, black_is_nodata=True)
        self.assertEqual(int(rgba[0, 0, 3]), 0)     # black no-data -> clear
        self.assertEqual(int(rgba[0, 1, 3]), 255)   # LUT color kept
        self.assertEqual(int(rgba[0, 2, 3]), 0)     # source alpha honored
        self.assertEqual(int(rgba[1, 0, 3]), 255)   # near-black NOT keyed
        self.assertEqual(int(rgba[1, 2, 3]), 0)     # window mask still wins

    def test_imagery_keeps_black_opaque(self):
        px, mask = self._px()
        rgba = gg._warp_rgba(px, mask, black_is_nodata=False)
        self.assertEqual(int(rgba[0, 0, 3]), 255)   # IR black = warm, valid
        self.assertEqual(int(rgba[0, 2, 3]), 0)     # source alpha still honored
        self.assertEqual(int(rgba[1, 2, 3]), 0)
