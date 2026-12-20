import argparse
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import sqlite3
import ssl
import threading
import time
from urllib.parse import urlsplit

from cloud.ingest import RequestError, make_server

LOG = logging.getLogger(__name__)

CREATE_OUTBOX = """
    CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY,
        device TEXT NOT NULL, boot TEXT NOT NULL, seq INTEGER NOT NULL,
        records INTEGER NOT NULL, digest BLOB NOT NULL, body BLOB,
        state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        duplicate_inputs INTEGER NOT NULL DEFAULT 0,
        upstream_duplicate INTEGER NOT NULL DEFAULT 0
    )
"""


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def transaction(path):
    with closing(connect(path)) as db:
        with db:
            yield db


def setup_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(CREATE_OUTBOX)


def store(path, name, body, meta):
    digest = hashlib.sha256(body).digest()
    with transaction(path) as db:
        inserted = db.execute(
            """INSERT OR IGNORE INTO outbox
               (id, device, boot, seq, records, digest, body)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (name, meta["device_id"], meta["boot_id"], int(meta["batch_sequence"]),
             int(meta["record_count"]), digest, body),
        ).rowcount
        if inserted:
            return True
        previous = db.execute("SELECT digest FROM outbox WHERE id=?", (name,)).fetchone()
        if previous["digest"] != digest:
            raise RequestError(409, "batch id already used with different data")
        db.execute("UPDATE outbox SET duplicate_inputs=duplicate_inputs+1 WHERE id=?", (name,))
        return False


def send(url, device, boot, seq, records, key, body, *, context=None):
    target = urlsplit(url)
    protocol = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}
    tls_options = {"context": context} if target.scheme == "https" else {}
    connection = protocol[target.scheme](target.hostname, target.port, timeout=3, **tls_options)

    headers = {
        "Content-Type": "application/octet-stream",
        "X-Device-Id": device,
        "X-Device-Key": key,
        "X-Boot-Id": boot,
        "X-Batch-Sequence": str(seq),
        "X-Record-Count": str(records),
    }
    with closing(connection):
        connection.request("POST", "/ingest/v1/csi", body, headers)
        reply = connection.getresponse()
        payload = reply.read(4096)
        if reply.status != 200:
            return reply.status, {}

        try:
            result = json.loads(payload)
        except ValueError:
            return 502, {}
        if (
            not isinstance(result, dict)
            or result.get("accepted") is not True
            or not isinstance(result.get("new"), bool)
            or result.get("records") != records
        ):
            return 502, {}
        return reply.status, result


def relay(path, upstream, keys):
    backoff = 0.5
    while True:
        with transaction(path) as db:
            row = db.execute(
                "SELECT * FROM outbox WHERE state='pending' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if row is not None:
                db.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))

        if row is None:
            backoff = 0.5
            time.sleep(0.2)
            continue

        if row["device"] not in keys:
            status, result = 401, {}
        else:
            try:
                status, result = send(
                    upstream, row["device"], row["boot"], row["seq"], row["records"],
                    keys[row["device"]], row["body"],
                )
            except (OSError, http.client.HTTPException):
                status, result = 503, {}

        if status == 200:
            with transaction(path) as db:
                db.execute(
                    """UPDATE outbox SET state='delivered', body=NULL, upstream_duplicate=?
                       WHERE id=?""", (int(not result["new"]), row["id"]),
                )
            LOG.info("delivered id=%s new=%s", row["id"], result["new"])
            backoff = 0.5
        elif 400 <= status < 500 and status not in (408, 429):
            with transaction(path) as db:
                db.execute("UPDATE outbox SET state='failed' WHERE id=?", (row["id"],))
            LOG.error("permanent failure id=%s HTTP %d", row["id"], status)
            backoff = 0.5
        else:
            LOG.warning("retry pending id=%s HTTP %d", row["id"], status)
            time.sleep(backoff)
            backoff = min(5.0, backoff * 2)


def stats(path):
    with closing(connect(path)) as db:
        rows = db.execute("""
            SELECT state, COUNT(*) batches, SUM(records) records, SUM(attempts) attempts,
                   SUM(duplicate_inputs) duplicate_inputs,
                   SUM(upstream_duplicate) upstream_duplicates
            FROM outbox GROUP BY state ORDER BY state
        """).fetchall()
    return [dict(row) for row in rows]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--upstream", help="upstream HTTP(S) host URL")
    parser.add_argument("--tls-cert", type=Path, help="listener certificate chain in PEM format")
    parser.add_argument("--tls-key", type=Path, help="listener private key in PEM format")
    parser.add_argument("--stats", action="store_true")
    args = parser.parse_args()

    if args.stats:
        if not args.db.is_file():
            parser.error("queue database does not exist")
        print(json.dumps(stats(args.db), indent=2))
        return

    if not args.upstream:
        parser.error("--upstream is required")
    url = urlsplit(args.upstream)
    if url.scheme not in ("http", "https") or not url.hostname:
        parser.error("expected an HTTP(S) host URL")

    if (args.tls_cert is None) != (args.tls_key is None):
        parser.error("--tls-cert and --tls-key must be supplied together")
    tls = None
    if args.tls_cert is not None:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            tls.load_cert_chain(args.tls_cert, args.tls_key)
        except OSError as exc:
            parser.error(f"cannot load listener TLS credentials: {exc}")

    keys = json.loads(os.environ["CSI_DEVICE_KEYS_JSON"])
    if not isinstance(keys, dict) or not keys or any(
        not isinstance(key, str) or len(key) < 24 for key in keys.values()
    ):
        parser.error("configure CSI_DEVICE_KEYS_JSON with device keys (at least 24 characters)")

    logging.basicConfig(level=logging.INFO)
    setup_db(args.db)
    with make_server(
        (args.listen, args.port), keys,
        lambda name, body, meta: store(args.db, name, body, meta),
    ) as server:
        if tls is not None:
            # Read the TLS handshake in the request thread after setting its timeout.
            server.socket = tls.wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False,
            )
        threading.Thread(target=relay, args=(args.db, args.upstream, keys), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
