"""Tier 1 unit for the blank-frame detector (app/channel_tester.py::_check_screenshot_uniform).

The invariant: a genuinely uniform frame is flagged; a frame with real local detail is not.
Black is a full-size count of lit pixels (dev/changelog/1488); solid color and white are a
full-size count of pixels near the frame's main color, in color (dev/changelog/1910).

Fixtures are generated on this machine with the real ffmpeg (Class I: verify external tools
empirically), so the test self-skips if ffmpeg is unavailable. Files are tiny and land in a
temp dir, cleaned up in tearDown.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.channel_tester import _check_screenshot_uniform  # noqa: E402
from app.config import resolve_ffmpeg_path  # noqa: E402

_FFMPEG = resolve_ffmpeg_path('ffmpeg')
_HAVE_FFMPEG = shutil.which(_FFMPEG) is not None or (
    os.path.isabs(_FFMPEG) and os.path.exists(_FFMPEG))


@unittest.skipUnless(_HAVE_FFMPEG, 'ffmpeg not available')
class ScreenshotUniformTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix='dvr_shot_test_')

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def _gen(self, source, name):
        path = os.path.join(self._dir, name)
        subprocess.run(
            [_FFMPEG, '-y', '-f', 'lavfi', '-i', source, '-frames:v', '1', path],
            capture_output=True, check=True)
        return path

    def test_solid_black_flagged(self):
        p = self._gen('color=c=black:s=320x180', 'black.jpg')
        warn = _check_screenshot_uniform(p, _FFMPEG)
        self.assertIsNotNone(warn)
        self.assertIn('black', warn.lower())

    def test_solid_white_flagged(self):
        p = self._gen('color=c=white:s=320x180', 'white.jpg')
        warn = _check_screenshot_uniform(p, _FFMPEG)
        self.assertIsNotNone(warn)
        self.assertIn('white', warn.lower())

    def test_solid_midcolor_flagged(self):
        p = self._gen('color=c=0x808080:s=320x180', 'grey.jpg')
        self.assertIsNotNone(_check_screenshot_uniform(p, _FFMPEG))

    def test_high_detail_frame_not_flagged(self):
        # random noise has high per-pixel variance → real content, must NOT be flagged
        p = self._gen('nullsrc=s=320x180,geq=random(1)*255:128:128', 'noise.jpg')
        self.assertIsNone(_check_screenshot_uniform(p, _FFMPEG))

    def test_a_dim_scene_with_lit_pixels_is_a_picture_not_black(self):
        """dev/docs/BUGS.md 2026-11-09 (the black case). 8% of the frame at luma 50 on black:
        the 64x64 contrast is 13.1 (under the 15 that reads as solid) so the old black case
        called this blank, while the full-size count says 8% of its pixels are lit - the
        shape of the three real dim scenes with people in them (dev/changelog/1433)."""
        p = self._gen('color=c=black:s=320x180,drawbox=x=10:y=10:w=92:h=50:color=#323232:t=fill',
                      'dim.jpg')
        self.assertIsNone(_check_screenshot_uniform(p, _FFMPEG))

    def test_a_logo_alone_on_black_is_black(self):
        """The other direction: a 24x12 white mark on black lifts the 64x64 contrast to 16.5,
        so the old test passed it as a picture; 0.5% of the pixels are lit, under the 1% the
        full-size rule calls black."""
        p = self._gen('color=c=black:s=320x180,drawbox=x=280:y=10:w=24:h=12:color=white:t=fill',
                      'logo.jpg')
        warn = _check_screenshot_uniform(p, _FFMPEG)
        self.assertIsNotNone(warn)
        self.assertIn('black', warn.lower())

    def _assert_a_picture(self, source, name):
        p = self._gen(source, name)
        self.assertIsNone(_check_screenshot_uniform(p, _FFMPEG))

    # dev/docs/BUGS.md 2026-12-06 @ 04:00:36 PM: real pictures the 64x64 gray contrast test
    # called "solid color". Each frame below is one prod screenshot's shape (dev/changelog/1910)
    # and scored under that test's 15 at a luma it did not exempt; each has well under 99% of
    # its pixels near one color.

    def test_a_lit_dark_textured_picture_is_not_solid(self):
        """Dark leaves on a plant, avg luma 22: a third of the pixels lit, so not black, and
        the old test's dark exemption stopped at luma 20."""
        self._assert_a_picture("nullsrc=s=320x180,geq=lum='24+30*random(1)':cb=118:cr=124",
                               'leaves.jpg')

    def test_a_dim_gradient_scene_is_not_solid(self):
        """A dim scene with a face, avg luma 24: a soft gradient, no edge for a downscale
        to keep."""
        self._assert_a_picture("nullsrc=s=320x180,geq=lum='28+20*X/W':cb=128:cr=134", 'dim_face.jpg')

    def test_a_dark_title_card_is_not_solid(self):
        """A dark title card: thin gray strokes on near-black, averaged away at 64x64."""
        self._assert_a_picture('color=c=0x161616:s=320x180,drawgrid=w=16:h=12:t=1:color=0x5a5a5a',
                               'title.jpg')

    def test_dark_tiles_with_grout_lines_are_not_solid(self):
        self._assert_a_picture('color=c=0x1f3f8a:s=320x180,drawgrid=w=20:h=20:t=2:color=0x0c1a40',
                               'tiles.jpg')

    def test_pink_on_green_of_the_same_luma_is_not_solid(self):
        """Cricket players on washed-out grass: different colors, nearly the same gray, which
        a gray contrast cannot see."""
        self._assert_a_picture('color=c=0x5a8a50:s=320x180,drawgrid=w=24:h=24:t=3:color=0xb0607a',
                               'cricket.jpg')

    def test_pale_line_art_is_not_solid(self):
        self._assert_a_picture('color=c=0xd8f4f4:s=320x180,drawgrid=w=18:h=18:t=1:color=0x60c8e0',
                               'lineart.jpg')

    def test_a_text_card_on_light_gray_is_not_solid(self):
        self._assert_a_picture('color=c=0xe4e4e4:s=320x180,drawgrid=w=40:h=10:t=1:color=0xa0a0a0',
                               'text_card.jpg')

    def test_a_slate_one_color_but_for_a_small_logo_is_solid(self):
        """The one real near-solid frame of the prod set: a flat green slate with a mark in a
        corner, 99.2% one color there and 99.7% here."""
        p = self._gen('color=c=0x50ff1a:s=320x180,drawbox=x=280:y=10:w=20:h=5:color=black:t=fill',
                      'slate.jpg')
        warn = _check_screenshot_uniform(p, _FFMPEG)
        self.assertIsNotNone(warn)
        self.assertIn('solid color', warn)

    def test_a_flat_color_is_solid_and_names_its_share(self):
        p = self._gen('color=c=0x0073bd:s=320x180', 'blue.jpg')
        self.assertEqual(_check_screenshot_uniform(p, _FFMPEG),
                         'Screenshot appears solid color (100% of it one color) - stream may not '
                         'be showing content')

    def test_an_unreadable_image_is_not_called_solid(self):
        p = os.path.join(self._dir, 'garbage.jpg')
        with open(p, 'wb') as f:
            f.write(b'not an image')
        self.assertIsNone(_check_screenshot_uniform(p, _FFMPEG))

    def test_missing_file_returns_none(self):
        # unreadable input → warning swallowed, returns None (no crash)
        self.assertIsNone(_check_screenshot_uniform(
            os.path.join(self._dir, 'nope.jpg'), _FFMPEG))


if __name__ == '__main__':
    unittest.main(verbosity=2)
