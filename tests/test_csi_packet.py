import os
from pathlib import Path
import struct
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import zlib

import numpy as np

from cloud.csi_packet import decode_packet, decode_batch, counter_steps, PACKET_SIZE
from tools.read_csi import serial_chunks, read_binary_stream, summarize

ROOT = Path(__file__).resolve().parents[1]


class PacketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        exe = Path(cls.temp.name) / "packet_fixture"
        capture = Path(cls.temp.name) / "fixture.bin"
        subprocess.run(
            [
                os.environ.get("CC", "cc"),
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-pedantic",
                "-I",
                str(ROOT / "firmware"),
                "-I",
                str(ROOT / "firmware/rx/main"),
                str(ROOT / "tests/packet_fixture.c"),
                str(ROOT / "firmware/rx/main/csi_packet.c"),
                "-o",
                str(exe),
            ],
            check=True,
        )
        subprocess.run([str(exe), str(capture)], check=True)
        cls.blob = capture.read_bytes()
        cls.frame = cls.blob[:PACKET_SIZE]

    def changed(self, offset, value):
        frame = bytearray(self.frame)
        frame[offset : offset + len(value)] = value
        struct.pack_into("<I", frame, 328, zlib.crc32(frame[:328]))
        return bytes(frame)

    def test_wire_bytes(self):
        expected = (
            struct.pack(
                "<4sBBHIIIIHHbb8B",
                b"PCSI",
                4,
                3,
                332,
                0xFFFFFFFE,
                0xFFFFFFF0,
                7,
                9,
                321,
                128,
                -48,
                -95,
                6,
                1,
                1,
                0,
                0,
                0,
                2,
                0,
            )
            + bytes.fromhex("020000000001020000000002")
            + struct.pack("<H", 39)
            + struct.pack("<128b", *range(-64, 64))
            + struct.pack("<BbBbfBBH", 17, -4, 12, -7, 1.25, 1, 1, 100)
            + struct.pack("<128b", *range(63, -65, -1))
            + struct.pack("<II", 0xFFFFFFFF, 0xFFFFFFFA)
        )
        self.assertEqual(len(expected), 328)
        self.assertEqual(self.frame, expected + struct.pack("<I", zlib.crc32(expected)))

    def test_metadata(self):
        p = decode_packet(self.frame)
        self.assertEqual(
            (p.rx_sequence, p.timestamp_us, p.queue_drops, p.uart_errors, p.wifi_sequence),
            (0xFFFFFFFE, 0xFFFFFFF0, 7, 9, 321),
        )
        self.assertEqual(
            (
                p.rssi,
                p.noise_floor,
                p.channel,
                p.secondary_channel,
                p.signal_mode,
                p.mcs,
                p.bandwidth,
                p.short_gi,
                p.rx_state,
                p.stbc,
            ),
            (-48, -95, 6, 1, 1, 0, 0, 0, 2, 0),
        )
        self.assertEqual(
            (p.source, p.destination, p.payload_length),
            (bytes.fromhex("020000000001"), bytes.fromhex("020000000002"), 39),
        )
        self.assertEqual(
            (p.agc, p.fft, p.baseline_agc, p.baseline_fft, p.baseline_count), (17, -4, 12, -7, 100)
        )
        self.assertTrue(p.baseline_ready and p.gain_valid and p.tx_valid and p.first_word_invalid)
        self.assertEqual((p.tx_sequence, p.tx_tick, p.gain_factor), (0xFFFFFFFF, 0xFFFFFFFA, 1.25))

    def test_iq_and_gain(self):
        p = decode_packet(self.frame)
        bins = list(range(1, 29)) + list(range(36, 64))
        expected = np.array([complex(2 * i - 63, 2 * i - 64) for i in bins], dtype=np.complex64)
        np.testing.assert_array_equal(p.raw, expected)
        np.testing.assert_array_equal(p.corrected, expected * 1.25)
        np.testing.assert_array_equal(
            p.corrected_int8, [complex(62 - 2 * i, 63 - 2 * i) for i in bins]
        )
        self.assertEqual(p.raw.shape, (56,))
        self.assertEqual(p.raw.dtype, np.complex64)

    def test_invalid_gain(self):
        for factor in (float("nan"), float("inf"), 0, -1, 100):
            with self.subTest(factor=factor):
                p = decode_packet(self.changed(184, struct.pack("<f", factor)))
                self.assertFalse(p.gain_valid)
                np.testing.assert_array_equal(p.raw, p.corrected)
        p = decode_packet(self.changed(188, b"\x00"))
        self.assertFalse(p.gain_valid)
        np.testing.assert_array_equal(p.raw, p.corrected)

    def test_missing_tx_is_diagnostic(self):
        p = decode_packet(self.changed(5, b"\x01"))
        self.assertFalse(p.tx_valid)
        self.assertIsNone(p.tx_sequence)
        self.assertIsNone(p.tx_tick)

    def test_bad_headers(self):
        for offset, value in ((0, b"BAD!"), (4, b"\x03"), (6, b"\x00\x00"), (26, b"\x7f\x00")):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                decode_packet(self.changed(offset, value))

    def test_bad_crc(self):
        for offset in (8, 52, 184, 192, 324, 331):
            frame = bytearray(self.frame)
            frame[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "CRC32"):
                decode_packet(frame)

    def test_lengths_and_bad_batch(self):
        for data in (b"", self.frame[:-1], self.frame + b"x"):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                decode_batch(data)
        with self.assertRaisesRegex(ValueError, "packet 1"):
            decode_batch(self.frame + bytes(PACKET_SIZE))

    def test_fragmented_serial_reads(self):
        port = Mock()
        port.read.side_effect = [b"boot log\n" + self.frame[:19], b"", self.frame[19:]]
        with patch("tools.read_csi.time.monotonic", side_effect=[0, 0, 0.1, 0.2, 1]):
            data, rejected = read_binary_stream(serial_chunks(port, 1))
        self.assertEqual(data, self.frame)
        self.assertEqual(rejected, 0)

    def test_binary_resync(self):
        corrupt = bytearray(self.frame)
        corrupt[100] ^= 1
        data, rejected = read_binary_stream(
            [b"boot" + bytes(corrupt) + b"PC", b"SI" + self.frame[4:] + self.frame[:50]]
        )
        self.assertEqual(data, self.frame)
        self.assertEqual(rejected, 1)

    def test_binary_file_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "capture.bin"
            capture.write_bytes(self.blob)
            command = [sys.executable, "-m", "tools.read_csi", str(capture)]
            result = subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
            self.assertIn(b'"records": 3', result.stdout)

    def test_binary_file_cli_rejects_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "capture.bin"
            capture.write_bytes(self.frame)
            out = Path(tmp) / "new.bin"
            command = [sys.executable, "-m", "tools.read_csi", str(capture), "-o", str(out)]
            result = subprocess.run(command, cwd=ROOT, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(out.exists())

    def test_rollover_and_summary(self):
        packets = decode_batch(self.blob)
        self.assertEqual([p.rx_sequence for p in packets], [0xFFFFFFFE, 0xFFFFFFFF, 0])
        self.assertEqual([p.tx_sequence for p in packets], [0xFFFFFFFF, 0, 1])
        self.assertEqual(counter_steps([p.tx_tick for p in packets]), [10, 10])
        stats = summarize(packets)
        self.assertEqual(stats["rx_missing"], 0)
        self.assertEqual(stats["rx_rate_hz"], 100)
        self.assertEqual(stats["records"], 3)
        self.assertEqual(stats["tx_missing"], 0)
        self.assertEqual(stats["tx_non_forward"], 0)

    def test_repeated_sequence_with_different_metadata(self):
        packet = decode_packet(self.frame)
        for offset in (24, 324):
            other = decode_packet(self.changed(offset, b"\x00"))
            stats = summarize([packet, other])
            self.assertEqual(stats["tx_repeated"], 1)
            self.assertEqual(stats["tx_same_tick_and_wifi_seq"], 0)
            self.assertEqual(stats["tx_backward"], 0)

    def test_plot_masks_invalid_samples(self):
        from tools.plot_csi import csi_matrix

        packets = [decode_packet(self.frame), decode_packet(self.changed(188, b"\x00"))]
        raw = csi_matrix(packets)
        scaled = csi_matrix(packets, corrected=True)
        self.assertEqual(raw.shape, (2, 56))
        self.assertTrue(np.isnan(raw[:, 0]).all())
        self.assertTrue(np.isfinite(raw[:, 1:]).all())
        self.assertTrue(np.isnan(scaled[1]).all())
        np.testing.assert_array_equal(scaled[0, 1:], packets[0].corrected[1:])

    def test_tx_sequence_diagnostics(self):
        packets = [
            decode_packet(self.changed(320, struct.pack("<I", seq))) for seq in (10, 13, 13, 12)
        ]
        stats = summarize(packets)
        self.assertEqual(stats["tx_missing"], 2)
        self.assertEqual(stats["tx_non_forward"], 2)
        self.assertEqual(stats["tx_repeated"], 1)
        self.assertEqual(stats["tx_same_tick_and_wifi_seq"], 1)
        self.assertEqual(stats["tx_backward"], 1)
        self.assertEqual(stats["invalid_tx"], 0)
        self.assertIsNone(stats["rx_rate_hz"])


if __name__ == "__main__":
    unittest.main()
