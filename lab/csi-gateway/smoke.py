import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile

from lab_util import REPO, loopback_ports, start_server, stop_process, wait_for
from audit import audit

sys.path.insert(0, str(REPO))

from cloud.csi_packet import PACKET_SIZE
from gateway import send, stats

ROOT = Path(__file__).resolve().parent
DEVICE = "rx-lab"
BOOT = "1" * 32


def fixture(repo, directory):
    encoder = repo / "firmware/rx/main"
    builder = directory / "fixture"
    output = directory / "fixture.bin"
    subprocess.run([
        os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
        "-I", str(repo / "firmware"), "-I", str(encoder),
        str(encoder / "csi_packet.c"), str(repo / "tests/packet_fixture.c"),
        "-o", str(builder),
    ], check=True)
    subprocess.run([str(builder), str(output)], check=True)
    raw = output.read_bytes()
    assert len(raw) == 3 * PACKET_SIZE
    return [raw[i:i + PACKET_SIZE] for i in range(0, len(raw), PACKET_SIZE)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tls", action="store_true", help="test HTTPS on the gateway listener")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        work = Path(temp)
        bodies = fixture(REPO, work)
        gw_port, up_port = loopback_ports()
        gateway_url = f"http://127.0.0.1:{gw_port}"
        upstream_url = f"http://127.0.0.1:{up_port}"
        key = secrets.token_hex(16)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO)
        env["CSI_DEVICE_KEYS_JSON"] = json.dumps({DEVICE: key})
        env["CSI_LOCAL_DIR"] = str(work / "stored")
        env["PORT"] = str(up_port)

        db = work / "outbox.db"
        gateway_args = [sys.executable, str(ROOT / "gateway.py"), "--db", str(db),
                        "--port", str(gw_port), "--upstream", upstream_url]
        context = None
        if args.tls:
            cert, private_key = work / "gateway.pem", work / "gateway.key"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", str(private_key), "-out", str(cert),
            ], check=True, capture_output=True)
            gateway_url = f"https://127.0.0.1:{gw_port}"
            gateway_args += ["--tls-cert", str(cert), "--tls-key", str(private_key)]
            context = ssl.create_default_context(cafile=str(cert))
            env["SSL_CERT_FILE"] = str(cert)
        upstream_args = [sys.executable, "-m", "cloud.ingest"]
        up = start_server(stack, upstream_args, env, work / "up.log", upstream_url)
        gw = start_server(stack, gateway_args, env, work / "gw.log", gateway_url, context=context)

        def submit(url, seq, body):
            return send(url, DEVICE, BOOT, seq, 1, key, body, context=context)

        if args.tls:
            try:
                send(gateway_url, DEVICE, BOOT, 0, 1, key, bodies[0])
            except ssl.SSLCertVerificationError:
                print("PASS: untrusted gateway certificate rejected")
            else:
                raise AssertionError("untrusted test certificate was accepted")

        def state(name):
            return next((r for r in stats(db) if r["state"] == name), {})

        first = work / "first.bin"
        first.write_bytes(bodies[0])
        replay = subprocess.run(
            [sys.executable, str(ROOT / "replay.py"), str(first), "--target", gateway_url,
             "--boot-id", BOOT, "--rate", "0"],
            env=env, check=True, capture_output=True, text=True,
        )
        assert json.loads(replay.stdout.splitlines()[-1])["records"] == 1
        wait_for(lambda: state("delivered").get("records") == 1)
        print("PASS: single record delivered to ingest server")

        stop_process(up)
        assert submit(gateway_url, 1, bodies[1])[0] == 200
        assert submit(gateway_url, 2, bodies[2])[0] == 200
        assert submit(gateway_url, 1, bodies[1])[1]["new"] is False
        assert submit(gateway_url, 1, bodies[2])[0] == 409
        wait_for(lambda: state("pending").get("attempts", 0) > 0)
        assert state("pending")["records"] == 2
        print("PASS: two records queued while upstream was down, duplicate suppressed")

        stop_process(gw)
        start_server(stack, upstream_args, env, work / "up.log", upstream_url)
        # Simulate an upload that reached storage before its response was lost.
        assert submit(upstream_url, 1, bodies[1])[1]["new"] is True
        start_server(stack, gateway_args, env, work / "gw.log", gateway_url, context=context)
        wait_for(lambda: state("delivered").get("records") == 3)
        assert state("delivered")["upstream_duplicates"] == 1
        assert state("delivered")["duplicate_inputs"] == 1
        destination = work / "stored" / "csi" / DEVICE / BOOT
        assert [p.read_bytes() for p in sorted(destination.glob("*.bin"))] == bodies
        assert audit(db, destination, DEVICE, BOOT) == {
            "accepted_batches": 3, "accepted_records": 3,
            "not_delivered": [], "missing": [], "unexpected": [], "different": [],
        }
        print("PASS: restart and recovery verified (3 records, no loss or duplicate writes)")
        print(json.dumps(stats(db), indent=2))


if __name__ == "__main__":
    main()
