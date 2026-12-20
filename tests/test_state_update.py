import os
import unittest
from unittest.mock import Mock, patch

from cloud.state_update import FINALIZED, newer_state, process_event, storage_event


class StateUpdateTests(unittest.TestCase):
    def setUp(self):
        self.event = dict(
            bucket="test-bucket",
            name=self.name("1", 2),
            generation="123",
            timeCreated="2026-01-01T00:00:02Z",
        )
        self.state = {}

    def name(self, boot, sequence, device="rx_test"):
        return f"csi/{device}/{boot * 32}/{sequence:010d}.bin"

    def publish(self, device, result):
        self.state[device] = newer_state(self.state.get(device), result)

    def process(self, **changes):
        return process_event(dict(self.event, **changes), "test-bucket", self.publish)

    def test_batch_event(self):
        self.assertEqual(self.process(), "processed")
        result = self.state["rx_test"]
        self.assertEqual(result["batch_sequence"], 2)
        self.assertEqual(result["boot_id"], "1" * 32)
        self.assertEqual(result["status"], "batch_received")
        self.assertFalse(result["prediction_available"])
        self.assertFalse(result["alert_enabled"])
        self.assertNotIn("activity", result)
        self.assertEqual(result["source_time_us"], 1767225602000000)

    def test_duplicate_and_old_batch(self):
        self.process()
        initial = self.state["rx_test"]
        self.process(generation="124", timeCreated="2026-01-01T00:00:03Z")
        self.process(name=self.name("1", 1), timeCreated="2026-01-01T00:00:04Z")
        self.assertIs(self.state["rx_test"], initial)
        self.process(name=self.name("1", 3), timeCreated="2026-01-01T00:00:03Z")
        self.assertEqual(self.state["rx_test"]["batch_sequence"], 3)

    def test_new_boot_and_delayed_event(self):
        self.process()
        self.process(name=self.name("2", 0), timeCreated="2026-01-01T00:00:03Z")
        initial = self.state["rx_test"]
        self.assertEqual(initial["boot_id"], "2" * 32)
        self.process(name=self.name("1", 99), timeCreated="2026-01-01T00:00:02Z")
        self.process(name=self.name("3", 0), timeCreated="2026-01-01T00:00:03Z")
        self.assertIs(self.state["rx_test"], initial)

    def test_timestamp_order(self):
        self.process()
        initial = self.state["rx_test"]
        self.process(name=self.name("1", 3), timeCreated="2026-01-01T00:00:01Z")
        self.assertIs(self.state["rx_test"], initial)
        for value in ("invalid", "2026-01-01T00:00:02", None):
            self.assertEqual(self.process(timeCreated=value), "invalid_time")
        self.process(name=self.name("1", 3), timeCreated="2026-01-01T09:00:03+09:00")
        self.assertEqual(self.state["rx_test"]["batch_sequence"], 3)

    def test_invalid_or_unrelated_event(self):
        self.assertEqual(self.process(bucket="other"), "ignored_bucket")
        self.assertEqual(self.process(name="trials/room1/000000000002.npz"), "ignored_object")
        self.assertEqual(self.process(name=self.name("1", 4294967296)), "invalid_sequence")
        self.assertEqual(self.process(generation="bad"), "invalid_generation")
        self.assertEqual(process_event(None, "test-bucket", self.publish), "invalid_event")
        self.assertFalse(self.state)

    def test_independent_device_state(self):
        self.process()
        self.process(name=self.name("2", 0, "rx_other"))
        self.assertEqual(set(self.state), {"rx_test", "rx_other"})

    def test_publish_failure_propagates(self):
        with self.assertRaises(OSError):
            process_event(self.event, "test-bucket", Mock(side_effect=OSError("temporary failure")))

    def test_cloud_event_adapter(self):
        db, app = Mock(), object()
        event = Mock()
        event.__getitem__ = Mock(return_value=FINALIZED)
        event.data = self.event
        with patch.dict(os.environ, {"CSI_BUCKET": "test-bucket"}), patch(
            "cloud.state_update.clients", return_value=(db, app)
        ):
            storage_event(event)
        db.reference.assert_called_once_with("/csi_collection/rx_test/latest", app=app)
        transaction = db.reference.return_value.transaction
        transaction.assert_called_once()
        update = transaction.call_args.args[0]
        result = update(None)
        self.assertEqual(result["batch_sequence"], 2)
        self.assertIs(update(result), result)
        event.__getitem__.return_value = "other"
        db.reset_mock()
        storage_event(event)
        db.reference.assert_not_called()
