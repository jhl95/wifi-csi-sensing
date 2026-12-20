import argparse
import json
import os
from pathlib import Path
import time
import uuid

from cloud.csi_packet import PACKET_SIZE
from gateway import send


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--device", default="rx-lab")
    parser.add_argument("--boot-id", type=uuid.UUID, default=uuid.uuid4())
    parser.add_argument("--batch", type=int, default=100)
    parser.add_argument("--rate", type=float, default=100, help="records/s; 0 sends without pacing")
    args = parser.parse_args()
    size = args.file.stat().st_size
    if not size or size % PACKET_SIZE:
        parser.error("input must contain complete 332-byte records")
    if not 1 <= args.batch <= 100 or args.rate < 0:
        parser.error("batch size must be 1-100 and rate nonnegative")

    key = json.loads(os.environ["CSI_DEVICE_KEYS_JSON"])[args.device]
    batches = 0
    records = 0
    repeated = 0
    started = time.monotonic()
    print(f"boot_id={args.boot_id.hex}", flush=True)
    with args.file.open("rb") as source:
        while True:
            body = source.read(args.batch * PACKET_SIZE)
            if not body:
                break

            count = len(body) // PACKET_SIZE
            if args.rate:
                time.sleep(max(0, started + (records + count) / args.rate - time.monotonic()))
            status, reply = send(
                args.target, args.device, args.boot_id.hex, batches, count, key, body
            )
            if status != 200:
                raise SystemExit(f"batch {batches} HTTP {status}; acknowledged_records={records}")
            if not reply["new"]:
                repeated += 1
            records += count
            batches += 1
    print(json.dumps({"batches": batches, "records": records, "duplicate_batches": repeated}))


if __name__ == "__main__":
    main()
