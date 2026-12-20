# Troubleshooting

Test records from one ESP32-S3 TX and one RX, ESP-IDF 5.4.3, and a separate GCP test project. [日本語](troubleshooting.md)

## Record loss during HTTPS upload

In the first HTTPS test, by about 24.7 seconds after boot, the RX had received 1,694 records, uploaded 786 and recorded a loss of 549. The receive queue had no drops, so counters were added to [https_upload.c](../firmware/rx/main/https_upload.c) to distinguish slot exhaustion (`lost_no_slot`), a full upload queue (`lost_ready_full`) and transmission failure (`lost_send_failed`). In the next test, all 2,322 losses were attributed to slot exhaustion.

| Change | Upload throughput in measurement interval | Final cumulative received | Final cumulative uploaded | Losses from slot exhaustion | Free slots |
|---|---:|---:|---:|---:|---:|
| Loss counters | 55.4 records/s | 6,576 | 3,734 | 2,322 | 0 |
| Timing from first record in batch | 91.3 records/s | 6,654 | 5,897 | 22 | 0 |
| HTTPS client reuse | 99.9 records/s | 7,617 | 7,498 | 0 | 6 |

Each test was run separately after rebooting the RX. Throughput was calculated from upload increases over the measurement intervals (2,785 records/50.237 s, 5,497 records/60.212 s, 6,998 records/70.065 s). The receive rate was around 100 records/s.

Examining 883 GCS objects showed 49,939 records, an average of 56.6 records per batch, and 861 batches containing fewer than 100 records. The one-second timer ran independently of the first record in a new batch, which could produce small batches.

1. Changed the [collection task](../firmware/rx/main/csi_rx.c) and uploader to measure up to one second from the arrival of the first record. A batch is completed earlier when it reaches 100 records or after 200 ms without a new record. Throughput improved, but no slots were free at the end of that test.
2. Reused the HTTP client handle after successful uploads and released it after failures. TLS certificate validation was retained. After the change, the certificate validation log appeared once, and the recorded processing time of the previous batch was 235-268 ms.

In the final test (84.6 seconds after boot), both receive-queue drops and recorded upload losses were zero.

## Batch retries during DNS failure

After confirming the 8 MB PSRAM memory test and allocation of eight slots, a nonexistent domain was configured as the collection URL. Batch 0 failed at 9,582, 10,107 and 11,132 ms. Retry delays were configured to 500 ms and 1,000 ms; `status=0` indicates that no HTTP response was received.

| Received | Receive-queue drops | Queue depth | Uploaded | Upload losses | Upload disabled |
|---:|---:|---:|---:|---:|---:|
| 6,558 | 0 | 0 | 0 | 6,174 | 0 |

Reception continued. After three unsuccessful attempts including the first, the uploader discarded the batch, returned the slot to the free queue and processed the next batch. The 6,174 upload losses are the sum of the upload loss counters.

## Duplicate and backward TX sequence numbers

A five-minute [UART capture](../tools/read_csi.py) produced 30,004 records (100.003 Hz). RX sequence gaps and backward steps, receive-queue drops, UART errors and rejected records were all zero.

All 45 duplicate TX sequence numbers had matching TX ticks and Wi-Fi sequence numbers. The send semaphore limits the application to one pending send request. The matching tick and sequence values point to retransmission at the wireless layer. There were 29,959 unique TX sequence numbers, 34 missing numbers and no backward steps.

The original metric `tx_non_forward` counted both duplicates and backward steps. The difference between valid TX records was then calculated with 32-bit wraparound taken into account, counting duplicates (`tx_repeated`) and backward steps (`tx_backward`) separately. The `tx_same_tick_and_wifi_seq` metric counts duplicates with matching TX ticks and Wi-Fi sequence numbers.

## BLE provisioning and ESP-IDF target setup

The initial all-in-one run of the [Windows BLE tool](../tools/provision.py) failed. The same SDK functions were executed individually in the order BLE scan → GATT connection → Security 1 authentication → send and apply Wi-Fi configuration → check connection, and the device connected successfully. Rebooting the RX also confirmed automatic connection using the settings stored in NVS.

During a separate flash operation, the shell's `IDF_TARGET` was set to esp32, conflicting with the existing esp32s3 configuration. Setting `$env:IDF_TARGET = "esp32s3"` in PowerShell allowed flashing while retaining the existing configuration. [ESP-IDF target configuration](https://docs.espressif.com/projects/esp-idf/en/v5.4.3/esp32s3/api-guides/tools/idf-py.html)

## Cloud Run /healthz 404

A `GET /healthz` request returned an HTML 404 at both default URLs and a tagged URL. A comparison Cloud Run service returned 200, while a POST without headers to the collection path returned the application's JSON 400. The investigation therefore focused on the particular path rather than the deployment as a whole.

Based on the reserved-path issue described in the [Cloud Run documentation](https://cloud.google.com/run/docs/known-issues), the external health check was changed to `/health`. The [collection server](../cloud/ingest.py) handles both paths.

| External request | Result |
|---|---|
| GET /health | 200 JSON |
| GET /healthz | 404 HTML |
| POST /ingest/v1/csi, invalid key | 401 JSON |
| Same POST, valid key and empty body | 400 JSON |

Afterwards, a GCS object uploaded by the physical RX was downloaded. The [shared decoder](../cloud/csi_packet.py) verified the 100 records and CRC32 in 33,200 bytes.

## Firebase and Eventarc setup

- The Firebase add request returned 403 with a missing quota project message. Specifying the test project ID in the `x-goog-user-project` header allowed Firebase to be added.
- A role assignment failed because the Cloud Storage managed service account did not exist. The account was prepared using `gcloud storage service-agent` and granted Pub/Sub publisher permissions.
- Eventarc's bucket permission check returned a `storage.buckets.get` error. After checking the managed service agent role, trigger creation succeeded on retry.
- Eventarc trigger inspection returned `eventFilters` as a list rather than a dict, so the configuration validation parser was corrected. Trigger activation and the update of batch 1060 in Firebase were then verified.

## Additional verification

**Gain correction:** In a short capture, 1,353 of 1,453 records had valid correction values. [apply_gain](../firmware/rx/main/csi_rx.c) first collects 100 baseline samples. All 30,004 records in a separate five-minute capture had valid correction values after the baseline was established.

**Duplicate storage:** The [storage API](../cloud/ingest.py) constructs the object name from the device ID, boot ID and batch number. Resending an identical batch returned HTTP 200 with `new=false`; sending different CRC-valid data under the same ID returned HTTP 409. The original object's generation was unchanged.

**Event ordering:** Three CloudEvents constructed from actual object metadata were delivered directly to the [status update service](../cloud/state_update.py): a duplicate of the current object, an older batch from the same boot, and an older object from a previous boot. All returned 200, while the Firebase batch number remained at 2,047 before and after replay. Rebooting the RX updated the state to batch 22 under a new boot ID. For the same boot, the service also compares batch sequence numbers; for a new boot, it uses the object creation time.

The hardware run used eight PSRAM slots. The [uploader](../firmware/rx/main/https_upload.c) falls back to two internal RAM slots on allocation failure. Pending batches are kept in RAM and are lost on power-off.
