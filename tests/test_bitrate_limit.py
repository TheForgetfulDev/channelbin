"""What bitrate a picture of each size must beat (dev/changelog/2462)."""
import unittest

from app.channel_tester import bitrate_limit
from app.config import _DEFAULTS


class BitrateLimitTests(unittest.TestCase):
    def limit(self, resolution, **settings):
        return bitrate_limit(resolution, {**_DEFAULTS['channel_testing'], **settings})

    def test_each_size_has_its_own_limit(self):
        for resolution, want in (
                ('480x360', (300, '≤480p')), ('640x480', (300, '≤480p')),
                ('854x480', (300, '≤480p')), ('864x480', (300, '≤480p')),
                ('720x576', (1000, '≤720p')), ('1280x720', (1000, '≤720p')),
                ('1920x1080', (2000, '≤1080p')), ('3840x2160', (3000, '>1080p'))):
            self.assertEqual(self.limit(resolution), want, resolution)

    def test_a_cropped_hd_film_is_not_standard_definition(self):
        self.assertEqual(self.limit('1280x464'), (1000, '≤720p'))

    def test_the_setting_is_used(self):
        self.assertEqual(self.limit('640x480', bitrate_fail_480p_kbps=450)[0], 450)

    def test_a_config_without_the_setting_and_a_size_that_cannot_be_read(self):
        self.assertEqual(bitrate_limit('640x480', {}), (300, '≤480p'))
        self.assertEqual(bitrate_limit('?', {}), (1000, 'unknown'))


if __name__ == '__main__':
    unittest.main()
