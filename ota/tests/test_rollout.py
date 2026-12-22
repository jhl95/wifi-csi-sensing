import concurrent.futures
import http.client
import json
import ssl
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from server import store
from server.ota_server import make_server
from tools.lab_ca import create
from tools.prepare_device import profile_rows


def fixture_image(version):
    image = bytearray(96 * 1024)
    image[0] = 0xE9
    struct.pack_into("<H", image, 12, 9)
    struct.pack_into("<I", image, 32, 0xABCD5432)
    image[48:48+len(version)] = version.encode("ascii")
    image[80:86] = b"csi_rx"
    return bytes(image)


class HttpsRolloutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tls_dir.cleanup)
        cls.cert = Path(cls.tls_dir.name) / "tls"
        create(cls.cert, "127.0.0.1")
        cls.context = ssl.create_default_context(cafile=cls.cert / "ca.pem")

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        folder = Path(work.name)
        self.db = folder / "rollout.sqlite"
        self.keys = {device: letter * 32 for device, letter in
                     (("rx1", "a"), ("rx2", "b"), ("rx3", "c"))}
        self.boot = "a" * 32
        self.image = fixture_image("1.1.0")
        self.image_file = folder / "receiver.bin"
        self.image_file.write_bytes(self.image)
        store.initialize(self.db)
        store.register_release(self.db, self.image_file)
        self.server = make_server(self.db, self.keys, ("127.0.0.1", 0), self.cert / "server.pem",
                                  self.cert / "server.key", bytes_per_second=128 * 1024)
        self.worker = threading.Thread(target=self.server.serve_forever)
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    def request(self, method, endpoint, device="rx1", data=None, key=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.server.server_port, timeout=5,
                                           context=self.context)
        try:
            headers = {"X-Device-Id": device, "X-OTA-Key": self.keys[device] if key is None else key}
            body = None
            if data is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(data)
            conn.request(method, endpoint, body, headers)
            response = conn.getresponse()
            payload = response.read()
            if response.getheader("Content-Type") == "application/json":
                payload = json.loads(payload)
            return response.status, payload
        finally:
            conn.close()

    def check(self, device="rx1", version="1.0.0", key=None):
        return self.request("POST", "/ota/v1/check", device, {"version": version, "boot_id": self.boot},
                            key=key)

    def result(self, rollout, outcome, device="rx1", version="1.1.0"):
        return self.request("POST", "/ota/v1/result", device, {
            "version": version, "boot_id": "b" * 32, "rollout_id": rollout,
            "outcome": outcome, "detail": "test_fixture", "download_ms": 39,
        })

    def test_serial_and_device_specific_access(self):
        rollout = store.start_rollout(self.db, "1.1.0", "serial", ["rx1", "rx2"])
        endpoint = f"/ota/v1/image/{rollout}"
        self.assertEqual(self.check(key=self.keys["rx2"])[0], 401)
        self.assertEqual(self.check("rx2"), (200, {}))
        self.assertEqual(self.request("GET", endpoint, "rx2")[0], 404)
        self.assertEqual(self.check(), (200, {"rollout_id": rollout, "version": "1.1.0"}))
        self.assertEqual(self.request("GET", endpoint), (200, self.image))
        self.assertEqual(self.result(rollout, "confirmed", version="1.0.0")[0], 409)
        self.assertEqual(self.result(rollout, "confirmed"), (200, {"accepted": True}))
        self.assertEqual(self.result(rollout, "confirmed"), (200, {"accepted": True}))
        self.assertEqual(self.check("rx2")[1]["rollout_id"], rollout)
        self.assertEqual(self.result(rollout, "confirmed", device="rx2")[0], 200)
        status = store.rollout_status(self.db, rollout)
        self.assertIsNotNone(status["all_confirmed_ms"])
        self.assertEqual(status["transfers"][0]["bytes_written"], len(self.image))

    def test_canary_rollback_holds_followers_and_unreported_stays_pending(self):
        rollout = store.start_rollout(self.db, "1.1.0", "canary", ["rx1", "rx2"])
        self.check()
        before = store.rollout_status(self.db, rollout)
        self.assertEqual(before["devices"][0]["state"], "offered")
        self.assertIsNone(before["devices"][0]["reported_ms"])
        self.assertEqual(self.check("rx2"), (200, {}))
        self.assertEqual(self.result(rollout, "rolled_back", version="1.0.0")[0], 200)
        self.assertEqual(self.check("rx2"), (200, {}))
        states = [row["state"] for row in store.rollout_status(self.db, rollout)["devices"]]
        self.assertEqual(states, ["rolled_back", "waiting"])

    def test_canary_confirmation_releases_the_followers(self):
        rollout = store.start_rollout(self.db, "1.1.0", "canary", ["rx1", "rx2", "rx3"])
        self.assertEqual(self.check("rx3"), (200, {}))
        self.assertEqual(self.check()[1]["rollout_id"], rollout)
        self.assertEqual(self.result(rollout, "confirmed")[0], 200)
        self.assertEqual(self.check("rx2")[1]["rollout_id"], rollout)
        self.assertEqual(self.check("rx3")[1]["rollout_id"], rollout)

    def test_parallel_serving_overlaps_and_preserves_uncertain_result(self):
        rollout = store.start_rollout(self.db, "1.1.0", "parallel", ["rx1", "rx2", "rx3"])
        for device in self.keys:
            self.assertEqual(self.check(device)[1]["rollout_id"], rollout)
        endpoint = f"/ota/v1/image/{rollout}"
        start = threading.Barrier(3)

        def receive(device):
            start.wait(timeout=3)
            return self.request("GET", endpoint, device)

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(receive, self.keys)), [(200, self.image)] * 3)
        self.result(rollout, "confirmed", "rx1")
        self.result(rollout, "rolled_back", "rx2", "1.0.0")
        status = store.rollout_status(self.db, rollout)
        self.assertEqual(status["peak_overlapping_transfers"], 3)
        self.assertEqual([device["state"] for device in status["devices"]],
                         ["confirmed", "rolled_back", "offered"])
        self.assertIsNone(status["all_confirmed_ms"])

    def test_interrupted_transfer_and_explicit_download_failure(self):
        rollout = store.start_rollout(self.db, "1.1.0", "parallel", ["rx1"])
        self.check()
        conn = http.client.HTTPSConnection("127.0.0.1", self.server.server_port, timeout=3,
                                           context=self.context)
        conn.request("GET", f"/ota/v1/image/{rollout}",
                     headers={"X-Device-Id": "rx1", "X-OTA-Key": self.keys["rx1"]})
        with conn.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(len(response.read(32)), 32)
        conn.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            transfer = store.rollout_status(self.db, rollout)["transfers"][0]
            if transfer["finished_ms"] is not None:
                break
            time.sleep(0.03)
        self.assertEqual(transfer["complete"], 0)
        self.assertLess(transfer["bytes_written"], len(self.image))
        self.assertEqual(self.result(rollout, "download_failed", version="1.0.0")[0], 200)
        self.assertEqual(store.rollout_status(self.db, rollout)["devices"][0]["state"], "download_failed")

    def test_receiver_status_survives_server_restart(self):
        rollout = store.start_rollout(self.db, "1.1.0", "canary", ["rx1", "rx2"])
        self.check()
        port = self.server.server_port
        self.stop_server()
        with self.assertRaises(ConnectionRefusedError):
            self.check()
        self.server = make_server(self.db, self.keys, ("127.0.0.1", port),
                                  self.cert / "server.pem", self.cert / "server.key")
        self.worker = threading.Thread(target=self.server.serve_forever)
        self.worker.start()
        self.assertEqual(self.result(rollout, "download_failed", version="1.0.0")[0], 200)
        self.assertEqual(self.check("rx2"), (200, {}))

    def test_immutable_version_and_no_downgrade(self):
        self.assertEqual(store.register_release(self.db, self.image_file)["version"], "1.1.0")
        self.image_file.write_bytes(self.image[:-1] + b"\x01")
        with self.assertRaisesRegex(ValueError, "different image"):
            store.register_release(self.db, self.image_file)
        rollout = store.start_rollout(self.db, "1.1.0", "parallel", ["rx1"])
        self.assertEqual(self.check(version="1.2.0"), (200, {}))
        self.assertEqual(store.rollout_status(self.db, rollout)["devices"][0]["state"], "skipped")


class ProfileTest(unittest.TestCase):
    def test_profile_keeps_identity_and_separate_key(self):
        profile = {
            "device_id": "rx1", "tx_mac": "02:00:00:00:00:01", "pop": "lab-pop-123",
            "ota_origin": "https://192.0.2.1:8445", "ota_key": "x" * 32,
            "ingest_url": "https://example.org/ingest/v1/csi", "ingest_key": "y" * 32,
            "require_csi": True,
        }
        rows = profile_rows(profile)
        self.assertIn(("device_id", "data", "string", "rx1"), rows)
        self.assertIn(("require_csi", "data", "u8", 1), rows)
        profile["ingest_key"] = profile["ota_key"]
        with self.assertRaisesRegex(ValueError, "separate ingest_key"):
            profile_rows(profile)
