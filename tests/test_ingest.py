from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
import zlib

from cloud.ingest import make_server, save_local


def fixture(sequence=1):
    data = bytearray(332)
    struct.pack_into("<4sBBHI", data, 0, b"PCSI", 4, 2, 332, sequence)
    struct.pack_into("<H", data, 26, 128)
    struct.pack_into("<f", data, 184, 1.0)
    struct.pack_into("<I", data, 320, sequence)
    struct.pack_into("<I", data, 328, zlib.crc32(data[:328]))
    return bytes(data)


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key = "test-device-key-0123456789abcdef"
        self.headers = {
            "Content-Type": "application/octet-stream",
            "X-Device-Id": "rx_test",
            "X-Device-Key": self.key,
            "X-Boot-Id": "1" * 32,
            "X-Batch-Sequence": "0",
            "X-Record-Count": "1",
        }
        self.server = make_server(
            ("127.0.0.1", 0),
            {"rx_test": self.key},
            lambda name, body, metadata: save_local(self.temp.name, name, body),
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True, kwargs={"poll_interval": 0.01}
        )
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def post(self, body=None, **overrides):
        headers = {**self.headers, **overrides}
        with_body = fixture() if body is None else body
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("POST", "/ingest/v1/csi", with_body, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def files(self):
        return list(Path(self.temp.name).rglob("*.bin"))

    def test_idempotence_and_conflict(self):
        self.assertEqual(self.post(), (200, {"accepted": True, "new": True, "records": 1}))
        self.assertFalse(self.post()[1]["new"])
        self.assertEqual(self.post(fixture(2))[0], 409)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.files()[0].read_bytes(), fixture())

    def test_parallel_retry(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.post(), range(8)))
        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertEqual(sum(body["new"] for _, body in results), 1)
        self.assertEqual(len(self.files()), 1)

    def test_health(self):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("GET", "/health")
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"status": "ok"})
            self.assertFalse(self.files())
        finally:
            client.close()

    def test_bad_auth(self):
        self.assertEqual(self.post(**{"X-Device-Key": "bad"})[0], 401)
        self.assertEqual(self.post(**{"X-Device-Id": "unknown"})[0], 401)
        self.assertFalse(self.files())

    def test_bad_headers(self):
        for headers, status in [
            ({"X-Device-Id": "../bad"}, 400),
            ({"X-Boot-Id": "x" * 32}, 400),
            ({"X-Batch-Sequence": "4294967296"}, 400),
            ({"X-Record-Count": "129"}, 400),
            ({"X-Record-Count": "2"}, 400),
            ({"Content-Type": "text/plain"}, 415),
        ]:
            with self.subTest(headers=headers):
                self.assertEqual(self.post(**headers)[0], status)
        self.assertFalse(self.files())

    def test_bad_crc(self):
        body = bytearray(fixture())
        body[52] ^= 1
        self.assertEqual(self.post(body)[0], 400)
        self.assertFalse(self.files())

    def test_multiple_records(self):
        body = fixture() + fixture(2)
        self.assertEqual(self.post(body, **{"X-Record-Count": "2"})[1]["records"], 2)
        self.assertEqual(self.files()[0].read_bytes(), body)


if __name__ == "__main__":
    unittest.main()
