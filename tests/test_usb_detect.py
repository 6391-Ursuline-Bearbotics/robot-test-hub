"""USB stick detection: bounded scan, new-log count and the home-page import route."""
import contextlib
import io
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from robot_test_hub import import_folder, usb_detect

FIXTURE = Path(__file__).parent / 'fixtures' / 'synthetic' / 'alpha7-main.wpilog'


class UsbDetectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.stick = self.base / 'stick'
        (self.stick / 'logs').mkdir(parents=True)
        (self.stick / 'System Volume Information').mkdir()
        shutil.copy(FIXTURE, self.stick / 'logs' / 'akit_1.wpilog')
        (self.stick / 'logs' / 'empty.wpilog').write_bytes(b'')
        (self.stick / 'notes.txt').write_text('x')
        deep = self.stick / 'a' / 'b' / 'c' / 'd'
        deep.mkdir(parents=True)
        shutil.copy(FIXTURE, deep / 'too_deep.wpilog')
        self.data = self.base / 'data'

    def watcher(self, clock=lambda: 0.0):
        return usb_detect.UsbWatcher(self.data, drives=lambda: [(self.stick, 'ROBOT')], clock=clock)

    def test_scan_is_bounded_and_skips_empty_and_system_folders(self):
        self.assertEqual([p.name for p, _ in usb_detect.scan(self.stick)], ['akit_1.wpilog'])

    def test_new_count_drops_after_import(self):
        self.assertEqual(self.watcher().status()['drives'][0]['new'], 1)
        with contextlib.redirect_stdout(io.StringIO()):
            import_folder.main([str(self.stick), '--data-dir', str(self.data), '--synthetic', '--json', '--no-process'])
        status = self.watcher().status()['drives'][0]
        self.assertEqual((status['logs'], status['new'], status['label']), (1, 0, 'ROBOT'))

    def test_status_is_cached_briefly(self):
        now = [0.0]
        watcher = self.watcher(clock=lambda: now[0])
        first = watcher.status()
        (self.stick / 'logs' / 'akit_2.wpilog').write_bytes(FIXTURE.read_bytes() + b'x')
        self.assertIs(watcher.status(), first)
        now[0] += usb_detect.CACHE_SECONDS + 1
        self.assertEqual(watcher.status()['drives'][0]['logs'], 2)

    def test_env_override_for_tests_and_demos(self):
        with mock.patch.dict('os.environ', {usb_detect.TEST_DRIVES_ENV: str(self.stick)}):
            self.assertEqual(usb_detect.removable_drives(), [(self.stick, 'TEST')])


if __name__ == '__main__':
    unittest.main()
