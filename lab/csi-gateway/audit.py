import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3


def audit(db, objects, device, boot, sequence_range=None):
    query = "SELECT id, records, digest, state FROM outbox WHERE device=? AND boot=?"
    params = (device, boot)
    if sequence_range is not None:
        query += " AND seq BETWEEN ? AND ?"
        params += tuple(sequence_range)

    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(query, params).fetchall()

    expected = {Path(name).name: (digest, state) for name, _, digest, state in rows}
    observed = {file.name: file for file in objects.glob("*.bin") if file.is_file()}
    return {
        "accepted_batches": len(rows),
        "accepted_records": sum(records for _, records, _, _ in rows),
        "not_delivered": [name for name, (_, state) in expected.items() if state != "delivered"],
        "missing": sorted(expected.keys() - observed.keys()),
        "unexpected": sorted(observed.keys() - expected.keys()),
        "different": [
            name for name in sorted(expected.keys() & observed.keys())
            if hashlib.sha256(observed[name].read_bytes()).digest() != expected[name][0]
        ],
    }


def main():
    parser = argparse.ArgumentParser(description="Compare the gateway outbox with downloaded batches")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--objects", required=True, type=Path, help="directory containing one boot's .bin objects")
    parser.add_argument("--device", required=True)
    parser.add_argument("--boot", required=True)
    parser.add_argument("--seq", nargs=2, metavar=("FIRST", "LAST"), type=int,
                        help="inclusive batch range within the boot")
    args = parser.parse_args()
    if args.seq and not 0 <= args.seq[0] <= args.seq[1] <= 0xFFFFFFFF:
        parser.error("--seq must be an ascending range of 32-bit batch numbers")
    if not args.objects.is_dir():
        parser.error("--objects must be a directory")
    result = audit(args.db, args.objects, args.device, args.boot, args.seq)
    if args.seq:
        expected = args.seq[1] - args.seq[0] + 1
        result["expected_batches"] = expected
        result["absent_from_outbox"] = expected - result["accepted_batches"]

    print(json.dumps(result, indent=2))
    failed = any(result[key] for key in ("not_delivered", "missing", "unexpected", "different"))
    return 1 if failed or result.get("absent_from_outbox") or not result["accepted_batches"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
