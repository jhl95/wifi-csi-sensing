# WAN failure testing with a Linux gateway

[日本語](README.md)

This prototype gateway accepts the same `POST /ingest/v1/csi` format as the cloud ingest API. It stores batches of 332-byte PCSI v4 records in SQLite and marks each batch delivered once the upstream collector confirms acceptance. Local HTTP replay covers loopback, single-WAN recovery and OSPF failover. The hardware trial sends CSI from an ESP32-S3 RX through the gateway to Cloud Run over HTTPS and checks the data in Cloud Storage.

## Network namespace replay trials

[netlab.sh](netlab.sh) places the IoT sender, gateway, router and upstream collector in separate Linux network namespaces connected by veth pairs. The router's nftables forwarding policy defaults to drop and allows only TCP port 8080 from the IoT sender to the gateway and from the gateway to the collector, plus return traffic.

| Endpoint | Address | OSPF cost |
|---|---|---:|
| IoT sender | `10.203.10.2` | |
| Gateway | `10.203.20.2` | |
| Upstream primary link | `10.203.30.2` | 10 |
| Upstream backup link | `10.203.40.2` | 100 |
| Upstream loopback | `10.203.99.2/32` | |

The single-WAN trial brings the primary link down and restores it. The dual-WAN trial runs FRRouting in the router and upstream namespaces, waits for both OSPF adjacencies and takes down the primary link. The gateway continues sending to the same upstream loopback address after failover.

### Running the replay trials

Run from the repository root with Python 3.11 or later and NumPy. The smoke test also uses a C11 compiler to build a synthetic fixture.

```bash
python3 lab/csi-gateway/smoke.py
```

The replay trials send 332-byte PCSI v4 records at 100 records/s in batches of 100. A short capture wraps around with a new batch sequence number on each send. Reconciliation uses batch IDs to compare stored bodies with the replay input. The namespace trials require Linux with `iproute2`, `nftables` and `curl`. The OSPF trial also uses FRRouting's `zebra`, `ospfd` and `vtysh`.

```bash
python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode loopback --outage-seconds 10 --output-dir /tmp/csi-loopback

sudo python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode single --outage-seconds 10 --output-dir /tmp/csi-single

sudo python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode ospf --output-dir /tmp/csi-ospf
```

Use a new output directory for each run to hold the SQLite queue, stored batches and logs. The single-WAN and OSPF trials create uniquely prefixed namespaces and remove them on exit.

In the single-WAN trial, the runner records the queued batch count right before link restoration. In the OSPF trial, it measures the kernel route switch and the storage confirmation of the first batch queued after the cut separately. At the end of each trial, the runner compares the stored batches with the input.

### Replay trial results

| Trial | Queue and recovery | Final storage |
|---|---|---:|
| Collector stopped for 10 s over loopback | 10 batches (1,000 records) queued. First retried batch confirmed 3,573 ms after restart | 17 batches, 1,700 records |
| Single WAN down for 10 s on WSL2 | 10 batches (1,000 records) queued before restoration. First retried batch confirmed 3,676 ms after link restoration | 17 batches, 1,700 records |
| OSPF primary link down on WSL2 | Backup route observed at 107 ms. First batch queued after the cut confirmed at 1,022 ms | 24 batches, 2,400 records |

None of the trials had missing batches, extra objects or content mismatches. Loopback replay repeated three records from the [C test fixture](../../tests/packet_fixture.c). The WSL2 trials replayed 100 captured CSI records from GCS at 100 records/s, once per condition. Timing starts when the collector restart or link command finishes. The runner polls the route and delivery state at roughly 100 ms intervals.

## Hardware-to-Cloud Storage trial

The hardware trial used one ESP32-S3 TX and one RX. The RX uploaded over HTTPS to the Windows Wi-Fi address. Windows forwarded the port to the gateway in WSL2. The gateway responded to the RX after writing each batch to SQLite and forwarded batches to the Cloud Run ingest API over HTTPS.

In WSL2, a temporary nftables rule blocked TCP port 443 from the gateway's Linux user to the resolved Cloud Run addresses while keeping the RX-to-gateway LAN path up. After removing the rule, the trial recorded when all queued batches reached `delivered` in SQLite and checked the downloaded Cloud Storage objects by SHA-256 (one run).

| Metric | Observation |
|---|---:|
| Hardware batch confirmed in Cloud Storage before interruption | 1 batch, 100 records (33,200 B) |
| Upstream HTTPS interruption | 10,052 ms |
| Packets matching the blocking rule | 40 |
| Queued just before recovery | 10 batches, 1,000 records (batch sequence 674-683) |
| Time from rule removal until all 10 batches were marked delivered | 6,448 ms |
| SHA-256 comparison with Cloud Storage | 10/10 batches matched, 0 missing |

### Running the hardware trial

Point the RX `CSI_UPLOAD_URL` to the gateway's LAN HTTPS address and `/ingest/v1/csi`. Include the IP address or hostname used by the RX in the server certificate's SAN, and add the lab CA certificate to the RX certificate bundle via `idf.py menuconfig`. Pass the RX device ID and key to the gateway through `CSI_DEVICE_KEYS_JSON`.

```sh
PYTHONPATH=. python3 lab/csi-gateway/gateway.py \
  --listen "$GATEWAY_LISTEN_IP" --port 8444 --db local/outbox.db \
  --tls-cert secrets/gateway.pem --tls-key secrets/gateway.key \
  --upstream "$CLOUD_RUN_URL"
```

Start with a fresh database, confirm that a hardware batch reaches Cloud Storage, and run [hardware_trial.py](hardware_trial.py) as the same Linux user as the gateway. The rule blocks TCP port 443 from that user to the resolved Cloud Run addresses. The runner removes it on exit.

```sh
sudo -v
python3 lab/csi-gateway/hardware_trial.py --db local/outbox.db \
  --host "$CLOUD_RUN_HOST" --device "$DEVICE_ID" --boot "$BOOT_ID" --seconds 10
```

Download only the batches listed in `pending_ids` into an empty directory and run [audit.py](audit.py), passing the inclusive batch sequence range as `FIRST` and `LAST`.

```sh
python3 lab/csi-gateway/audit.py --db local/outbox.db \
  --objects local/downloaded --device "$DEVICE_ID" --boot "$BOOT_ID" \
  --seq "$FIRST" "$LAST"
```

With OpenSSL installed, `python3 lab/csi-gateway/smoke.py --tls` verifies HTTPS ingress, retries and duplicate handling locally.

## Files

- [gateway.py](gateway.py): HTTP/HTTPS ingress, SQLite queue and upstream retries
- [replay.py](replay.py): PCSI v4 capture replay client
- [netlab.sh](netlab.sh): Linux network namespaces, veth links, nftables and link control
- [wan_trial.py](wan_trial.py): Loopback, single-WAN and OSPF trial runner and reconciliation
- [hardware_trial.py](hardware_trial.py): Cloud Run TCP 443 interruption and recovery timing during live uploads
- [audit.py](audit.py): SHA-256 comparison between the SQLite outbox and downloaded GCS objects
- [smoke.py](smoke.py): Local retry, duplicate and TLS verification
