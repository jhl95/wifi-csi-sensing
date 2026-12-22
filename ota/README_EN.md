# Wi-Fi OTA for ESP32-S3 receivers

This extends the [Wi-Fi CSI sensing project](../README_EN.md) so the receivers can be updated over Wi-Fi. Three ESP32-S3 receivers downloaded the same firmware over HTTPS. The server recorded whether each receiver booted the new version and passed its local checks.

[日本語](README.md) | [Reproduction guide (Japanese)](docs/reproduce.md) | [Troubleshooting (Japanese)](docs/troubleshooting.md)

Before the rollout, `release` stores the firmware image in SQLite and `deploy` registers the receivers and rollout mode. The sequence below shows a successful update on one receiver.

```mermaid
sequenceDiagram
    participant RX as ESP32-S3 receiver
    participant OTA as OTA server
    participant DB as SQLite

    RX->>OTA: Check for an update
    OTA->>DB: Update device status and look up assignment
    DB-->>OTA: Target version and rollout state
    OTA->>DB: Mark the eligible receiver as offered
    OTA-->>RX: Rollout ID and target version

    RX->>OTA: Request the firmware image
    OTA->>DB: Check assignment, read image and log transfer start
    DB-->>OTA: Stored firmware image
    OTA-->>RX: Stream the image over HTTPS
    Note over RX: Write to the inactive OTA slot as data arrives
    OTA->>DB: Record transfer end time and bytes sent
    Note over RX: After receiving the image, validate it, select the boot slot and reboot
    Note over RX: Run first-boot checks and confirm the new version

    RX->>OTA: Report the running version and update result
    OTA->>DB: Look up rollout state and versions
    DB-->>OTA: Rollout state and assigned versions
    OTA->>DB: Validate the report and save the outcome and running version
    OTA-->>RX: HTTP 200 (accepted=true)
```

Each receiver checks for updates over Wi-Fi and writes the image to an inactive OTA slot. On first boot, it checks CSI initialization and the PCSI encoder. RX1 also has to encode a CSI record from an actual TX probe before accepting the new version. Each receiver reports its result once it has an IP address and a valid clock. The server records the device ID, running version, update result and report time. Per-device settings and authentication keys stay in NVS, so all three receivers use the same image.

## Hardware results

Both runs used the same three receivers, access point and server. Each receiver started at `1.0.0` and downloaded the same `1.1.0` image (1,273,040 B). All three receivers reported `confirmed` in both runs.

| Metric | Sequential | Concurrent |
|---|---:|---:|
| Time to confirm all three receivers | 71.950 s | 40.551 s |
| Peak simultaneous transfers | 1 | 3 |
| RX1 download | 19.234 s | 19.768 s |
| RX2 download | 11.771 s | 23.182 s |
| RX3 download | 12.669 s | 24.772 s |

Total time runs from rollout registration until the server receives the last confirmation. The receiver-side download times include writing to flash and validating the image. In this one run per mode, every receiver took longer to download in the concurrent run. The last confirmation arrived 31.399 s (43.6%) sooner.

In the earlier single-receiver run, RX1 booted `1.1.0` from `ota_0` and confirmed it after encoding 12 CSI records. Capture continued at about 100 Hz with zero queue drops in the observed 7,874-record window. The wire format remains PCSI v4 (332 B).

## Source

| Directory | Contents |
|---|---|
| [firmware/rx](firmware/rx) | ESP-IDF 5.4.3 receiver, including OTA, first-boot checks and CSI capture |
| [server](server) | HTTPS distribution, per-device authentication, rollout ordering and SQLite state |
| [tools](tools) | Lab CA and per-device NVS image generation |
| [tests](tests) | Host tests for HTTPS distribution and boot outcome handling |

Hardware runs covered a single-receiver update, three-receiver sequential and concurrent updates and RX1 capture resumption. Transfer interruption, canary gating and rollback outcome handling were exercised in host tests.
