#include "https_upload.h"
#include "wifi_setup.h"
#include "rx_settings.h"
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_random.h"

#define BATCH_COUNT 100
#define BATCH_MAX_AGE pdMS_TO_TICKS(1000)
static const char *TAG = "https_upload";
typedef struct {
    uint32_t sequence;
    unsigned count;
    uint8_t data[BATCH_COUNT * CSI_PACKET_SIZE];
} batch_t;

static batch_t *pool;
static QueueHandle_t available, ready;
static batch_t *active;
static TickType_t active_started;
static uint32_t next_sequence;
static char boot_id[33];
static bool enabled;
static atomic_uint sent_records, disabled_records;
static atomic_uint lost_no_slot, lost_ready_full, lost_send_failed;
static atomic_uint last_batch_ms;

static bool valid_settings(void)
{
    const char *id = rx_settings()->device_id;
    const char *key = rx_settings()->ingest_key;
    return strncmp(rx_settings()->ingest_url, "https://", 8) == 0 && strlen(key) >= 24 &&
           !strpbrk(key, "\r\n") && strlen(id) >= 3 && strlen(id) <= 64 &&
           strspn(id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-") ==
               strlen(id);
}

static int upload_batch(esp_http_client_handle_t *client, const batch_t *batch)
{
    esp_http_client_config_t cfg = {
        .url = rx_settings()->ingest_url,
        .method = HTTP_METHOD_POST,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = 12000,
        .disable_auto_redirect = true,
    };
    if (!*client)
        *client = esp_http_client_init(&cfg);
    esp_http_client_handle_t http = *client;
    if (!http)
        return 0;

    char seq[16], count[16];
    snprintf(seq, sizeof(seq), "%" PRIu32, batch->sequence);
    snprintf(count, sizeof(count), "%u", batch->count);

    int status = 0;
    if (esp_http_client_set_header(http, "Content-Type", "application/octet-stream") == ESP_OK &&
        esp_http_client_set_header(http, "X-Device-Id", rx_settings()->device_id) == ESP_OK &&
        esp_http_client_set_header(http, "X-Device-Key", rx_settings()->ingest_key) == ESP_OK &&
        esp_http_client_set_header(http, "X-Boot-Id", boot_id) == ESP_OK &&
        esp_http_client_set_header(http, "X-Batch-Sequence", seq) == ESP_OK &&
        esp_http_client_set_header(http, "X-Record-Count", count) == ESP_OK &&
        esp_http_client_set_post_field(http, (const char *)batch->data,
                                       batch->count * CSI_PACKET_SIZE) == ESP_OK &&
        esp_http_client_perform(http) == ESP_OK)
        status = esp_http_client_get_status_code(http);

    if (status < 200 || status >= 300) {
        esp_http_client_cleanup(http);
        *client = NULL;
    }
    return status;
}

static void uploader(void *arg)
{
    (void)arg;
    esp_http_client_handle_t client = NULL;

    for (;;) {
        batch_t *batch;
        xQueueReceive(ready, &batch, portMAX_DELAY);
        TickType_t start_tick = xTaskGetTickCount();
        bool delivered = false;

        for (unsigned attempt = 0; attempt < 3; attempt++) {
            if (wifi_wait_for_ip(3000) && time(NULL) > (time_t)1700000000) {
                int status = upload_batch(&client, batch);
                if (status < 200 || status >= 300)
                    ESP_LOGW(TAG, "batch=%" PRIu32 " attempt=%u status=%d", batch->sequence,
                             attempt + 1, status);
                if (status >= 200 && status < 300) {
                    delivered = true;
                    break;
                }
                if (status >= 400 && status < 500 && status != 408 && status != 429)
                    break;
            }
            if (attempt < 2)
                vTaskDelay(pdMS_TO_TICKS(500u << attempt));
        }

        unsigned previous = atomic_fetch_add(delivered ? &sent_records : &lost_send_failed,
                                             batch->count);
        if (delivered && previous == 0)
            ESP_LOGI(TAG, "first ingest acceptance batch=%" PRIu32, batch->sequence);
        TickType_t elapsed = xTaskGetTickCount() - start_tick;
        atomic_store(&last_batch_ms, (unsigned)(elapsed * portTICK_PERIOD_MS));
        xQueueSend(available, &batch, portMAX_DELAY);
    }
}

bool upload_start(void)
{
    for (unsigned i = 0; i < 4; i++)
        snprintf(boot_id + i * 8, 9, "%08" PRIx32, esp_random());

    enabled = valid_settings();
    if (!enabled) {
        ESP_LOGW(TAG, "Upload disabled; capture counters only");
        return true;
    }
    unsigned slots = 8;
    pool = heap_caps_calloc(slots, sizeof(batch_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!pool) {
        slots = 2;
        pool = heap_caps_calloc(slots, sizeof(batch_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    if (!pool)
        return false;
    ESP_LOGI(TAG, "batch pool: %u slots (%s)", slots, slots == 8 ? "PSRAM" : "internal RAM");

    available = xQueueCreate(slots, sizeof(batch_t *));
    ready = xQueueCreate(slots, sizeof(batch_t *));
    if (!available || !ready)
        goto fail;
    for (unsigned i = 0; i < slots; i++) {
        batch_t *slot = &pool[i];
        xQueueSend(available, &slot, 0);
    }

    if (xTaskCreate(uploader, "https_upload", 8192, NULL, 4, NULL) == pdPASS)
        return true;

fail:
    if (available)
        vQueueDelete(available);
    if (ready)
        vQueueDelete(ready);
    heap_caps_free(pool);
    return false;
}

const char *upload_boot_id(void)
{
    return boot_id;
}

void upload_flush(void)
{
    if (!active)
        return;
    if (!xQueueSend(ready, &active, 0)) {
        atomic_fetch_add(&lost_ready_full, active->count);
        xQueueSend(available, &active, 0);
    }
    active = NULL;
}

TickType_t upload_wait_ticks(TickType_t idle_ticks)
{
    if (!active)
        return idle_ticks;
    TickType_t age = xTaskGetTickCount() - active_started;
    if (age >= BATCH_MAX_AGE)
        return 0;
    TickType_t remaining = BATCH_MAX_AGE - age;
    return remaining < idle_ticks ? remaining : idle_ticks;
}

bool upload_append(const uint8_t record[CSI_PACKET_SIZE])
{
    if (!enabled) {
        atomic_fetch_add(&disabled_records, 1);
        return false;
    }
    if (active && xTaskGetTickCount() - active_started >= BATCH_MAX_AGE)
        upload_flush();
    if (!active) {
        if (!xQueueReceive(available, &active, 0)) {
            atomic_fetch_add(&lost_no_slot, 1);
            return false;
        }
        active->count = 0;
        active->sequence = next_sequence++;
        active_started = xTaskGetTickCount();
    }
    memcpy(active->data + active->count * CSI_PACKET_SIZE, record, CSI_PACKET_SIZE);
    if (++active->count == BATCH_COUNT)
        upload_flush();
    return true;
}

void upload_stats(void)
{
    unsigned no_slot = atomic_load(&lost_no_slot);
    unsigned ready_full = atomic_load(&lost_ready_full);
    unsigned send_failed = atomic_load(&lost_send_failed);
    ESP_LOGI(TAG, "uploaded=%u lost=%u disabled=%u", atomic_load(&sent_records),
             no_slot + ready_full + send_failed, atomic_load(&disabled_records));
    if (available && ready) {
        ESP_LOGI(TAG,
                 "lost_no_slot=%u lost_ready_full=%u lost_send_failed=%u "
                 "free_slots=%u ready_batches=%u last_batch_ms=%u",
                 no_slot, ready_full, send_failed, (unsigned)uxQueueMessagesWaiting(available),
                 (unsigned)uxQueueMessagesWaiting(ready), atomic_load(&last_batch_ms));
    }
}
