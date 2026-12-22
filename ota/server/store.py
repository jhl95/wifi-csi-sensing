import hashlib
import re
import sqlite3
import struct
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MAX_IMAGE_SIZE = 3 * 1024 * 1024
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{3,64}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
HEX_ID = re.compile(r"[a-f0-9]{32}")
RESULTS = {"confirmed", "rolled_back", "download_failed", "interrupted"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    version TEXT PRIMARY KEY, digest TEXT NOT NULL, image BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, version TEXT NOT NULL, boot_id TEXT NOT NULL,
    last_seen_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rollouts (
    id TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES releases(version),
    mode TEXT NOT NULL, started_ms INTEGER NOT NULL, closed_ms INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_rollout
    ON rollouts ((1)) WHERE closed_ms IS NULL;
CREATE TABLE IF NOT EXISTS targets (
    rollout TEXT NOT NULL REFERENCES rollouts(id), device TEXT NOT NULL,
    position INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
    previous_version TEXT, offered_ms INTEGER, reported_ms INTEGER,
    running_version TEXT, report_boot_id TEXT, detail TEXT, download_ms INTEGER,
    PRIMARY KEY (rollout, device), UNIQUE (rollout, position)
);
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY, rollout TEXT NOT NULL, device TEXT NOT NULL,
    started_ms INTEGER NOT NULL, finished_ms INTEGER, bytes_written INTEGER,
    complete INTEGER, FOREIGN KEY (rollout, device) REFERENCES targets(rollout, device)
);
"""


def now_ms():
    return time.time_ns() // 1_000_000


def version_tuple(value):
    if not isinstance(value, str) or VERSION.fullmatch(value) is None:
        raise ValueError("expected a major.minor.patch version")
    return tuple(int(part) for part in value.split("."))


@contextmanager
def connection(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        yield db
    finally:
        db.close()


def initialize(path):
    with connection(path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)


def image_version(image):
    if len(image) < 256 or image[0] != 0xE9:
        raise ValueError("expected an ESP application binary")
    if struct.unpack_from("<H", image, 12)[0] != 9:
        raise ValueError("expected an ESP32-S3 application binary")
    if struct.unpack_from("<I", image, 32)[0] != 0xABCD5432:
        raise ValueError("application descriptor is missing")
    version = image[48:80].split(b"\0", 1)[0].decode("ascii")
    project = image[80:112].split(b"\0", 1)[0].decode("ascii")
    if project != "csi_rx":
        raise ValueError("expected the csi_rx application")
    version_tuple(version)
    return version


def register_release(path, filename):
    with Path(filename).open("rb") as source:
        image = source.read(MAX_IMAGE_SIZE + 1)
    if len(image) > MAX_IMAGE_SIZE:
        raise ValueError("image exceeds the OTA slot size")
    version = image_version(image)
    digest = hashlib.sha256(image).hexdigest()
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT digest FROM releases WHERE version = ?", (version,)).fetchone()
        if existing and existing["digest"] != digest:
            raise ValueError("a different image already uses this version")
        if not existing:
            db.execute("INSERT INTO releases VALUES (?, ?, ?)", (version, digest, image))
    return {"version": version, "size": len(image), "sha256": digest}


def start_rollout(path, version, mode, devices):
    version_tuple(version)
    if mode not in {"serial", "parallel", "canary"}:
        raise ValueError("invalid rollout mode")
    if not devices or len(set(devices)) != len(devices):
        raise ValueError("provide unique device IDs in rollout order")
    if any(DEVICE_ID.fullmatch(device) is None for device in devices):
        raise ValueError("invalid device ID")
    rollout = uuid.uuid4().hex
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM rollouts WHERE closed_ms IS NULL").fetchone():
            raise ValueError("close the active rollout first")
        if not db.execute("SELECT 1 FROM releases WHERE version = ?", (version,)).fetchone():
            raise ValueError("register this image before deploying it")
        db.execute("INSERT INTO rollouts VALUES (?, ?, ?, ?, NULL)",
                   (rollout, version, mode, now_ms()))
        db.executemany("INSERT INTO targets (rollout, device, position) VALUES (?, ?, ?)",
                       ((rollout, device, index) for index, device in enumerate(devices)))
    return rollout


def close_rollout(path, rollout):
    with connection(path) as db, db:
        changed = db.execute("UPDATE rollouts SET closed_ms = ? WHERE id = ? AND closed_ms IS NULL",
                             (now_ms(), rollout)).rowcount
        if not changed:
            raise ValueError("active rollout not found")


def update_device(db, device, version, boot_id, seen):
    db.execute(
        """INSERT INTO devices VALUES (?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET version = excluded.version,
               boot_id = excluded.boot_id, last_seen_ms = excluded.last_seen_ms""",
        (device, version, boot_id, seen),
    )


def eligible(db, target):
    if target["mode"] == "parallel" or target["position"] == 0:
        return True
    if target["mode"] == "canary":
        lead = db.execute("SELECT state FROM targets WHERE rollout = ? AND position = 0",
                          (target["rollout"],)).fetchone()
        return lead["state"] == "confirmed"
    blocked = db.execute(
        """SELECT 1 FROM targets WHERE rollout = ? AND position < ?
           AND state NOT IN ('confirmed', 'skipped') LIMIT 1""",
        (target["rollout"], target["position"]),
    ).fetchone()
    return blocked is None


def check_update(path, device, version, boot_id):
    running = version_tuple(version)
    seen = now_ms()
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        update_device(db, device, version, boot_id, seen)
        target = db.execute(
            """SELECT t.*, r.version AS target_version, r.mode
               FROM targets t JOIN rollouts r ON t.rollout = r.id
               WHERE t.device = ? AND r.closed_ms IS NULL""", (device,),
        ).fetchone()
        if not target or target["state"] not in {"waiting", "offered"}:
            return {}
        if running >= version_tuple(target["target_version"]):
            if target["state"] == "waiting":
                db.execute("UPDATE targets SET state = 'skipped' WHERE rollout = ? AND device = ?",
                           (target["rollout"], device))
            return {}
        if target["state"] == "waiting":
            if not eligible(db, target):
                return {}
            db.execute(
                """UPDATE targets SET state = 'offered', offered_ms = ?, previous_version = ?
                   WHERE rollout = ? AND device = ?""",
                (seen, version, target["rollout"], device),
            )
        return {"rollout_id": target["rollout"], "version": target["target_version"]}


def record_result(path, device, rollout, version, boot_id, outcome, detail, download_ms):
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        target = db.execute(
            """SELECT t.*, r.version AS target_version FROM targets t
               JOIN rollouts r ON t.rollout = r.id WHERE t.rollout = ? AND t.device = ?""",
            (rollout, device),
        ).fetchone()
        if not target:
            raise LookupError("assignment not found")
        if target["state"] == outcome and target["running_version"] == version:
            return {"accepted": True}
        expected = target["target_version"] if outcome == "confirmed" else target["previous_version"]
        if target["state"] != "offered" or version != expected:
            raise ValueError("result conflicts with the assignment")
        seen = now_ms()
        db.execute(
            """UPDATE targets SET state = ?, running_version = ?, report_boot_id = ?,
               detail = ?, download_ms = ?, reported_ms = ? WHERE rollout = ? AND device = ?""",
            (outcome, version, boot_id, detail, download_ms, seen, rollout, device),
        )
        update_device(db, device, version, boot_id, seen)
    return {"accepted": True}


def begin_transfer(path, device, rollout):
    with connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        image = db.execute(
            """SELECT releases.image FROM targets t JOIN rollouts r ON t.rollout = r.id
               JOIN releases ON r.version = releases.version
               WHERE t.device = ? AND t.rollout = ? AND t.state = 'offered'
                 AND r.closed_ms IS NULL""", (device, rollout),
        ).fetchone()
        if not image:
            raise LookupError("image is not assigned to this device")
        trace = db.execute("INSERT INTO transfers (rollout, device, started_ms) VALUES (?, ?, ?)",
                           (rollout, device, now_ms())).lastrowid
    return trace, image["image"]


def end_transfer(path, trace, count, complete):
    with connection(path) as db, db:
        db.execute(
            "UPDATE transfers SET finished_ms = ?, bytes_written = ?, complete = ? WHERE id = ?",
            (now_ms(), count, int(complete), trace),
        )


def rollout_status(path, rollout):
    with connection(path) as db:
        job = db.execute("SELECT * FROM rollouts WHERE id = ?", (rollout,)).fetchone()
        if not job:
            raise LookupError("rollout not found")
        targets = [dict(row) for row in db.execute(
            """SELECT t.*, d.version AS last_version, d.last_seen_ms FROM targets t
               LEFT JOIN devices d ON t.device = d.id WHERE t.rollout = ? ORDER BY t.position""",
            (rollout,),
        )]
        transfers = [dict(row) for row in db.execute(
            "SELECT * FROM transfers WHERE rollout = ? ORDER BY id", (rollout,)
        )]
    events = []
    for trace in transfers:
        if trace["finished_ms"] is not None and trace["finished_ms"] > trace["started_ms"]:
            events.append((trace["started_ms"], 1))
            events.append((trace["finished_ms"], -1))
    active = peak = 0
    for _, delta in sorted(events):
        active += delta
        peak = max(peak, active)
    all_confirmed_ms = None
    if all(target["state"] == "confirmed" for target in targets):
        all_confirmed_ms = max(target["reported_ms"] for target in targets) - job["started_ms"]
    return {"rollout": dict(job), "devices": targets, "transfers": transfers,
            "peak_overlapping_transfers": peak, "all_confirmed_ms": all_confirmed_ms}
