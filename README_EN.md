# Wi-Fi CSI Sensing

I worked on non-contact human activity recognition using Wi-Fi channel state information (CSI), from measurement system design and embedded implementation through data collection and signal processing to FAR-RC design, implementation and experimental evaluation. Cloud integration for a monitoring app led to hardware HTTPS tests and a Linux gateway lab for WAN failure testing.

**Engineering portfolio** [leejeongheon-engineering.jhl1346.workers.dev](https://leejeongheon-engineering.jhl1346.workers.dev/)

[Troubleshooting](docs/troubleshooting_EN.md) | [FAR-RC](far_rc/README_EN.md) | [日本語](README.md)

```mermaid
flowchart TD
    TX["ESP32-S3 TX"] -->|"ESP-NOW probes"| RX["ESP32-S3 RX<br/>CSI capture and 332-byte encoding"]
    RX -->|"Direct HTTPS upload"| RUN["Cloud Run<br/>Authenticate, validate and store"]
    RX -->|"WAN failure trial"| GW["Linux gateway<br/>Queue in SQLite and retry"]
    GW -->|"Forward over HTTPS"| RUN
    RUN --> GCS["Cloud Storage<br/>Store CSI batches"]
    GCS -->|"Eventarc and status update service"| DB["Firebase<br/>Update collection status"]
```

## Implementation and testing

1. The [CSI collection and storage pipeline](#csi-collection) packs measurements from an ESP32-S3 into 332-byte records, sends them over HTTPS and stores them in Cloud Storage.
2. The [WAN failure tests](lab/csi-gateway/README_EN.md) cover retransmission after WAN recovery and OSPF route failover on a Linux gateway.
3. The [Wi-Fi OTA trial](ota/README_EN.md) compared sequential and concurrent updates on three receivers. The OTA receiver is built separately in `ota/` with its own partition layout and first-boot checks to preserve the original capture firmware configuration.

## CSI collection

The TX sends a 32-bit sequence number and a 32-bit FreeRTOS tick over ESP-NOW (2.4 GHz, HT20, MCS0 LGI) on a 10 ms cycle. On the RX, `csi_callback` copies 128 bytes of CSI from the configured TX and adds the receive timestamp and other metadata to a `csi_sample_t`. It extracts the TX sequence number and tick from a valid probe and applies gain correction when available before queuing the sample. The `packet_task` serializes the sample into a custom 332-byte binary record with CRC32 (marker `PCSI`).

| Mode | Data path | Hardware test result |
|---|---|---|
| Fixed-channel measurement | 32-entry receive queue → UART0 → PC | 30,004 records in 5 minutes, 100.003 Hz. No receive-queue drops, UART errors or rejected records |
| Collection with Wi-Fi connected | 64-entry receive queue → PSRAM batches (up to 100 records × 8 slots) → HTTPS → Cloud Run → Cloud Storage | Verified CRC32 for all 100 records in a 33,200-byte GCS object |
| Collection status update | Object creation → Eventarc → separate Cloud Run service → Firebase Realtime Database | Tested duplicate and older event delivery and RX reboot |

The custom binary format uses little-endian fields and starts with the four-byte marker `PCSI`. Raw and gain-corrected CSI each occupy 128 bytes in imaginary, real order.

| Byte offsets | Contents |
|---|---|
| 0-3 | Marker `PCSI` |
| 4 | Format version (`4`) |
| 5-319 | Remaining header, receive metadata, CSI and gain correction fields |
| 320-323 | TX sequence number |
| 324-327 | TX tick |
| 328-331 | CRC32 of the first 328 bytes |

## Channel control

At the default probe period, the TX searches the locally allowed channels in the range 1-11 at 500 ms intervals. It locks on an ACK with the expected source MAC, frame marker and current channel. It resumes scanning if no matching ACK arrives for 4 seconds. A TX semaphore limits outstanding sends to one, and a separate RX task consumes the eight-entry ACK queue.

## Cloud Run

I worked on cloud integration for the Ongyeol Island monitoring app. The development app provisioned Wi-Fi over BLE, and the device uploaded CSI over HTTPS. I then used a separate GCP project to verify storage in Cloud Storage and the Firebase collection status update (`batch_received`). The fields `prediction_available` and `alert_enabled` are both fixed at `false`.

BLE provisioning uses ESP-IDF Security 1 and a device-specific proof of possession (PoP). The HTTPS collector uses a separate device key. On boot, the RX connects using the Wi-Fi settings saved in NVS. Enable `CSI_REPROVISION_ON_TIMEOUT` to return to BLE provisioning if the startup connection times out.

The RX closes a batch when it reaches 100 records (33,200 B), one second has elapsed since its first record or 200 ms have passed without new input. It uses eight PSRAM slots, with a fallback to two internal RAM slots. A separate task makes up to three attempts including the first, with retry waits of 500 ms and 1,000 ms.

Build the collection server from the repository root with `docker build -f cloud/Dockerfile -t csi-ingest .`. Set `CSI_DEVICE_KEYS_JSON` and `CSI_BUCKET` in the runtime environment. Use `CSI_LOCAL_DIR` for local storage tests.

- `GET /health`: server health check
- `POST /ingest/v1/csi`: device authentication, length and CRC32 validation, and CSI batch storage. An identical retry returns HTTP 200 (`new=false`), while a different body under the same ID returns HTTP 409

The status update handler runs as a separate service receiving authenticated Eventarc requests. A Firebase transaction compares the object creation time, `boot_id` and batch sequence. Set `CSI_BUCKET` and `FIREBASE_DATABASE_URL`, then run:

```sh
python -m pip install firebase-admin functions-framework
functions-framework --source cloud/state_update.py --target storage_event --signature-type cloudevent
```

## Improvements from hardware testing

- HTTPS upload bottleneck: Added counters to isolate where records were lost, then changed the batch completion timing and reused the HTTP client. Upload throughput improved from 55.4 to 99.9 records/s. The final measurement interval of about 70 seconds had no receive-queue drops or recorded upload losses.
- Duplicate TX sequence numbers: Confirmed matching TX ticks and Wi-Fi sequence numbers for all 45 duplicates in the UART capture. With duplicates excluded, there were 34 missing sequence numbers and no backward steps.
- Cloud Run 404 error: Compared the responses from a test service and the collection API, then switched the external health check to `/health`. Verified HTTPS upload from the RX and storage in GCS.

See [Troubleshooting](docs/troubleshooting_EN.md) for the measurements, diagnosis and fixes.

## WAN failure testing with a Linux gateway

The [direct-upload DNS failure test](docs/troubleshooting_EN.md#batch-retries-during-dns-failure) led to a Linux gateway with a SQLite queue. In the hardware trial, the ESP32-S3 RX continued sending to the gateway over HTTPS while the gateway's Cloud Run uplink was blocked for 10,052 ms. All 10 queued batches (1,000 records) were marked delivered 6,448 ms after recovery. The SHA-256 hashes of all 10 batches downloaded from Cloud Storage matched the gateway's records.

Separate Linux network namespace trials replayed captured CSI to measure retries after a single-WAN outage and route failover with OSPF. See the [test setup, measurements and reproduction commands](lab/csi-gateway/README_EN.md).

## FAR-RC research

The research paper's experiments using one TX and three RX devices achieved classification accuracies of 93.83% in a regular indoor environment (E1) and 96.00% in a soundproof room (E2). The three E2 participants also took part in E1. See [FAR-RC code and evaluation conditions](far_rc/README_EN.md) for the model and experimental results.

The hardware tests in this repository use one TX and one RX to verify CSI collection, transfer, storage and status updates.

## Follow-up development

[Wi-Fi OTA for ESP32-S3 receivers](ota/README_EN.md) sends the same firmware over HTTPS to three receivers. All three confirmed the update in both runs, taking 71.950 s with sequential distribution and 40.551 s with concurrent distribution. One receiver also resumed CSI capture after the update.

## Source code

| Function | Related files | Implementation |
|---|---|---|
| Measurement | [TX](firmware/tx/main/probe_tx.c), [RX](firmware/rx/main/csi_rx.c) | HT20, MCS0 LGI, 10 ms transmission period, CSI callback, gain correction |
| Binary format | [C serialization](firmware/rx/main/csi_packet.c), [Python decoder](cloud/csi_packet.py) | Custom binary format (332 bytes, little-endian, marker `PCSI`), imaginary/real order, 56 active subcarriers, CRC32 |
| Channel control | [Shared format](firmware/probe_wire.h), [ACK](firmware/rx/main/channel_ack.c), [TX control](firmware/tx/main/probe_tx.c) | Channel search (1-11), ACK validation, TX send and RX ACK completion semaphores |
| Provisioning and transfer | [Wi-Fi setup](firmware/rx/main/wifi_setup.c), [PC tool](tools/provision.py), [Upload task](firmware/rx/main/https_upload.c) | BLE Security 1 and PoP, reconnection from NVS, PSRAM/internal RAM batch queues, up to 3 upload attempts, loss counters |
| Cloud storage and state updates | [Collection API](cloud/ingest.py), [Status update](cloud/state_update.py) | Device authentication, length and CRC validation, duplicate storage prevention, Firebase transaction |
| WAN failure testing | [Lab guide](lab/csi-gateway/README_EN.md), [Retry logic](lab/csi-gateway/gateway.py), [Network setup](lab/csi-gateway/netlab.sh), [Measurements](lab/csi-gateway/wan_trial.py), [Replay](lab/csi-gateway/replay.py), [Hardware trial](lab/csi-gateway/hardware_trial.py), [Audit](lab/csi-gateway/audit.py), [Smoke test](lab/csi-gateway/smoke.py) | HTTPS/HTTP ingress, SQLite queue and retries, hardware-to-cloud recovery, OSPF backup-route failover |
| FAR-RC classification | [Preprocessing](far_rc/preprocess.py), [Reservoir](far_rc/reservoir.py), [Kernel](far_rc/kernel.py) | Four-branch phase/amplitude feature extraction, cross-receiver feature aggregation, kernel classification |

## Running the code

The PC tools and tests use Python 3.11 or later and a C11 compiler. Run the following commands from the repository root. Set the `CC` environment variable to select a different compiler.

```sh
python -m pip install numpy pyserial pandas
python -m unittest discover -s tests -v
```

The FAR-RC reservoir tests also require PyTorch.

Build `firmware/tx` and `firmware/rx` separately with ESP-IDF 5.4.3. Initialize a new project with `idf.py set-target esp32s3`. For an existing project, retain the target, configure the country and peer STA MAC address in `idf.py menuconfig`, then run `idf.py build`.

- UART: Enable `CSI_FIXED_CHANNEL` on the TX and `CSI_SERIAL_CAPTURE` on the RX, and set both devices to the same channel. UART0 (GPIO43/44), 921600 bps, 8N1. Close the serial monitor and replace PORT with the RX port.
- HTTPS: Disable both options and configure the RX PoP, device key, device ID and collection URL. The test board used 16 MB Flash and 8 MB Octal PSRAM (80 MHz). BLE setup requires the ESP-IDF Python environment and bleak.

```sh
python -m tools.read_csi --port PORT --baud 921600 --seconds 15 -o capture.bin
python -m tools.read_csi capture.bin
python -m pip install matplotlib
python -m tools.plot_csi capture.bin --corrected -o capture.png
```

`plot_csi.py` plots the amplitude and phase of each record. The gain baseline collection interval is excluded from corrected plots. Use `--title` to set the plot title.

Do not commit `capture.bin`, as it contains MAC addresses. `read_csi.py` stops if a capture file with the same name already exists.
