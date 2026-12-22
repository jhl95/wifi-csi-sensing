#include "ota_update.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "cJSON.h"
#include "driver/gpio.h"
#include "esp_app_desc.h"
#include "esp_app_format.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "csi_packet.h"
#include "https_upload.h"
#include "ota_outcome.h"
#include "rx_settings.h"
#include "wifi_setup.h"

#ifndef CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE
#error "Enable app rollback for the OTA firmware"
#endif

#define ATTEMPT_SCHEMA 1
#define OTA_TIMEOUT_MS 180000
#define POLL_MS 4000

typedef struct {
    uint32_t schema;
    uint32_t slot;
    uint32_t download_ms;
    uint8_t phase;
    char rollout_id[33];
    char target_version[32];
    char detail[49];
} attempt_t;

typedef struct {
    char data[256];
    size_t used;
    bool overflow;
} response_t;

static const char *TAG = "ota";
static nvs_handle_t journal;
static bool journal_ready;
static attempt_t attempt;

static bool pending_verify(void)
{
    esp_ota_img_states_t state;
    return esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
           state == ESP_OTA_IMG_PENDING_VERIFY;
}

static bool valid_id(const char *id)
{
    return strlen(id) == sizeof(attempt.rollout_id) - 1 &&
           strspn(id, "0123456789abcdef") == sizeof(attempt.rollout_id) - 1;
}

static bool valid_version(const char *value)
{
    size_t len = strlen(value);
    if (len < 5 || len >= sizeof(attempt.target_version) || strspn(value, "0123456789.") != len)
        return false;
    unsigned dots = 0;
    for (size_t i = 0; i < len; i++) {
        if (value[i] == '.') {
            if (i == 0 || i == len - 1 || value[i - 1] == '.')
                return false;
            dots++;
        }
    }
    return dots == 2;
}

static bool save_attempt(void)
{
    if (!journal_ready)
        return false;
    esp_err_t err = nvs_set_blob(journal, "attempt", &attempt, sizeof(attempt));
    if (err == ESP_OK)
        err = nvs_commit(journal);
    if (err != ESP_OK)
        ESP_LOGE(TAG, "Cannot write OTA journal: %s", esp_err_to_name(err));
    return err == ESP_OK;
}

void ota_init(void)
{
    const esp_app_desc_t *app = esp_app_get_description();
    const esp_partition_t *partition = esp_ota_get_running_partition();
    ESP_LOGI(TAG, "boot version=%s slot=%s", app->version, partition->label);
    if (nvs_open("ota_lab", NVS_READWRITE, &journal) != ESP_OK) {
        ESP_LOGE(TAG, "Cannot open OTA journal");
        return;
    }
    size_t length = sizeof(attempt);
    esp_err_t err = nvs_get_blob(journal, "attempt", &attempt, &length);
    if (err != ESP_ERR_NVS_NOT_FOUND &&
        (err != ESP_OK || length != sizeof(attempt) || attempt.schema != ATTEMPT_SCHEMA ||
         attempt.phase < DOWNLOADING || attempt.phase > FAILED ||
         attempt.rollout_id[sizeof(attempt.rollout_id) - 1] ||
         attempt.target_version[sizeof(attempt.target_version) - 1] ||
         attempt.detail[sizeof(attempt.detail) - 1] ||
         !valid_id(attempt.rollout_id) || !valid_version(attempt.target_version))) {
        ESP_LOGE(TAG, "Invalid OTA journal");
        nvs_close(journal);
        memset(&attempt, 0, sizeof(attempt));
        return;
    }
    journal_ready = true;
    if (attempt.phase == STAGED && partition->address == attempt.slot && pending_verify()) {
        attempt.phase = BOOTING;
        if (!save_attempt())
            journal_ready = false;
    }
}

static bool encoder_ready(void)
{
    csi_sample_t probe = {.rx_sequence = 1};
    uint8_t record[CSI_PACKET_SIZE];
    static const uint8_t crc[] = {0xe8, 0x6b, 0x2c, 0xf5};
    encode_packet(&probe, record);
    return !memcmp(record, "PCSI", 4) && record[4] == 4 && record[8] == 1 &&
           !memcmp(record + CSI_PACKET_SIZE - sizeof(crc), crc, sizeof(crc));
}

static const char *diagnose(bool capture_ready, unsigned (*valid_samples)(void))
{
    if (!journal_ready || attempt.phase != BOOTING)
        return "journal_unavailable";
    if (!capture_ready || !encoder_ready())
        return "local_capture_init";

    int pin = rx_settings()->test_fail_gpio;
    if (pin != UINT8_MAX) {
        if (!GPIO_IS_VALID_GPIO(pin) || gpio_set_direction(pin, GPIO_MODE_INPUT) != ESP_OK ||
            gpio_set_pull_mode(pin, GPIO_PULLUP_ONLY) != ESP_OK)
            return "test_pin_config";
        if (gpio_get_level(pin) == 0)
            return "test_pin";
    }

    if (rx_settings()->require_csi) {
        if (!valid_samples)
            return "no_encoded_csi";
        for (unsigned i = 0; i < 100 && valid_samples() == 0; i++)
            vTaskDelay(pdMS_TO_TICKS(100));
        if (valid_samples() == 0)
            return "no_encoded_csi";
    }
    return NULL;
}

void ota_validate_boot(bool capture_ready, unsigned (*valid_samples)(void))
{
    if (!pending_verify())
        return;

    const char *reason = diagnose(capture_ready, valid_samples);
    if (!reason) {
        esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
        if (err == ESP_OK) {
            ESP_LOGI(TAG, "version=%s confirmed, csi=%u",
                     esp_app_get_description()->version, valid_samples ? valid_samples() : 0);
            return;
        }
        ESP_LOGE(TAG, "Cannot confirm app: %s", esp_err_to_name(err));
        reason = "confirm_failed";
    }
    if (attempt.phase != 0) {
        attempt.phase = REJECTED;
        snprintf(attempt.detail, sizeof(attempt.detail), "%s", reason);
        save_attempt();
    }
    ESP_LOGW(TAG, "Reject pending app: %s", reason);
    esp_err_t err = esp_ota_mark_app_invalid_rollback_and_reboot();
    ESP_LOGE(TAG, "Rollback call returned %s; restarting", esp_err_to_name(err));
    esp_restart();
}

static esp_err_t auth_headers(esp_http_client_handle_t client)
{
    esp_err_t err = esp_http_client_set_header(client, "X-Device-Id", rx_settings()->device_id);
    if (err == ESP_OK)
        err = esp_http_client_set_header(client, "X-OTA-Key", rx_settings()->ota_key);
    return err;
}

static esp_http_client_config_t http_config(const char *url)
{
    esp_http_client_config_t config = {
        .url = url,
        .timeout_ms = 6000,
        .disable_auto_redirect = true,
    };
#ifdef CSI_OTA_LOCAL_CA
    extern const char ota_ca_pem[] asm("_binary_ota_ca_pem_start");
    config.cert_pem = ota_ca_pem;
#else
    config.crt_bundle_attach = esp_crt_bundle_attach;
#endif
    return config;
}

static esp_err_t buffer_response(esp_http_client_event_t *event)
{
    response_t *response = event->user_data;
    if (event->event_id == HTTP_EVENT_ON_DATA) {
        if ((size_t)event->data_len >= sizeof(response->data) - response->used) {
            response->overflow = true;
            return ESP_ERR_NO_MEM;
        }
        memcpy(response->data + response->used, event->data, event->data_len);
        response->used += event->data_len;
    }
    return ESP_OK;
}

static cJSON *post_status(const char *path, const cJSON *payload)
{
    char url[256];
    snprintf(url, sizeof(url), "%s%s", rx_settings()->ota_origin, path);
    response_t response = {0};
    esp_http_client_config_t config = http_config(url);
    config.method = HTTP_METHOD_POST;
    config.event_handler = buffer_response;
    config.user_data = &response;
    char *body = cJSON_PrintUnformatted(payload);
    if (!body)
        return NULL;
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        cJSON_free(body);
        return NULL;
    }

    esp_err_t err = auth_headers(client);
    if (err == ESP_OK)
        err = esp_http_client_set_header(client, "Content-Type", "application/json");
    if (err == ESP_OK)
        err = esp_http_client_set_post_field(client, body, strlen(body));
    if (err == ESP_OK)
        err = esp_http_client_perform(client);
    int status = esp_http_client_get_status_code(client);
    esp_http_client_cleanup(client);
    cJSON_free(body);
    if (err != ESP_OK || status != 200 || response.overflow) {
        ESP_LOGW(TAG, "%s failed: %s HTTP %d", path, esp_err_to_name(err), status);
        return NULL;
    }
    return cJSON_ParseWithLength(response.data, response.used);
}

static cJSON *status_body(void)
{
    cJSON *body = cJSON_CreateObject();
    if (!body || !cJSON_AddStringToObject(body, "boot_id", upload_boot_id()) ||
        !cJSON_AddStringToObject(body, "version", esp_app_get_description()->version)) {
        cJSON_Delete(body);
        return NULL;
    }
    return body;
}

static bool report_attempt(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state;
    const char *outcome = "interrupted";
    const char *detail = "reset_before_verification";
    bool target_running = attempt.slot == running->address &&
                          !strcmp(attempt.target_version, esp_app_get_description()->version);
    bool target_valid = esp_ota_get_state_partition(running, &state) == ESP_OK &&
                        state == ESP_OTA_IMG_VALID;
    switch (ota_outcome(attempt.phase, target_running, target_valid)) {
    case CONFIRMED:
        outcome = "confirmed";
        detail = "local_diagnostics_passed";
        break;
    case ROLLED_BACK:
        outcome = "rolled_back";
        detail = attempt.detail[0] ? attempt.detail : "reset_during_diagnostics";
        break;
    case DOWNLOAD_FAILED:
        outcome = "download_failed";
        detail = attempt.detail[0] ? attempt.detail : "download_failed";
        break;
    case INTERRUPTED:
        break;
    }

    cJSON *body = status_body();
    if (!body || !cJSON_AddStringToObject(body, "rollout_id", attempt.rollout_id) ||
        !cJSON_AddStringToObject(body, "outcome", outcome) ||
        !cJSON_AddStringToObject(body, "detail", detail) ||
        !cJSON_AddNumberToObject(body, "download_ms", attempt.download_ms)) {
        cJSON_Delete(body);
        return false;
    }
    cJSON *reply = post_status("/ota/v1/result", body);
    cJSON_Delete(body);
    bool accepted = cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(reply, "accepted"));
    cJSON_Delete(reply);
    if (!accepted)
        return false;

    esp_err_t err = nvs_erase_key(journal, "attempt");
    if (err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND)
        err = nvs_commit(journal);
    if (err != ESP_OK)
        return false;
    ESP_LOGI(TAG, "reported rollout=%s outcome=%s", attempt.rollout_id, outcome);
    memset(&attempt, 0, sizeof(attempt));
    return true;
}

static esp_err_t write_image(esp_http_client_handle_t client, const esp_partition_t *partition,
                            int64_t length, int64_t start, const char **detail)
{
    const size_t prefix_size = sizeof(esp_image_header_t) + sizeof(esp_image_segment_header_t);
    uint8_t prefix[sizeof(esp_image_header_t) + sizeof(esp_image_segment_header_t) +
                   sizeof(esp_app_desc_t)];
    *detail = "image_metadata";
    if (length < (int64_t)sizeof(prefix) || length > partition->size ||
        esp_http_client_read_response(client, (char *)prefix, sizeof(prefix)) != (int)sizeof(prefix))
        return ESP_ERR_INVALID_SIZE;
    esp_app_desc_t image;
    memcpy(&image, prefix + prefix_size, sizeof(image));
    if (prefix[0] != ESP_IMAGE_HEADER_MAGIC || image.magic_word != ESP_APP_DESC_MAGIC_WORD ||
        memchr(image.version, '\0', sizeof(image.version)) == NULL ||
        memchr(image.project_name, '\0', sizeof(image.project_name)) == NULL ||
        strcmp(image.version, attempt.target_version) ||
        strcmp(image.project_name, esp_app_get_description()->project_name))
        return ESP_ERR_INVALID_VERSION;

    *detail = "image_transfer";
    const size_t buffer_size = 4096;
    uint8_t *buffer = malloc(buffer_size);
    if (!buffer)
        return ESP_ERR_NO_MEM;
    esp_ota_handle_t handle;
    esp_err_t err = esp_ota_begin(partition, OTA_WITH_SEQUENTIAL_WRITES, &handle);
    if (err != ESP_OK) {
        free(buffer);
        return err;
    }
    err = esp_ota_write(handle, prefix, sizeof(prefix));
    size_t left = (size_t)length - sizeof(prefix);
    while (err == ESP_OK && left != 0) {
        if (esp_timer_get_time() - start >= (int64_t)OTA_TIMEOUT_MS * 1000) {
            err = ESP_ERR_TIMEOUT;
            break;
        }
        int read = esp_http_client_read(client, (char *)buffer, left < buffer_size ? left : buffer_size);
        if (read <= 0) {
            err = ESP_FAIL;
            break;
        }
        err = esp_ota_write(handle, buffer, (size_t)read);
        left -= (size_t)read;
    }
    free(buffer);
    if (err != ESP_OK || !esp_http_client_is_complete_data_received(client)) {
        esp_ota_abort(handle);
        return err != ESP_OK ? err : ESP_ERR_INVALID_SIZE;
    }
    *detail = "image_validate";
    return esp_ota_end(handle);
}

static esp_err_t download(const esp_partition_t *partition, int64_t start, const char **detail)
{
    char url[256];
    snprintf(url, sizeof(url), "%s/ota/v1/image/%s", rx_settings()->ota_origin, attempt.rollout_id);
    esp_http_client_config_t http = http_config(url);
    *detail = "image_connect";
    esp_http_client_handle_t client = esp_http_client_init(&http);
    if (!client)
        return ESP_ERR_NO_MEM;

    esp_err_t err = auth_headers(client);
    if (err == ESP_OK)
        err = esp_http_client_open(client, 0);
    if (err == ESP_OK) {
        int64_t length = esp_http_client_fetch_headers(client);
        if (esp_http_client_get_status_code(client) != 200 || length <= 0) {
            *detail = "image_headers";
            err = ESP_FAIL;
        } else {
            err = write_image(client, partition, length, start, detail);
        }
    }
    esp_http_client_cleanup(client);
    if (err != ESP_OK)
        return err;

    *detail = "stage_journal";
    attempt.phase = STAGED;
    attempt.download_ms = (uint32_t)((esp_timer_get_time() - start) / 1000);
    if (!save_attempt())
        return ESP_FAIL;
    *detail = "select_boot_slot";
    return esp_ota_set_boot_partition(partition);
}

static void apply_offer(const char *rollout, const char *version)
{
    const esp_partition_t *candidate = esp_ota_get_next_update_partition(NULL);
    if (!candidate) {
        ESP_LOGE(TAG, "No OTA slot available");
        return;
    }
    attempt = (attempt_t){.schema = ATTEMPT_SCHEMA, .slot = candidate->address, .phase = DOWNLOADING};
    snprintf(attempt.rollout_id, sizeof(attempt.rollout_id), "%s", rollout);
    snprintf(attempt.target_version, sizeof(attempt.target_version), "%s", version);
    if (!save_attempt()) {
        memset(&attempt, 0, sizeof(attempt));
        return;
    }
    ESP_LOGI(TAG, "download rollout=%s version=%s slot=%s", rollout, version, candidate->label);
    int64_t start = esp_timer_get_time();
    const char *detail;
    esp_err_t err = download(candidate, start, &detail);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "staged version=%s download_ms=%" PRIu32, version, attempt.download_ms);
        esp_restart();
    }
    attempt.phase = FAILED;
    attempt.download_ms = (uint32_t)((esp_timer_get_time() - start) / 1000);
    snprintf(attempt.detail, sizeof(attempt.detail), "%s", detail);
    save_attempt();
    ESP_LOGW(TAG, "download failed at %s: %s, ms=%" PRIu32, detail, esp_err_to_name(err),
             attempt.download_ms);
}

static void ota_worker(void *arg)
{
    (void)arg;
    for (;;) {
        if (wifi_wait_for_ip(POLL_MS) && time(NULL) > (time_t)1700000000 &&
            (attempt.phase == 0 || report_attempt())) {
            cJSON *body = status_body();
            cJSON *offer = body ? post_status("/ota/v1/check", body) : NULL;
            cJSON_Delete(body);
            const char *id = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(offer, "rollout_id"));
            const char *version = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(offer, "version"));
            if (id && version && valid_id(id) && valid_version(version) &&
                strcmp(version, esp_app_get_description()->version))
                apply_offer(id, version);
            cJSON_Delete(offer);
        }
        vTaskDelay(pdMS_TO_TICKS(POLL_MS));
    }
}

void ota_start(void)
{
    if (!journal_ready || pending_verify()) {
        ESP_LOGE(TAG, "OTA worker disabled until a verified boot with a usable journal");
        return;
    }
    ESP_LOGI(TAG, "device=%s boot_id=%s", rx_settings()->device_id, upload_boot_id());
    if (xTaskCreate(ota_worker, "csi_ota", 8192, NULL, 3, NULL) != pdPASS)
        ESP_LOGE(TAG, "Cannot start OTA task");
}
