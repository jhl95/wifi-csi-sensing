#include "rx_settings.h"
#include <string.h>
#include "esp_log.h"
#include "nvs.h"
#include "nvs_flash.h"

static const char *TAG = "rx_settings";
static rx_settings_t settings;

static bool read_text(nvs_handle_t handle, const char *key, char *value, size_t size)
{
    esp_err_t err = nvs_get_str(handle, key, value, &size);
    if (err == ESP_ERR_NVS_NOT_FOUND)
        return true;
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot read %s: %s", key, esp_err_to_name(err));
        return false;
    }
    return true;
}

static bool printable(const char *value, size_t min)
{
    if (strlen(value) < min)
        return false;
    for (const char *c = value; *c; c++)
        if (*c < '!' || *c > '~')
            return false;
    return true;
}

bool rx_settings_load(void)
{
    nvs_handle_t handle;
    esp_err_t err = nvs_flash_init_partition("device_cfg");
    if (err == ESP_OK)
        err = nvs_open_from_partition("device_cfg", "receiver", NVS_READONLY, &handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Load the device_cfg partition over USB first: %s", esp_err_to_name(err));
        return false;
    }

    bool ok = read_text(handle, "device_id", settings.device_id, sizeof(settings.device_id)) &&
              read_text(handle, "tx_mac", settings.tx_mac, sizeof(settings.tx_mac)) &&
              read_text(handle, "pop", settings.pop, sizeof(settings.pop)) &&
              read_text(handle, "ota_origin", settings.ota_origin, sizeof(settings.ota_origin)) &&
              read_text(handle, "ota_key", settings.ota_key, sizeof(settings.ota_key)) &&
              read_text(handle, "ingest_url", settings.ingest_url, sizeof(settings.ingest_url)) &&
              read_text(handle, "ingest_key", settings.ingest_key, sizeof(settings.ingest_key));
    uint8_t required = 0;
    settings.test_fail_gpio = UINT8_MAX;
    if (nvs_get_u8(handle, "require_csi", &required) == ESP_OK)
        settings.require_csi = required != 0;
    nvs_get_u8(handle, "test_fail_gpio", &settings.test_fail_gpio);
    nvs_close(handle);

    const char *host = settings.ota_origin + 8;
    if (!ok || strlen(settings.device_id) < 3 || strlen(settings.tx_mac) != 17 ||
        strspn(settings.device_id, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
            != strlen(settings.device_id) ||
        !printable(settings.pop, 8) || !printable(settings.ota_key, 24) ||
        !printable(settings.ota_origin, 9) || strncmp(settings.ota_origin, "https://", 8) ||
        strpbrk(host, "/?#@") ||
        (settings.ingest_url[0] &&
         (strncmp(settings.ingest_url, "https://", 8) || !printable(settings.ingest_key, 24) ||
          !strcmp(settings.ota_key, settings.ingest_key)))) {
        ESP_LOGE(TAG, "Invalid device settings; check the device_cfg profile");
        return false;
    }
    return true;
}

const rx_settings_t *rx_settings(void)
{
    return &settings;
}
