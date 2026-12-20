"""XSS escaping regression tests for goes_gallery PAGE & PAGE_EMWIN (S-09)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import goes_gallery  # noqa: E402


class GoesGalleryXssTest(unittest.TestCase):
    def test_pages_escape_quotes_and_encode_image_urls(self):
        for name, html in (("PAGE", goes_gallery.PAGE), ("PAGE_EMWIN", goes_gallery.PAGE_EMWIN)):
            self.assertIn("replace(/[&<>\"']/g", html, name)
            self.assertIn("'&#39;'", html, name)
        self.assertIn("safeRel(c.dir+'/'+c.preferred)", goes_gallery.PAGE)
        self.assertIn("esc(IMG+'thumb/'", goes_gallery.PAGE)
        self.assertIn("safeCols", goes_gallery.PAGE)
        self.assertIn("esc(g.lo)", goes_gallery.PAGE)
        self.assertIn("esc(url)", goes_gallery.PAGE_EMWIN)


if __name__ == "__main__":
    unittest.main()
