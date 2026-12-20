import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import tempfile

from cloud.csi_packet import PACKET_SIZE, decode_batch

MAX_RECORDS = 128
LOG = logging.getLogger(__name__)


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def request_header(headers, name):
    values = headers.get_all(name, [])
    if len(values) != 1:
        raise RequestError(400, f"expected one {name} header")
    return values[0]


def read_metadata(headers):
    device = request_header(headers, "X-Device-Id")
    boot = request_header(headers, "X-Boot-Id").lower()
    seq = request_header(headers, "X-Batch-Sequence")
    count = request_header(headers, "X-Record-Count")
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", device) or not re.fullmatch(r"[a-f0-9]{32}", boot):
        raise RequestError(400, "invalid device or boot id")
    if not re.fullmatch(r"[0-9]{1,10}", seq) or not re.fullmatch(r"[0-9]{1,3}", count):
        raise RequestError(400, "invalid sequence or count")
    seq, count = int(seq), int(count)
    if seq > 0xFFFFFFFF or not 1 <= count <= MAX_RECORDS:
        raise RequestError(400, "sequence or count out of range")
    return device, boot, seq, count


def authenticate(device, supplied, keys):
    key = keys.get(device)
    if (
        not isinstance(key, str)
        or len(key) < 24
        or not hmac.compare_digest(key.encode(), supplied.encode())
    ):
        raise RequestError(401, "not authorized")


def save_local(directory, name, body):
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # Link into place without replacing an existing batch.
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(body)
        try:
            os.link(temp, path)
            return True
        except FileExistsError:
            if path.stat().st_size != len(body) or path.read_bytes() != body:
                raise RequestError(409, "batch id already used with different data")
            return False
    finally:
        os.unlink(temp)


def save_gcs(bucket, name, body, metadata):
    from google.api_core.exceptions import PreconditionFailed

    blob = bucket.blob(name)
    # A retry may arrive after GCS has already stored the batch.
    blob.metadata = metadata
    try:
        blob.upload_from_string(
            body, content_type="application/octet-stream", if_generation_match=0, timeout=20
        )
        return True
    except PreconditionFailed:
        existing = bucket.get_blob(name, timeout=20)
        if existing is None:
            raise RequestError(503, "batch disappeared; retry")
        if (
            existing.size != len(body)
            or existing.download_as_bytes(if_generation_match=existing.generation, timeout=20)
            != body
        ):
            raise RequestError(409, "batch id already used with different data")
        return False


class IngestHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, status, data):
        payload = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path in ("/health", "/healthz"):
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/ingest/v1/csi":
            self.reply(404, {"error": "not found"})
            return

        try:
            device, boot, seq, count = read_metadata(self.headers)
            authenticate(device, request_header(self.headers, "X-Device-Key"), self.server.keys)

            if self.headers.get_all("Transfer-Encoding"):
                raise RequestError(400, "transfer encoding not supported")
            if request_header(self.headers, "Content-Type").lower() != "application/octet-stream":
                raise RequestError(415, "expected application/octet-stream")
            size = count * PACKET_SIZE
            if request_header(self.headers, "Content-Length") != str(size):
                raise RequestError(400, "invalid Content-Length")

            try:
                body = self.rfile.read(size)
            except TimeoutError as exc:
                raise RequestError(408, "body read timed out") from exc
            if len(body) != size:
                raise RequestError(400, "incomplete body")
            try:
                packets = decode_batch(body)
            except ValueError as exc:
                raise RequestError(400, str(exc)) from exc

            name = f"csi/{device}/{boot}/{seq:010d}.bin"
            metadata = {
                "device_id": device,
                "boot_id": boot,
                "batch_sequence": str(seq),
                "record_count": str(count),
                "rx_first": str(packets[0].rx_sequence),
                "rx_last": str(packets[-1].rx_sequence),
                "tx_valid_count": str(sum(p.tx_valid for p in packets)),
            }
            created = self.server.save(name, body, metadata)
        except RequestError as exc:
            self.reply(exc.status, {"error": str(exc)})
            return
        except Exception:
            LOG.exception("CSI batch storage failed")
            self.reply(503, {"error": "storage unavailable"})
            return

        self.reply(200, {"accepted": True, "new": created, "records": count})


def make_server(address, keys, save):
    server = ThreadingHTTPServer(address, IngestHandler)
    server.keys = keys
    server.save = save
    return server


def main():
    logging.basicConfig(level=logging.INFO)

    keys = json.loads(os.environ["CSI_DEVICE_KEYS_JSON"])
    if (
        not isinstance(keys, dict)
        or not keys
        or any(not isinstance(k, str) or len(k) < 24 for k in keys.values())
    ):
        raise ValueError("configure device keys (at least 24 characters)")

    directory = os.environ.get("CSI_LOCAL_DIR")
    if directory:

        def save(name, body, metadata):
            return save_local(directory, name, body)

    else:
        from google.cloud import storage

        bucket = storage.Client().bucket(os.environ["CSI_BUCKET"])

        def save(name, body, metadata):
            return save_gcs(bucket, name, body, metadata)

    with make_server(("0.0.0.0", int(os.environ.get("PORT", "8080"))), keys, save) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
