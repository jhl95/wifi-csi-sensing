import argparse
from contextlib import closing
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import time


def addresses(host):
    return sorted({ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(
        host, 443, type=socket.SOCK_STREAM,
    )}, key=lambda addr: (addr.version, int(addr)))


def nft_spec(table, uid, peers, seconds):
    lines = [f"table inet {table} {{"]
    rules = []
    for version, family, kind in [(4, "ip", "ipv4_addr"), (6, "ip6", "ipv6_addr")]:
        entries = [f"{addr} timeout {seconds + 2}s" for addr in peers if addr.version == version]
        if entries:
            lines.append(
                f"set peers{version} {{ type {kind}; flags timeout; "
                f"elements = {{ {', '.join(entries)} }}; }}"
            )
            rules.append(
                f"meta skuid {uid} {family} daddr @peers{version} tcp dport 443 "
                "counter reject with tcp reset;"
            )
    lines.append("chain csi_output { type filter hook output priority 0; policy accept;")
    return "\n".join([*lines, *rules, "}", "}", ""])


def nft(*args, input=None):
    return subprocess.run(
        ["sudo", "-n", "nft", *args], input=input, text=True, check=True,
        capture_output=True,
    ).stdout


def snapshot(conn, device, boot, after=-1):
    return conn.execute(
        "SELECT seq, id, records, state, attempts FROM outbox "
        "WHERE device = ? AND boot = ? AND seq > ? ORDER BY seq",
        (device, boot, after),
    ).fetchall()


def emit(phase, **values):
    print(json.dumps({"phase": phase, "utc": datetime.now(timezone.utc).isoformat(), **values}), flush=True)


def run(conn, device, boot, host, seconds):
    baseline = snapshot(conn, device, boot)
    if not baseline:
        recent = conn.execute(
            "SELECT device, boot, id, state FROM outbox ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if recent:
            emit("latest_outbox_batch", **dict(recent))
        raise RuntimeError("no batches found for device and boot")
    delivered = [row["seq"] for row in baseline if row["state"] == "delivered"]
    if not delivered:
        emit("baseline_states", states=sorted({row["state"] for row in baseline}))
        raise RuntimeError("no delivered batch found for boot")
    last = baseline[-1]["seq"]
    peers = addresses(host)
    if not peers:
        raise RuntimeError("no Cloud Run address resolved")
    table = f"csi_hw_trial_{os.getpid()}"
    emit("before", last_accepted=last, last_delivered=delivered[-1],
         baseline_batches=len(baseline), baseline_pending=sum(row["state"] == "pending" for row in baseline),
         table=table, resolved_destinations=len(peers))

    removed = False
    try:
        nft("-f", "-", input=nft_spec(table, os.getuid(), peers, seconds))
        started = time.monotonic()
        emit("outage_started", planned_seconds=seconds)
        time.sleep(seconds)
        during = snapshot(conn, device, boot, last)
        counts = nft("list", "chain", "inet", table, "csi_output")
        hits = sum(int(n) for n in re.findall(r"counter packets (\d+)", counts))
        nft("delete", "table", "inet", table)
        removed = True
        restored = time.monotonic()
    finally:
        if not removed:
            subprocess.run(["sudo", "-n", "nft", "delete", "table", "inet", table], check=False)

    pending = [row for row in during if row["state"] == "pending"]
    ids = [row["id"] for row in pending]
    emit("outage_ended", observed_ms=round((restored - started) * 1000),
         blocked_packets=hits, pending_ids=ids,
         pending_records=sum(row["records"] for row in pending))
    if not hits or not ids:
        raise RuntimeError("no blocked packets or pending batches observed")

    deadline = restored + 30
    while time.monotonic() < deadline:
        by_id = {row["id"]: row["state"] for row in snapshot(conn, device, boot, last)}
        if all(by_id.get(oid) == "delivered" for oid in ids):
            emit("recovered", observed_ms=round((time.monotonic() - restored) * 1000),
                 delivered_ids=ids)
            return
        if any(by_id.get(oid) == "failed" for oid in ids):
            raise RuntimeError("queued batch marked failed")
        time.sleep(0.2)
    raise RuntimeError("pending batches not delivered within 30 s")


def main():
    parser = argparse.ArgumentParser(description="Measure a short interruption of the gateway uplink")
    parser.add_argument("--host", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--boot", required=True)
    parser.add_argument("--seconds", type=int, default=10, choices=range(2, 31), metavar="2-30")
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("run as the gateway user after sudo -v")
    if not args.db.is_file():
        parser.error("gateway outbox does not exist")

    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            run(conn, args.device, args.boot, args.host, args.seconds)
    except subprocess.CalledProcessError as exc:
        parser.exit(1, (exc.stderr or str(exc)).rstrip() + "\n")
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
