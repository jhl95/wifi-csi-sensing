import argparse
import hmac
import json
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from server import store

CHECK = "/ota/v1/check"
RESULT = "/ota/v1/result"
IMAGE = "/ota/v1/image/"


def read_keys(filename):
    keys = json.loads(Path(filename).read_text(encoding="utf-8"))
    if not isinstance(keys, dict) or not keys:
        raise ValueError("expected a nonempty object of device IDs and keys")
    for device, key in keys.items():
        if not store.DEVICE_ID.fullmatch(device) or not isinstance(key, str):
            raise ValueError("invalid device ID or key")
        if not 24 <= len(key) <= 128 or any(not "!" <= char <= "~" for char in key):
            raise ValueError("keys must contain 24-128 printable ASCII characters")
    if len(set(keys.values())) != len(keys):
        raise ValueError("device keys must be unique")
    return keys


def handler(database, keys, bytes_per_second):
    class OtaHandler(BaseHTTPRequestHandler):
        timeout = 20

        def send_json(self, status, payload):
            body = json.dumps(payload, separators=(",", ":")).encode("ascii")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def authenticate(self):
            device = self.headers.get("X-Device-Id")
            presented = self.headers.get("X-OTA-Key", "")
            expected = keys.get(device)
            if expected is not None and presented.isascii() and hmac.compare_digest(expected, presented):
                return device
            self.send_json(401, {"error": "invalid device credentials"})
            return None

        def read_status(self):
            if self.headers.get_content_type() != "application/json":
                raise ValueError("expected application/json")
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 1024:
                raise ValueError("invalid status body size")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("expected a status object")
            store.version_tuple(data.get("version"))
            boot_id = data.get("boot_id")
            if not isinstance(boot_id, str) or not store.HEX_ID.fullmatch(boot_id):
                raise ValueError("invalid boot ID")
            return data

        def receive_result(self, device, data):
            rollout = data.get("rollout_id")
            outcome = data.get("outcome")
            detail = data.get("detail")
            duration = data.get("download_ms")
            if not isinstance(rollout, str) or not store.HEX_ID.fullmatch(rollout):
                raise ValueError("invalid rollout ID")
            if not isinstance(outcome, str) or outcome not in store.RESULTS:
                raise ValueError("invalid result")
            if not isinstance(detail, str) or not 1 <= len(detail) <= 48 or not detail.isprintable():
                raise ValueError("invalid result detail")
            if type(duration) is not int or not 0 <= duration <= 3_600_000:
                raise ValueError("invalid download duration")
            return store.record_result(database, device, rollout, data["version"], data["boot_id"],
                                       outcome, detail, duration)

        def do_POST(self):
            if self.path not in (CHECK, RESULT):
                self.send_json(404, {"error": "unknown endpoint"})
                return
            device = self.authenticate()
            if device is None:
                return
            try:
                data = self.read_status()
                if self.path == CHECK:
                    result = store.check_update(database, device, data["version"], data["boot_id"])
                else:
                    result = self.receive_result(device, data)
            except LookupError as err:
                self.send_json(404, {"error": str(err)})
            except ValueError as err:
                rejected = self.path == RESULT and str(err) == "result conflicts with the assignment"
                self.send_json(409 if rejected else 400, {"error": str(err)})
            else:
                self.send_json(200, result)

        def do_GET(self):
            if self.path == "/health":
                self.send_json(200, {"status": "ok"})
                return
            rollout = self.path.removeprefix(IMAGE)
            if not self.path.startswith(IMAGE) or not store.HEX_ID.fullmatch(rollout):
                self.send_json(404, {"error": "unknown endpoint"})
                return
            device = self.authenticate()
            if device is None:
                return
            try:
                trace, image = store.begin_transfer(database, device, rollout)
            except LookupError as err:
                self.send_json(404, {"error": str(err)})
                return
            sent = 0
            transfer_start = time.monotonic()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(image)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                for offset in range(0, len(image), 16384):
                    chunk = image[offset:offset+16384]
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    if bytes_per_second and sent < len(image):
                        time.sleep(max(0, transfer_start + sent / bytes_per_second - time.monotonic()))
            except OSError:
                self.log_error("transfer interrupted for device %s", device)
            finally:
                store.end_transfer(database, trace, sent, sent == len(image))

    return OtaHandler


def make_server(database, keys, address, certificate, private_key, bytes_per_second=0):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, private_key)
    httpd = ThreadingHTTPServer(address, handler(database, keys, bytes_per_second))
    try:
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    except Exception:
        httpd.server_close()
        raise
    return httpd


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("release")
    add.add_argument("image", type=Path)
    deploy = commands.add_parser("deploy")
    deploy.add_argument("version")
    deploy.add_argument("--mode", required=True, choices=("parallel", "serial", "canary"))
    deploy.add_argument("devices", nargs="+")
    deploy.add_argument("--keys", required=True, type=Path)
    status = commands.add_parser("status")
    status.add_argument("rollout")
    close = commands.add_parser("close")
    close.add_argument("rollout")
    serve = commands.add_parser("serve")
    serve.add_argument("--keys", required=True, type=Path)
    serve.add_argument("--cert", required=True, type=Path)
    serve.add_argument("--key", required=True, type=Path)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8445)
    serve.add_argument("--rate-kib", type=int, default=0,
                       help="optional per-device bandwidth cap for repeatable interruption tests")
    args = parser.parse_args()

    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        store.initialize(args.db)
        if args.command == "serve":
            if args.rate_kib < 0:
                raise ValueError("rate must be nonnegative")
            keys = read_keys(args.keys)
            with make_server(args.db, keys, (args.host, args.port), args.cert, args.key,
                             args.rate_kib * 1024) as httpd:
                print(f"OTA HTTPS listening on {httpd.server_name}:{httpd.server_port}", flush=True)
                httpd.serve_forever()
            return
        if args.command == "release":
            result = store.register_release(args.db, args.image)
        elif args.command == "deploy":
            keys = read_keys(args.keys)
            if any(device not in keys for device in args.devices):
                raise ValueError("register each target in the keys file")
            result = {"rollout_id": store.start_rollout(args.db, args.version, args.mode, args.devices)}
        elif args.command == "status":
            result = store.rollout_status(args.db, args.rollout)
        else:
            store.close_rollout(args.db, args.rollout)
            result = {"closed": args.rollout}
    except KeyboardInterrupt:
        return
    except (ValueError, LookupError, OSError) as err:
        parser.exit(1, f"{err}\n")
    print(json.dumps(result, indent=2), file=sys.stdout)


if __name__ == "__main__":
    main()
