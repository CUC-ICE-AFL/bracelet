import csv
import tempfile
import unittest
from pathlib import Path

from PyQt5.QtCore import QCoreApplication

from main import BandConfig, DataRecorder, ReplayThread


OFFICIAL_PACKET = bytes([
    0xFA, 0x00, 0x11, 0x00, 0x01, 0x00, 0x02, 0x00, 0x03,
    0x00, 0x04, 0x00, 0x05, 0x00, 0x06, 0x5A, 0x00, 0x80, 0xAF,
])


class CoreTests(unittest.TestCase):
    def test_official_packet_checksum_and_parse(self):
        self.assertTrue(BandConfig.verify_checksum(OFFICIAL_PACKET))
        parsed = BandConfig.parse_packet(OFFICIAL_PACKET)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['gsr'], 17)
        self.assertEqual(parsed['heart_rate'], 90)
        self.assertEqual(parsed['spo2'], 0)

    def test_invalid_checksum_is_rejected(self):
        packet = bytearray(OFFICIAL_PACKET)
        packet[17] ^= 0x01
        self.assertFalse(BandConfig.verify_checksum(packet))
        self.assertIsNone(BandConfig.parse_packet(packet))

    def test_record_then_replay(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            recorder = DataRecorder()
            session_dir = Path(recorder.start(temp_dir))
            sample = {
                'timestamp': 1_700_000_000.123,
                'gsr': 1024,
                'hr': 72,
                'spo2': 98,
                'spo2_valid': True,
                'accel_x': 0.1,
                'accel_y': 0.2,
                'accel_z': 0.3,
                'gyro_x': 1.1,
                'gyro_y': 1.2,
                'gyro_z': 1.3,
                'raw_packet': OFFICIAL_PACKET,
            }
            recorder.write('Band_1', 'COM3', sample)
            self.assertEqual(recorder.stop(), {'Band_1': 1})

            csv_path = session_dir / 'Band_1_COM3.csv'
            with csv_path.open(encoding='utf-8-sig') as csv_file:
                rows = list(csv.DictReader(csv_file))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['gsr'], '1024')

            app = QCoreApplication.instance() or QCoreApplication([])
            received = []
            errors = []
            replay = ReplayThread(str(csv_path), 'Replay_1')
            replay.data_ready.connect(lambda _device_id, data: received.append(data))
            replay.error_occurred.connect(lambda _device_id, message: errors.append(message))
            replay.run()

            self.assertIsNotNone(app)
            self.assertFalse(errors)
            self.assertEqual(replay.rows_played, 1)
            self.assertEqual(received[0]['gsr'], 1024)
            self.assertEqual(received[0]['raw_packet'], OFFICIAL_PACKET)


if __name__ == '__main__':
    unittest.main()
