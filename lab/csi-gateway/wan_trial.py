import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from lab_util import REPO, health, loopback_ports, start_process, stop_process, wait_for

sys.path.insert(0, str(REPO))

from cloud.csi_packet import PACKET_SIZE, decode_packet
from gateway import stats

LAB = Path(__file__).resolve().parent
DEVICE = "rx-lab"
RX_ADDR = "10.203.20.2"
PRIMARY_ADDR = "10.203.30.2"
OSPF_ADDR = "10.203.99.2"
RECORDS_PER_BATCH = 100


def namespace(prefix, name):
    return ["ip", "netns", "exec", f"{prefix}-{name}"]


def netlab(action, prefix):
    env = os.environ.copy()
    env["CSI_LAB_NAMESPACE_PREFIX"] = prefix
    subprocess.run(["bash", str(LAB / "netlab.sh"), action], check=True, env=env)


def frr(stack, prefix, component, work, env):
    if component == "router":
        primary = "r-wan"
        backup = "r-backup"
        passive = "r-gw"
        router_id = "10.203.30.1"
        passive_prefix = "10.203.20.0/24"
    else:
        primary = "up0"
        backup = "up1"
        passive = "lo"
        router_id = PRIMARY_ADDR
        passive_prefix = f"{OSPF_ADDR}/32"

    folder = work / component
    folder.mkdir()
    owner = pwd.getpwnam("frr")
    os.chown(folder, owner.pw_uid, owner.pw_gid)
    (folder / "zebra.conf").write_text(f"hostname {component}\n")
    (folder / "ospfd.conf").write_text(f"""hostname {component}
interface {primary}
 ip ospf network point-to-point
 ip ospf cost 10
 ip ospf hello-interval 1
 ip ospf dead-interval 4
!
interface {backup}
 ip ospf network point-to-point
 ip ospf cost 100
 ip ospf hello-interval 1
 ip ospf dead-interval 4
!
router ospf
 ospf router-id {router_id}
 passive-interface {passive}
 network 10.203.30.0/24 area 0
 network 10.203.40.0/24 area 0
 network {passive_prefix} area 0
!
""")

    for daemon in ("zebra", "ospfd"):
        executable = shutil.which(daemon) or f"/usr/lib/frr/{daemon}"
        process = start_process(
            stack, namespace(prefix, component) + [
                executable, "-f", str(folder / f"{daemon}.conf"),
                "-i", str(folder / f"{daemon}.pid"), "-z", str(folder / "zserv.api"),
                "--vty_socket", str(folder), "-P", "0",
            ], env, folder / f"{daemon}.log",
        )
        wait_for(lambda: process.poll() is not None or (folder / f"{daemon}.vty").exists())
        if process.poll() is not None:
            raise RuntimeError((folder / f"{daemon}.log").read_text().strip())
    return folder


def neighbors_ready(folder):
    result = subprocess.run(
        ["vtysh", "--vty_socket", str(folder), "-d", "ospfd", "-c", "show ip ospf neighbor"],
        capture_output=True, text=True, timeout=2,
    )
    primary_ready = False
    backup_ready = False
    for line in result.stdout.splitlines():
        if "Full" not in line:
            continue
        if "r-wan" in line:
            primary_ready = True
        if "r-backup" in line:
            backup_ready = True
    return primary_ready and backup_ready


def route_interface(prefix):
    result = subprocess.run(
        ["ip", "-n", f"{prefix}-router", "-j", "route", "get", OSPF_ADDR],
        capture_output=True, text=True, timeout=2,
    )
    if result.returncode == 0:
        return json.loads(result.stdout)[0].get("dev")
    return None


def latest(db, state=None):
    with closing(sqlite3.connect(db, timeout=1)) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), -1) FROM outbox WHERE ? IS NULL OR state=?",
            (state, state),
        ).fetchone()
    return row[0]


def confirmed(db, seq):
    return latest(db, "delivered") >= seq


def prepare_input(path, output, batches):
    size = RECORDS_PER_BATCH * PACKET_SIZE
    total = size * batches
    with path.open("rb") as source:
        raw = source.read(total)
    if not raw or len(raw) % PACKET_SIZE:
        raise ValueError("capture must contain complete PCSI records")
    for offset in range(0, len(raw), PACKET_SIZE):
        decode_packet(raw[offset : offset + PACKET_SIZE])

    repeats = (total + len(raw) - 1) // len(raw)
    output.write_bytes((raw * repeats)[:total])
    return len(raw) // PACKET_SIZE


def reconcile(capture_input, output, batches):
    size = RECORDS_PER_BATCH * PACKET_SIZE
    missing = 0
    mismatched = 0
    names = {f"{seq:010d}.bin" for seq in range(batches)}
    with capture_input.open("rb") as source:
        for seq in range(batches):
            expected = source.read(size)
            saved = output / f"{seq:010d}.bin"
            if not saved.exists():
                missing += 1
            elif saved.read_bytes() != expected:
                mismatched += 1
    extra = len({saved.name for saved in output.glob("*.bin")} - names)
    return {"missing_batches": missing, "different_bodies": mismatched, "extra_objects": extra}


def probe(cmd, address):
    if not cmd:
        return health(address)
    result = subprocess.run(
        cmd + ["curl", "-fsS", "--max-time", "1", address + "/health"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
    )
    return result.returncode == 0


def wait_for_replay_baseline(process, seq, db):
    wait_for(lambda: process.poll() is not None or confirmed(db, seq))
    if process.poll() is not None and process.returncode:
        raise RuntimeError("replay failed before the fault was applied")


def run(args, work, stack):
    ospf = args.mode == "ospf"
    loopback = args.mode == "loopback"
    batch_count = 24 if ospf else args.outage_seconds + 7
    capture_input = work / "input.bin"
    source_count = prepare_input(args.capture, capture_input, batch_count)

    boot = uuid.uuid4().hex
    prefix = f"csi-lab-{boot[:12]}"
    db = work / "queue.db"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO)
    env["CSI_DEVICE_KEYS_JSON"] = json.dumps({DEVICE: secrets.token_hex(16)})
    env["CSI_LOCAL_DIR"] = str(work / "stored")
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    if loopback:
        device_ns = []
        gateway_ns = []
        upstream_ns = []
        rx_host = "127.0.0.1"
        upstream_host = "127.0.0.1"
        rx_port, upstream_port = loopback_ports()
    else:
        netlab("setup-ospf" if ospf else "setup", prefix)
        stack.callback(netlab, "down", prefix)
        device_ns = namespace(prefix, "iot")
        gateway_ns = namespace(prefix, "gateway")
        upstream_ns = namespace(prefix, "upstream")
        rx_host = RX_ADDR
        upstream_host = OSPF_ADDR if ospf else PRIMARY_ADDR
        rx_port = 8080
        upstream_port = 8080

        if ospf:
            work.chmod(0o711)
            router = frr(stack, prefix, "router", work, env)
            frr(stack, prefix, "upstream", work, env)
            wait_for(lambda: route_interface(prefix) == "r-wan" and neighbors_ready(router))

    gateway_url = f"http://{rx_host}:{rx_port}"
    upstream_url = f"http://{upstream_host}:{upstream_port}"
    upstream_cmd = upstream_ns + [sys.executable, "-m", "cloud.ingest"]
    upstream_env = env.copy()
    upstream_env["PORT"] = str(upstream_port)
    upstream_log = work / "upstream.log"
    upstream = start_process(stack, upstream_cmd, upstream_env, upstream_log)
    wait_for(lambda: probe(gateway_ns, upstream_url))

    gateway_cmd = gateway_ns + [
        sys.executable, str(LAB / "gateway.py"), "--db", str(db), "--listen", rx_host,
        "--port", str(rx_port), "--upstream", upstream_url,
    ]
    start_process(stack, gateway_cmd, env, work / "gateway.log")
    wait_for(lambda: probe(device_ns, gateway_url))

    replay = start_process(stack, device_ns + [
        sys.executable, str(LAB / "replay.py"), str(capture_input), "--target", gateway_url,
        "--boot-id", boot, "--rate", "100", "--batch", str(RECORDS_PER_BATCH),
    ], env, work / "replay.log")
    wait_for_replay_baseline(replay, 1, db)

    if loopback:
        stop_process(upstream)
    else:
        netlab("wan-down", prefix)
    cut_at = time.monotonic()
    after_cut = latest(db) + 1
    result = {"mode": args.mode, "source_records_used": source_count, "expected_batches": batch_count}

    if ospf:
        wait_for(lambda: route_interface(prefix) == "r-backup")
        result["route_switch_observed_ms"] = round((time.monotonic() - cut_at) * 1000)
        wait_for(lambda: confirmed(db, after_cut))
        result["first_delivery_observed_ms_after_cut"] = round((time.monotonic() - cut_at) * 1000)
    else:
        time.sleep(args.outage_seconds)
        queue_before_restore = stats(db)
        result["queue_before_restore"] = queue_before_restore
        if confirmed(db, after_cut) or not any(row["state"] == "pending" for row in queue_before_restore):
            raise RuntimeError("outage did not leave new batches queued")

        if loopback:
            start_process(stack, upstream_cmd, upstream_env, upstream_log)
        else:
            netlab("wan-up", prefix)
        restore_at = time.monotonic()
        wait_for(lambda: confirmed(db, after_cut))
        result["first_delivery_observed_ms_after_restore"] = round((time.monotonic() - restore_at) * 1000)

    if replay.wait(timeout=batch_count + 5):
        raise RuntimeError((work / "replay.log").read_text().strip())
    wait_for(lambda: confirmed(db, batch_count - 1))

    output = work / "stored" / "csi" / DEVICE / boot
    result["final_queue"] = stats(db)
    comparison = reconcile(capture_input, output, batch_count)
    result.update(comparison)
    print(json.dumps(result, indent=2))
    files_differ = any(comparison.values())
    queue_incomplete = any(row["state"] != "delivered" for row in result["final_queue"])
    if files_differ or queue_incomplete:
        raise SystemExit("final reconciliation failed")


def main():
    parser = argparse.ArgumentParser(description="Replay PCSI captures during an isolated WAN failure")
    parser.add_argument("capture", type=Path, help="PCSI v4 capture (332 bytes per record)")
    parser.add_argument("--mode", choices=("loopback", "single", "ospf"), required=True)
    parser.add_argument("--outage-seconds", type=int, default=10)
    parser.add_argument("--output-dir", type=Path, help="new directory for SQLite, captures and logs")
    args = parser.parse_args()
    if not 2 <= args.outage_seconds <= 300:
        parser.error("outage duration must be 2-300 seconds")
    if args.mode != "loopback" and os.geteuid() != 0:
        parser.error("run single and ospf as root on Linux with network namespace support")
    try:
        with ExitStack() as stack:
            if args.output_dir:
                work = args.output_dir.resolve()
                work.mkdir(mode=0o700)
            else:
                work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="csi-wan-")))
            run(args, work, stack)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
