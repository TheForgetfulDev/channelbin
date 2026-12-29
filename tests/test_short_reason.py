"""What a failed health check is called in a table's cell (app/stream_outcome.py::short_reason,
dev/changelog/2460). The texts are ones the tester stores.

  python3 -m unittest tests.test_short_reason
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED  # noqa: E402
from app.stream_outcome import short_reason  # noqa: E402

NO_DATA = 'No data received after 3 connection attempts: '
EXITED = NO_DATA + 'Connection failed - ffmpeg exited with error: '
BLACK = 'Screenshot nearly all black - stream may not be showing content'
LOW = 'Low bitrate: 90 kbps for 1280x720 (\u2264720p threshold: 100 kbps)'


def _reason(detail, status=TEST_STATUS_FAILED):
    return short_reason(SimpleNamespace(status=status, error_detail=detail))


class ShortReasonTests(unittest.TestCase):
    def test_each_failure_the_tester_stores_has_its_few_words(self):
        for detail, words in (
                (EXITED + 'Error opening input files: Server returned 403 Forbidden (access denied) (exit code 8)', 'HTTP 403'),
                (EXITED + 'HTTP error 458 Nope (exit code 8)', 'HTTP 458'),
                (EXITED + 'Error opening input files: Server returned 4XX Client Error, but not one of 40{0,1,3,4} (exit code 8)', 'HTTP 4xx'),
                (EXITED + 'Error opening input files: Server returned 5XX Server Error reply (exit code 8)', 'HTTP 5xx'),
                (NO_DATA + 'Connection timed out - server did not respond (hung connection)', 'Timeout'),
                (EXITED + 'Error opening input files: Connection refused (exit code 145)', 'Connection refused'),
                (EXITED + 'Failed to resolve hostname x.test: Name or service not known (exit code 251)', 'Server not found'),
                (EXITED + 'Error opening input files: Invalid data found when processing input (exit code 183)', 'Invalid data'),
                (EXITED + 'Error during demuxing: Input/output error (exit code 0)', 'Connection error'),
                (EXITED + 'Conversion failed! (exit code 69)', 'No data'),
                ('Provider placeholder clip: this URL serves a finite 600s file, not a live stream - the provider is answering '
                 'with its "channel offline" clip', 'Channel offline clip'),
                (LOW, 'Low bitrate'), (f'{LOW}; {BLACK}', 'Black screen'),
                ('Stream ended early - captured only 3.0s of the 30s requested', 'Ended early'),
                ('something nobody has named', 'Failed'), (None, 'Failed')):
            self.assertEqual(_reason(detail), words, detail)

    def test_a_check_that_passed_has_one_only_for_a_fault_it_noted(self):
        self.assertEqual(_reason(BLACK, TEST_STATUS_COMPLETED), 'Black screen')
        self.assertEqual(_reason('No picture: this channel sent sound only', TEST_STATUS_COMPLETED), 'Sound only')
        self.assertEqual(_reason(None, TEST_STATUS_COMPLETED), '')

    def test_a_cancelled_check_and_no_check_have_none(self):
        self.assertEqual(_reason('Cancelled before the test finished (run stopped by user)', TEST_STATUS_CANCELLED), '')
        self.assertEqual(short_reason(None), '')


if __name__ == '__main__':
    unittest.main()
