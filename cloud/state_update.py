import logging
import os
import re
from datetime import datetime, timezone
from functools import lru_cache
from threading import Lock

FINALIZED = "google.cloud.storage.object.v1.finalized"
OBJECT_NAME = re.compile(r"csi/([A-Za-z0-9_-]{3,64})/([a-f0-9]{32})/([0-9]{10})\.bin")
LOG = logging.getLogger(__name__)


def newer_state(current, result):
    # Keep the newest batch when events arrive out of order.
    if isinstance(current, dict):
        if current["source_time_us"] > result["source_time_us"]:
            return current
        if current["boot_id"] == result["boot_id"]:
            if current["batch_sequence"] >= result["batch_sequence"]:
                return current
        elif current["source_time_us"] == result["source_time_us"]:
            return current
    return result


def process_event(event, bucket_name, publish):
    if not isinstance(event, dict):
        return "invalid_event"
    if event.get("bucket") != bucket_name:
        return "ignored_bucket"
    name = event.get("name")
    match = OBJECT_NAME.fullmatch(name) if isinstance(name, str) else None
    if not match:
        return "ignored_object"
    device, boot, sequence = match.groups()
    sequence = int(sequence)
    if sequence > 0xFFFFFFFF:
        return "invalid_sequence"
    generation = str(event.get("generation", ""))
    if not re.fullmatch(r"[1-9][0-9]{0,19}", generation):
        return "invalid_generation"
    try:
        created = datetime.fromisoformat(event["timeCreated"].replace("Z", "+00:00"))
        if created.tzinfo is None:
            raise ValueError("missing time zone")
        delta = created - datetime(1970, 1, 1, tzinfo=timezone.utc)
        source_time_us = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
        if source_time_us <= 0:
            raise ValueError("invalid timestamp")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return "invalid_time"
    result = {
        "device_id": device,
        "boot_id": boot,
        "batch_sequence": sequence,
        "source_time_us": source_time_us,
        "source_object": name,
        "source_generation": generation,
        "event_created": created.astimezone(timezone.utc).isoformat(),
        "status": "batch_received",
        "prediction_available": False,
        "alert_enabled": False,
    }
    publish(device, result)
    return "processed"


_init_lock = Lock()


@lru_cache(maxsize=1)
def clients():
    import firebase_admin
    from firebase_admin import db

    app = firebase_admin.initialize_app(
        options={
            "databaseURL": os.environ["FIREBASE_DATABASE_URL"],
        },
        name="csi-state-update",
    )
    return db, app


def storage_event(cloud_event):
    # Eventarc calls this handler through Cloud Run IAM.
    if cloud_event["type"] != FINALIZED:
        return

    def publish(device, result):
        with _init_lock:
            db, app = clients()
        db.reference(f"/csi_collection/{device}/latest", app=app).transaction(
            lambda current: newer_state(current, result)
        )

    status = process_event(cloud_event.data, os.environ["CSI_BUCKET"], publish)
    LOG.info("CSI collection event: %s", status)
