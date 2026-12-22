#include "wifi_setup.h"
#include "rx_settings.h"
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_wifi.h"
#include "wifi_provisioning/manager.h"
#include "wifi_provisioning/scheme_ble.h"

static EventGroupHandle_t events;
static atomic_bool provisioning;
static bool sntp_ready, sntp_started;
static const char *TAG = "wifi_setup";

static void handle_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        xEventGroupSetBits(events, BIT0);
        ESP_LOGI(TAG, "Wi-Fi IP ready");
        if (sntp_ready && !sntp_started)
            sntp_started = esp_netif_sntp_start() == ESP_OK;
    } else if (base == WIFI_EVENT &&
               (id == WIFI_EVENT_STA_DISCONNECTED || id == WIFI_EVENT_STA_STOP)) {
        xEventGroupClearBits(events, BIT0);
        if (id == WIFI_EVENT_STA_DISCONNECTED && data)
            ESP_LOGW(TAG, "Wi-Fi disconnected, reason=%u",
                     (unsigned)((wifi_event_sta_disconnected_t *)data)->reason);
        if (id == WIFI_EVENT_STA_DISCONNECTED && !atomic_load(&provisioning))
            esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START && !atomic_load(&provisioning)) {
        esp_wifi_connect();
    } else if (base == WIFI_PROV_EVENT && id == WIFI_PROV_CRED_FAIL) {
        wifi_prov_mgr_reset_sm_state_on_failure();
    }
}

bool wifi_wait_for_ip(unsigned timeout_ms)
{
    return (xEventGroupWaitBits(events, BIT0, pdFALSE, pdTRUE, pdMS_TO_TICKS(timeout_ms)) & BIT0) !=
           0;
}

bool wifi_start(void)
{
    const char *pop = rx_settings()->pop;
    size_t len = strlen(pop);
    bool valid = len >= 8 && len <= 64;
    for (size_t i = 0; i < len; i++)
        if (pop[i] < '!' || pop[i] > '~')
            valid = false;

    events = xEventGroupCreate();
    if (!events)
        return false;
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    if (!esp_netif_create_default_wifi_sta())
        return false;

    esp_sntp_config_t ntp = ESP_NETIF_SNTP_DEFAULT_CONFIG(CONFIG_CSI_NTP_SERVER);
    ntp.start = false;
    sntp_ready = esp_netif_sntp_init(&ntp) == ESP_OK;
    if (!sntp_ready)
        ESP_LOGW(TAG, "SNTP init failed; HTTPS requires a valid clock");

    wifi_init_config_t wifi = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&wifi));
    ESP_ERROR_CHECK(esp_wifi_set_country_code(CONFIG_CSI_COUNTRY, false));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20));

    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, handle_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, handle_event, NULL));
    ESP_ERROR_CHECK(
        esp_event_handler_register(WIFI_PROV_EVENT, ESP_EVENT_ANY_ID, handle_event, NULL));

    wifi_prov_mgr_config_t manager = {
        .scheme = wifi_prov_scheme_ble,
        .scheme_event_handler = WIFI_PROV_SCHEME_BLE_EVENT_HANDLER_FREE_BTDM,
    };
    ESP_ERROR_CHECK(wifi_prov_mgr_init(manager));
    bool saved = false;
    ESP_ERROR_CHECK(wifi_prov_mgr_is_provisioned(&saved));

    if (saved) {
        ESP_ERROR_CHECK(esp_wifi_start());
        wifi_prov_mgr_deinit();
    } else {
        if (!valid) {
            ESP_LOGE(TAG, "Configure a unique private BLE PoP (8-64 printable ASCII characters)");
            wifi_prov_mgr_deinit();
            return false;
        }
        atomic_store(&provisioning, true);
        uint8_t mac[6];
        ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
        char name[20];
        snprintf(name, sizeof(name), "PROV_%02X%02X%02X", mac[3], mac[4], mac[5]);
        ESP_LOGI(TAG, "BLE provisioning: %s", name);
        ESP_ERROR_CHECK(wifi_prov_mgr_start_provisioning(WIFI_PROV_SECURITY_1, pop, name, NULL));
        wifi_prov_mgr_wait();
        wifi_prov_mgr_deinit();
        atomic_store(&provisioning, false);
        if (!wifi_wait_for_ip(1000))
            esp_wifi_connect();
    }

    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    return true;
}
