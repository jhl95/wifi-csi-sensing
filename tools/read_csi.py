import argparse
import json
import sys
import time
from pathlib import Path

from cloud.csi_packet import PACKET_SIZE, counter_steps, decode_batch, decode_packet


def summarize(packets):
    steps = counter_steps([p.rx_sequence for p in packets])
    probes = [p for p in packets if p.tx_valid]
    tx = [p.tx_sequence for p in probes]
    tx_steps = counter_steps(tx)
    repeated = [(a, b) for a, b in zip(probes, probes[1:]) if a.tx_sequence == b.tx_sequence]
    time_steps = counter_steps([p.timestamp_us for p in packets])
    plausible = all(0 < step < 1_000_000 for step in time_steps)
    elapsed = sum(time_steps) / 1e6
    return {
        "records": len(packets),
        "rx_first": packets[0].rx_sequence,
        "rx_last": packets[-1].rx_sequence,
        "rx_missing": sum(step - 1 for step in steps if 1 < step < 2**31),
        "rx_non_forward": sum(step == 0 or step >= 2**31 for step in steps),
        "queue_drops_last": packets[-1].queue_drops,
        "serial_errors_last": packets[-1].uart_errors,
        "tx_first": tx[0] if tx else None,
        "tx_last": tx[-1] if tx else None,
        "invalid_tx": len(packets) - len(tx),
        "tx_missing": sum(step - 1 for step in tx_steps if 1 < step < 2**31),
        "tx_non_forward": sum(step == 0 or step >= 2**31 for step in tx_steps),
        "tx_repeated": len(repeated),
        "tx_same_tick_and_wifi_seq": sum(
            a.tx_tick == b.tx_tick and a.wifi_sequence == b.wifi_sequence for a, b in repeated
        ),
        "tx_backward": sum(step >= 2**31 for step in tx_steps),
        "first_word_invalid": sum(p.first_word_invalid for p in packets),
        "gain_valid": sum(p.gain_valid for p in packets),
        "rx_rate_hz": (len(packets) - 1) / elapsed if elapsed and plausible else None,
    }


def read_binary_stream(chunks):
    pending = bytearray()
    records = bytearray()
    rejected = 0
    for chunk in chunks:
        pending.extend(chunk)
        while True:
            start = pending.find(b"PCSI")
            if start < 0:
                del pending[:-3]
                break
            del pending[:start]
            if len(pending) < PACKET_SIZE:
                break
            frame = bytes(pending[:PACKET_SIZE])
            try:
                decode_packet(frame)
            except ValueError:
                rejected += 1
                del pending[:1]
                continue
            records.extend(frame)
            del pending[:PACKET_SIZE]
    return bytes(records), rejected


def serial_chunks(port, duration):
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        chunk = port.read(4096)
        if chunk:
            yield chunk


def main():
    parser = argparse.ArgumentParser(
        description="Read binary CSI records and print capture statistics"
    )
    parser.add_argument("file", type=Path, nargs="?")
    parser.add_argument("--port", help="read the RX serial port directly")
    parser.add_argument("--baud", type=int, default=921600)
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("-o", "--output", type=Path, help="save extracted binary records")
    args = parser.parse_args()
    if bool(args.file) == bool(args.port):
        parser.error("provide a file or --port, not both")
    if args.output and not args.port:
        parser.error("--output requires --port")

    if args.port:
        if not args.output or not 1 <= args.seconds <= 300 or args.baud <= 0:
            parser.error("--port requires --output, positive baud and 1-300 seconds")
        if args.output.exists():
            parser.error("output already exists")
        try:
            import serial
        except ImportError:
            parser.exit(1, "Install pyserial to read a serial port.\n")
        with serial.Serial(args.port, args.baud, timeout=0.1) as port:
            data, rejected = read_binary_stream(serial_chunks(port, args.seconds))
        print(f"Rejected CSI records: {rejected}", file=sys.stderr)
        if not data:
            parser.exit(1, "No valid CSI records found.\n")
        with args.output.open("xb") as output:
            output.write(data)
    else:
        data = args.file.read_bytes()
    print(json.dumps(summarize(decode_batch(data)), indent=2))


if __name__ == "__main__":
    main()
