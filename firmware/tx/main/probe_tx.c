#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_now.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "probe_wire.h"

static const char *TAG = "probe_tx";
static uint8_t receiver[6];
static uint8_t first_channel, last_channel;
// One outstanding ESP-NOW send until its completion callback.
static SemaphoreHandle_t send_slot;
static QueueHandle_t ack_queue;
static QueueHandle_t send_results;

static void sent(const uint8_t *mac, esp_now_send_status_t status)
{
    (void)mac;
    xQueueSend(send_results, &status, 0);
    xSemaphoreGive(send_slot);
}

static void receive_ack(const esp_now_recv_info_t *info, const uint8_t *data, int len)
{
    if (!info || !info->src_addr || !data || len != PROBE_SIZE ||
        memcmp(info->src_addr, receiver, 6) || get_u32(data) != CHANNEL_ACK_MAGIC)
        return;
    uint8_t channel = data[4];
    if (channel >= 1 && channel <= 13)
        xQueueOverwrite(ack_queue, &channel);
}

static uint8_t start_radio(void)
{
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_country_code(CONFIG_CSI_COUNTRY, false));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20));

    wifi_country_t country;
    ESP_ERROR_CHECK(esp_wifi_get_country(&country));
    first_channel = country.schan;
    unsigned end = country.schan + country.nchan - 1;
    last_channel = end > 11 ? 11 : end;
    configASSERT(first_channel >= 1 && first_channel <= last_channel);

    uint8_t channel = CONFIG_CSI_TX_CHANNEL;
    if (channel < first_channel || channel > last_channel) {
        ESP_LOGW(TAG, "Initial channel unavailable; starting on %u", first_channel);
        channel = first_channel;
    }
    ESP_ERROR_CHECK(esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE));

    ESP_ERROR_CHECK(esp_now_init());
    ESP_ERROR_CHECK(esp_now_register_send_cb(sent));
    ESP_ERROR_CHECK(esp_now_register_recv_cb(receive_ack));
    esp_now_peer_info_t peer = {.ifidx = WIFI_IF_STA, .channel = 0};
    memcpy(peer.peer_addr, receiver, 6);
    ESP_ERROR_CHECK(esp_now_add_peer(&peer));

    esp_now_rate_config_t rate = {.phymode = WIFI_PHY_MODE_HT20, .rate = WIFI_PHY_RATE_MCS0_LGI};
    ESP_ERROR_CHECK(esp_now_set_peer_rate_config(receiver, &rate));
    return channel;
}

void app_main(void)
{
    uint8_t mac[6];
    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
    ESP_LOGI(TAG, "TX STA MAC=" MACSTR, MAC2STR(mac));
    if (!parse_peer_mac(CONFIG_CSI_RX_MAC, receiver)) {
        ESP_LOGE(TAG, "Set the receiver MAC in menuconfig");
        return;
    }

    send_slot = xSemaphoreCreateBinary();
    ack_queue = xQueueCreate(1, sizeof(uint8_t));
    send_results = xQueueCreate(8, sizeof(esp_now_send_status_t));
    configASSERT(send_slot && ack_queue && send_results);
    xSemaphoreGive(send_slot);

    uint8_t channel = start_radio();
    const TickType_t dwell = pdMS_TO_TICKS(channel_dwell_ms(CONFIG_CSI_PERIOD_MS));
    uint32_t sequence = 0;
    uint32_t failed = 0;
    uint32_t success = 0;
    uint32_t skipped = 0;
    uint32_t rejected = 0;

    TickType_t wake = xTaskGetTickCount();
    TickType_t changed = wake;
    TickType_t last_ack = wake;
    TickType_t report = wake;
    TickType_t pending_since = wake;
    bool locked = false;
#ifdef CONFIG_CSI_FIXED_CHANNEL
    const bool fixed_channel = true;
#else
    const bool fixed_channel = false;
#endif

    for (;;) {
        TickType_t now = xTaskGetTickCount();
        uint8_t reply;
        if (xQueueReceive(ack_queue, &reply, 0) && reply == channel) {
            locked = true;
            last_ack = now;
        }
        if (locked && now - last_ack >= pdMS_TO_TICKS(4000))
            locked = false;

        esp_now_send_status_t result;
        while (xQueueReceive(send_results, &result, 0)) {
            if (result == ESP_NOW_SEND_SUCCESS)
                success++;
            else
                failed++;
        }

        if (xSemaphoreTake(send_slot, 0)) {
            // Don't retune during an outstanding send.
            if (!fixed_channel && !locked && now - changed >= dwell) {
                uint8_t next = next_channel(channel, first_channel, last_channel);
                if (esp_wifi_set_channel(next, WIFI_SECOND_CHAN_NONE) == ESP_OK)
                    channel = next;
                changed = now;
            }

            uint8_t probe[PROBE_SIZE];
            put_u32(probe, sequence++);
            put_u32(probe + 4, now);
            if (esp_now_send(receiver, probe, sizeof(probe)) != ESP_OK) {
                rejected++;
                xSemaphoreGive(send_slot);
            } else {
                pending_since = now;
            }
        } else {
            skipped++;
            if (now - pending_since >= pdMS_TO_TICKS(5000)) {
                // Restart to avoid overlapping a late send callback.
                ESP_LOGE(TAG, "ESP-NOW send callback timeout; restarting TX");
                esp_restart();
            }
        }

        if (now - report >= pdMS_TO_TICKS(10000)) {
            ESP_LOGI(TAG, "ch=%u lock=%d sent=%lu fail=%lu rejected=%lu skipped=%lu", channel,
                     locked, (unsigned long)success, (unsigned long)failed, (unsigned long)rejected,
                     (unsigned long)skipped);
            report = now;
        }

        if (xTaskDelayUntil(&wake, pdMS_TO_TICKS(CONFIG_CSI_PERIOD_MS)) == pdFALSE)
            wake = xTaskGetTickCount(); // Skip missed periods.
    }
}
