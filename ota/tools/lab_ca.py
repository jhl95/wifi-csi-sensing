import argparse
import ipaddress
import re
import subprocess
from pathlib import Path


def create(out, host, openssl="openssl"):
    try:
        address = ipaddress.ip_address(host)
        san = f"IP:{address.compressed}"
        identity = ("-verify_ip", address.compressed)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,126}", host):
            raise ValueError("expected a DNS name or IP address") from None
        san = f"DNS:{host}"
        identity = ("-verify_hostname", host)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    extensions = out / "server.ext"
    extensions.write_text(
        f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n",
        encoding="ascii",
    )

    def run(*args):
        subprocess.run([openssl, *args], cwd=out, check=True, capture_output=True)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "90",
        "-subj", "/CN=CSI OTA lab CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash", "-keyout", "ca.key", "-out", "ca.pem")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
        "-subj", f"/CN={host}")
    run("x509", "-req", "-sha256", "-days", "30", "-in", "server.csr", "-CA", "ca.pem",
        "-CAkey", "ca.key", "-CAcreateserial", "-extfile", "server.ext", "-out", "server.pem")
    run("verify", "-x509_strict", "-purpose", "sslserver", *identity, "-CAfile", "ca.pem", "server.pem")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--openssl", default="openssl")
    args = parser.parse_args()
    try:
        create(args.directory, args.host, args.openssl)
    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"{err}\n")
    print(f"Created lab certificates in {args.directory}")


if __name__ == "__main__":
    main()
