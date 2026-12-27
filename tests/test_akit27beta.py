"""AdvantageKit 27 beta profile: compressed logs, power cuts, versions, metrics and findings."""
from contextlib import closing
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from robot_test_hub import import_folder, practice, usb_detect
from robot_test_hub.storage import open_catalog
from robot_test_hub.wpilog import (FIELD_FRAME_2027, PROFILE, PROFILE_BETA1, FormatError, UnsupportedProfile,
                                   extract, log_suffix, qualified_2027, recorded_versions, select_profile)
from akit27beta_fixture import beta_log, compress


class Beta1Tests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.usb = self.base / 'usb'
        self.usb.mkdir()

    def write(self, data, name='akit_invented.wpilogxz'):
        path = self.usb / name
        path.write_bytes(data)
        return path

    def rows(self, data, name='akit_invented.wpilogxz'):
        return list(extract(self.write(data, name), PROFILE_BETA1))

    def imported(self, expected=0):
        """Import the folder without naming a profile, as the student pages do."""
        data, out = self.base / 'data', io.StringIO()
        with contextlib.redirect_stdout(out):
            code = import_folder.main([str(self.usb), '--data-dir', str(data), '--synthetic', '--json'])
        self.assertEqual(code, expected, out.getvalue())
        return data, json.loads(out.getvalue())

    def metrics(self, data):
        with closing(open_catalog(data)) as db:
            found = {}
            for row in db.execute('SELECT r.modes,m.component,m.metric,m.value FROM run_metrics m '
                                  'JOIN run_metrics_runs r USING(run_id,metrics_version)'):
                found[json.loads(row[0])[0].upper(), row[1], row[2]] = row[3]
            return found

    # --- file format -------------------------------------------------------------------

    def test_compressed_and_plain_copies_give_identical_rows(self):
        plain = beta_log()
        self.assertEqual(self.rows(compress(plain)), self.rows(plain, 'plain.wpilog'))

    def test_compression_is_recognised_by_content_not_by_name(self):
        path = self.write(compress(beta_log()), 'renamed.wpilog')
        self.assertEqual(log_suffix(path), '.wpilogxz')
        self.assertEqual(select_profile(path), PROFILE_BETA1)
        self.assertTrue(list(extract(path, PROFILE_BETA1)))

    def test_power_cut_keeps_every_complete_record_and_says_so(self):
        whole = self.rows(compress(beta_log()))
        cut = self.rows(compress(beta_log(), finished=False), 'cut.wpilogxz')
        cycles = [r['timestamp_ns'] for r in cut if r['kind'] == 'cycle']
        self.assertGreater(len(cycles), 50)
        self.assertEqual(cycles, [r['timestamp_ns'] for r in whole if r['kind'] == 'cycle'][:len(cycles)])
        [mark] = [r for r in cut if r['kind'] == 'quality' and 'compressed_bytes' in r]
        self.assertIn('no end marker', mark['reason'])
        self.assertFalse([r for r in whole if r['kind'] == 'quality' and 'compressed_bytes' in r])

    def test_zero_filled_end_is_reported_not_decoded(self):
        for name, data in (('cut.wpilogxz', compress(beta_log(), finished=False)), ('cut.wpilog', beta_log())):
            with self.subTest(name):
                clean, filled = self.rows(data, 'clean-' + name), self.rows(data + bytes(4096), name)
                keep = lambda rows: [r for r in rows if r['kind'] != 'quality']
                self.assertEqual(keep(filled), keep(clean))
                [mark] = [r for r in filled if r['kind'] == 'quality' and (r.get('zero_filled_bytes')
                          or r.get('truncated_tail_bytes') == 4096)]
                self.assertIsNone(mark['field'])

    def test_damaged_data_is_an_error_not_a_short_log(self):
        data = bytearray(compress(beta_log()))
        middle = len(data) // 2
        data[middle:middle + 64] = bytes(b ^ 0xFF for b in data[middle:middle + 64])
        with self.assertRaises(FormatError):
            self.rows(bytes(data))
        with self.assertRaises(FormatError):
            self.rows(compress(beta_log()) + b'something else', 'extra.wpilogxz')
        plain = beta_log()
        with self.assertRaises(FormatError):
            self.rows(plain[:4000] + bytes(4096) + plain[4000:], 'gap.wpilog')

    # --- which profile -----------------------------------------------------------------

    def test_versions_in_the_log_choose_the_profile(self):
        path = self.write(compress(beta_log()))
        self.assertEqual(recorded_versions(path), {'wpilib': '2027.1-1.0-beta', 'akit': '27.0.0-beta-1'})
        self.assertEqual(select_profile(path), PROFILE_BETA1)

    def test_a_later_version_is_archived_but_refused_until_reviewed(self):
        self.write(compress(beta_log(akit='27.0.0-beta-2')))
        data, result = self.imported(expected=1)
        [item] = result['files']
        self.assertEqual(item['state'], 'unsupported', item)
        self.assertEqual(result['processing'].get('runs', 0), 0)
        self.assertTrue(any((data / 'raw').rglob('*')) or any(p.stat().st_size > 1000 for p in data.rglob('*')
                                                              if p.is_file() and 'catalog' not in p.name))

    def test_selected_profile_must_match_the_recorded_versions(self):
        path = self.write(compress(beta_log(wpilib='2027.1-2.0-beta')))
        with self.assertRaisesRegex(UnsupportedProfile, '2027.1-2.0-beta'):
            list(extract(path, PROFILE_BETA1))
        with self.assertRaises(UnsupportedProfile):
            list(extract(path, PROFILE))

    def test_profile_and_mapping_must_be_paired(self):
        from robot_test_hub.wpilog import EXTRACTOR_VERSION, MAPPING_REVISION, MAPPING_REVISION_BETA1
        self.assertTrue(qualified_2027(PROFILE, EXTRACTOR_VERSION, MAPPING_REVISION))
        self.assertTrue(qualified_2027(PROFILE_BETA1, EXTRACTOR_VERSION, MAPPING_REVISION_BETA1))
        self.assertFalse(qualified_2027(PROFILE_BETA1, EXTRACTOR_VERSION, MAPPING_REVISION))
        self.assertFalse(qualified_2027(PROFILE, EXTRACTOR_VERSION, MAPPING_REVISION_BETA1))

    # --- meaning -----------------------------------------------------------------------

    def test_embedded_vendor_log_is_a_size_not_a_measurement(self):
        hoot = [r for r in self.rows(compress(beta_log())) if r['kind'] == 'observation' and r['field'] == '/Hoot']
        self.assertEqual({(r['value'], r['unit'], r['value_representation']) for r in hoot},
                         {(24, 'bytes', 'vendor_log_chunk_size')})

    def test_field_frame_is_the_2027_one(self):
        path = self.write(compress(beta_log(pose=True)))
        frames = {r['coordinate_frame'] for r in extract(path, PROFILE_BETA1) if r.get('coordinate_frame')}
        self.assertEqual(frames, {FIELD_FRAME_2027})

    # --- runs, metrics and what students read ------------------------------------------

    def test_runs_and_reports_come_out_of_a_compressed_log(self):
        self.write(compress(beta_log()))
        data, result = self.imported()
        self.assertEqual((result['processing']['runs'], result['processing']['reports']), (2, 2))
        again, second = self.imported()
        self.assertEqual(second['processing'].get('runs', 2), 2)

    def test_can_faults_and_swerve_metrics(self):
        self.write(compress(beta_log(faults=('Brownout', 'USB'), sticky=True, queue=500)))
        data, _ = self.imported()
        found = self.metrics(data)
        self.assertEqual(found['TELEOPERATED', 'CAN0', 'can_utilization_max_pct'], 97.0)
        self.assertEqual(found['AUTONOMOUS', 'CAN0', 'can_utilization_max_pct'], 41.0)
        self.assertGreater(found['TELEOPERATED', 'CAN0', 'can_receive_errors'], 0)
        self.assertEqual(found['AUTONOMOUS', 'CAN0', 'can_receive_errors'], 0)
        self.assertFalse([k for k in found if k[1] == 'CAN1'], 'an unused port is not a measurement')
        self.assertGreater(found['TELEOPERATED', 'robot', 'brownout_records'], 0)
        self.assertGreater(found['TELEOPERATED', 'robot', 'fault_USB'], 0)
        self.assertNotIn(('AUTONOMOUS', 'robot', 'fault_USB'), found)
        self.assertFalse([k for k in found if 'Sticky' in k[2]], 'an old sticky flag is not this run')
        self.assertEqual(found['TELEOPERATED', 'robot', 'logger_queue_max'], 500)
        self.assertTrue([k for k in found if k[2] == 'drive_speed_error_mps'], 'velocity field is read')

    def test_findings_name_the_bus_and_the_fault(self):
        self.write(compress(beta_log(faults=('USB', 'eMMC'), queue=500)))
        data, _ = self.imported()
        cards = {c['modes'][0]: c for c in practice.day(data)['cards']}
        text = ' '.join(cards['Teleop']['findings'])
        for words in ('CAN bus 0 was 97% busy', 'receive error', 'USB fault', 'internal storage', '500 loops behind'):
            self.assertIn(words, text)
        self.assertEqual(text.count('USB fault'), 1)
        self.assertNotIn('USB fault', ' '.join(cards['Auto']['findings']))

    def test_healthy_run_reports_no_controller_findings(self):
        found = practice.measured_findings([
            {'component': 'CAN0', 'metric': 'can_utilization_max_pct', 'value': 60.0, 'unit': '%'},
            {'component': 'CAN0', 'metric': 'can_receive_errors', 'value': 0, 'unit': 'count'},
            {'component': 'robot', 'metric': 'logger_queue_max', 'value': 154, 'unit': 'count'}])
        self.assertEqual(found, [])

    def test_fault_already_on_when_the_run_starts_is_counted(self):
        self.write(compress(beta_log(always=('IO',))))
        data, _ = self.imported()
        found = self.metrics(data)
        self.assertGreater(found['AUTONOMOUS', 'robot', 'fault_IO'], 0)
        self.assertGreater(found['TELEOPERATED', 'robot', 'fault_IO'], 0)

    def test_usb_and_folder_search_find_compressed_logs(self):
        path = self.write(compress(beta_log()))
        self.assertEqual(import_folder.find_logs(self.usb), [path])
        self.assertIn('.wpilogxz', usb_detect.SUFFIXES)


if __name__ == '__main__':
    unittest.main()
