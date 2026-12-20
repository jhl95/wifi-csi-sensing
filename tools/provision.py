import argparse
import asyncio
from getpass import getpass
import importlib
import json
import os
from pathlib import Path
import re
import sys


def validate_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"PROV_[0-9A-F]{6}", name):
        raise ValueError("Use the PROV_XXXXXX name from the RX serial log")
    return name


def validate_pop(pop):
    if not isinstance(pop, str) or not re.fullmatch(r"[!-~]{8,64}", pop):
        raise ValueError("PoP must contain 8-64 printable ASCII characters (no spaces)")
    return pop


def parse_qr(text):
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("Expected an ESP provisioning QR JSON payload") from None
    if not isinstance(data, dict) or data.get("ver") != "v1" or data.get("transport") != "ble":
        raise ValueError("Expected a v1 BLE provisioning QR payload")
    return validate_name(data.get("name")), validate_pop(data.get("pop"))


def wifi_fields(ssid, password):
    ssid_bytes, password_bytes = ssid.encode("utf-8"), password.encode("utf-8")
    if not 1 <= len(ssid_bytes) <= 32 or b"\0" in ssid_bytes:
        raise ValueError("SSID must contain 1-32 UTF-8 bytes without NUL")
    if (password_bytes and not 8 <= len(password_bytes) <= 63) or b"\0" in password_bytes:
        raise ValueError("Use an empty password or 8-63 UTF-8 bytes without NUL")
    # Preserve the UTF-8 bytes through esp_prov's Latin-1 encoding.
    return ssid_bytes.decode("latin-1"), password_bytes.decode("latin-1")


def load_sdk():
    root = os.environ.get("IDF_PATH")
    if not root:
        raise RuntimeError("Open an ESP-IDF 5.4 terminal first")
    helper = Path(root) / "tools" / "esp_prov"
    if not (helper / "esp_prov.py").is_file():
        raise RuntimeError("ESP-IDF provisioning helper not found")
    importlib.import_module("bleak")
    sys.path.insert(0, str(helper))
    return importlib.import_module("esp_prov")


async def scan():
    from bleak import BleakScanner

    devices = await BleakScanner.discover(timeout=8)
    return sorted(
        (d.name, d.address) for d in devices if d.name and re.fullmatch(r"PROV_[0-9A-F]{6}", d.name)
    )


async def provision(sdk, name, pop, ssid, password, timeout=60):
    name = validate_name(name)
    pop = validate_pop(pop)
    ssid, password = wifi_fields(ssid, password)

    tp = None
    try:
        async with asyncio.timeout(45):
            tp = await sdk.get_transport("ble", name)
            if tp is None:
                raise RuntimeError("BLE connection failed")
            sec = sdk.get_security(1, 0, "", "", pop=pop, verbose=False)
            if not await sdk.establish_session(tp, sec):
                raise RuntimeError("Security1 authentication failed")
            if not await sdk.send_wifi_config(tp, sec, ssid, password):
                raise RuntimeError("Wi-Fi configuration rejected")
            if not await sdk.apply_wifi_config(tp, sec):
                raise RuntimeError("Wi-Fi configuration could not be applied")
        async with asyncio.timeout(timeout):
            while True:
                status = await sdk.get_wifi_config(tp, sec)
                if status == "connected":
                    return
                if status not in ("connecting", "disconnected"):
                    raise RuntimeError("RX did not report a successful Wi-Fi connection")
                await asyncio.sleep(1)
    finally:
        if tp is not None:
            try:
                await asyncio.wait_for(tp.disconnect(), timeout=10)
            except Exception:
                # RX may already have closed BLE.
                pass


def main():
    parser = argparse.ArgumentParser(description="Provision RX Wi-Fi over BLE (Security 1)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scan", action="store_true", help="list nearby provisioning devices")
    mode.add_argument("--name", help="RX name from its serial log")
    mode.add_argument("--qr", action="store_true", help="prompt for ESP QR JSON payload")
    args = parser.parse_args()
    if args.scan:
        try:
            for name, address in asyncio.run(scan()):
                print(name, address)
        except Exception as exc:
            parser.exit(1, f"BLE scan failed: {exc}\n")
        return
    if not sys.stdin.isatty():
        parser.exit(1, "Open an interactive terminal for provisioning.\n")

    try:
        if args.qr:
            name, pop = parse_qr(getpass("QR payload: "))
        else:
            name = validate_name(args.name)
            pop = validate_pop(getpass("BLE PoP: "))
        ssid = input("Wi-Fi SSID: ")
        password = getpass("Wi-Fi password (empty for open network): ")
        wifi_fields(ssid, password)
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    except EOFError:
        parser.exit(1, "Provisioning input ended.\n")

    try:
        sdk = load_sdk()
        print(f"Provisioning {name} over BLE...")
        asyncio.run(provision(sdk, name, pop, ssid, password))
    except TimeoutError:
        parser.exit(1, "BLE provisioning timed out.\n")
    except (ImportError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        parser.exit(1, f"BLE provisioning failed ({type(exc).__name__}).\n")

    print("RX reported Wi-Fi connected. Confirm IP address in the serial log.")


if __name__ == "__main__":
    main()
