import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

PARTITION_SIZE = "0x6000"
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{3,64}")
MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")


def text(profile, key, minimum, maximum):
    value = profile.get(key, "")
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        raise ValueError(f"invalid length for {key}")
    if any(not "!" <= char <= "~" for char in value):
        raise ValueError(f"{key} must use printable ASCII without spaces")
    return value


def https_url(value, *, origin_only):
    parts = urlsplit(value)
    _ = parts.port
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.fragment:
        raise ValueError("expected an HTTPS URL")
    if origin_only and (parts.path or parts.query):
        raise ValueError("ota_origin must contain only scheme, host and optional port")


def profile_rows(profile):
    if not isinstance(profile, dict):
        raise ValueError("expected a device profile object")
    device = text(profile, "device_id", 3, 64)
    tx = text(profile, "tx_mac", 17, 17)
    if not DEVICE_ID.fullmatch(device) or not MAC.fullmatch(tx):
        raise ValueError("invalid device ID or transmitter MAC")
    octets = bytes.fromhex(tx.replace(":", ""))
    if not any(octets) or octets[0] & 1:
        raise ValueError("tx_mac must be a unicast MAC")
    origin = text(profile, "ota_origin", 9, 191)
    https_url(origin, origin_only=True)
    ota_key = text(profile, "ota_key", 24, 128)
    ingest_url = text(profile, "ingest_url", 0, 255)
    ingest_key = text(profile, "ingest_key", 0, 128)
    if ingest_url or ingest_key:
        https_url(ingest_url, origin_only=False)
        if len(ingest_key) < 24 or ingest_key == ota_key:
            raise ValueError("use a separate ingest_key of at least 24 characters")
    required = profile.get("require_csi", False)
    if type(required) is not bool:
        raise ValueError("require_csi must be true or false")
    gpio = profile.get("test_fail_gpio", 255)
    if type(gpio) is not int or gpio not in {*range(49), 255}:
        raise ValueError("invalid test_fail_gpio")
    return [
        ("receiver", "namespace", "", ""),
        ("device_id", "data", "string", device),
        ("tx_mac", "data", "string", tx),
        ("pop", "data", "string", text(profile, "pop", 8, 64)),
        ("ota_origin", "data", "string", origin),
        ("ota_key", "data", "string", ota_key),
        ("ingest_url", "data", "string", ingest_url),
        ("ingest_key", "data", "string", ingest_key),
        ("require_csi", "data", "u8", int(required)),
        ("test_fail_gpio", "data", "u8", gpio),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--idf", type=Path, default=os.environ.get("IDF_PATH"))
    args = parser.parse_args()
    if args.idf is None:
        parser.error("open an ESP-IDF terminal or set --idf")
    generator = args.idf / "components" / "nvs_flash" / "nvs_partition_generator" / "nvs_partition_gen.py"
    if not generator.is_file():
        parser.error("NVS partition generator not found")

    try:
        rows = profile_rows(json.loads(args.profile.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as folder:
            temporary = Path(folder)
            csv_file = temporary / "device.csv"
            binary = temporary / "device.bin"
            with csv_file.open("w", newline="", encoding="utf-8") as out:
                writer = csv.writer(out)
                writer.writerow(("key", "type", "encoding", "value"))
                writer.writerows(rows)
            result = subprocess.run(
                [sys.executable, str(generator), "generate", str(csv_file), str(binary), PARTITION_SIZE],
                capture_output=True, check=False,
            )
            if result.returncode:
                raise ValueError("ESP-IDF could not generate the device partition")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                         0o600)
            with os.fdopen(fd, "wb") as out, binary.open("rb") as source:
                shutil.copyfileobj(source, out)
    except (OSError, ValueError) as err:
        parser.exit(1, f"{err}\n")
    print(f"Created {args.output}; write it to device_cfg at 0x912000")


if __name__ == "__main__":
    main()
