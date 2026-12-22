#include "channel_ack.h"
#include "probe_wire.h"
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/queue.h"
#include "esp_now.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_wifi.h"

static uint8_t peer_mac[6];
static QueueHandle_t pending;
static SemaphoreHandle_t completed;

static void probe_received(const esp_now_recv_info_t *info, const uint8_t *data, int len)
{
    static bool first = true;
    static TickType_t last;
    if (!info || !info->src_addr || !data || len != PROBE_SIZE ||
        memcmp(info->src_addr, peer_mac, 6) != 0)
        return;
    TickType_t now = xTaskGetTickCount();
    // Limit ACK frequency to 5 Hz.
    if (ack_due(first, now, last, pdMS_TO_TICKS(200))) {
        first = false;
        last = now;
        uint8_t flag = 1;
        xQueueSend(pending, &flag, 0);
    }
}

static void ack_sent(const uint8_t *mac, esp_now_send_status_t status)
{
    (void)mac;
    (void)status;
    xSemaphoreGive(completed);
}

static void ack_task(void *arg)
{
    (void)arg;
    for (;;) {
        uint8_t flag;
        if (xQueueReceive(pending, &flag, portMAX_DELAY) != pdTRUE)
            continue;
        uint8_t channel;
        wifi_second_chan_t secondary;
        if (esp_wifi_get_channel(&channel, &secondary) != ESP_OK)
            continue;
        uint8_t reply[PROBE_SIZE] = {0};
        put_u32(reply, CHANNEL_ACK_MAGIC);
        reply[4] = channel;
        if (esp_now_send(peer_mac, reply, sizeof(reply)) == ESP_OK &&
            xSemaphoreTake(completed, pdMS_TO_TICKS(5000)) != pdTRUE) {
            ESP_LOGE("channel_ack", "ACK send callback timeout; restarting RX");
            esp_restart();
        }
    }
}

esp_err_t start_channel_ack(const uint8_t transmitter[6])
{
    memcpy(peer_mac, transmitter, 6);
    pending = xQueueCreate(8, sizeof(uint8_t));
    completed = xSemaphoreCreateBinary();
    if (!pending || !completed)
        return ESP_ERR_NO_MEM;
    ESP_ERROR_CHECK(esp_now_init());
    esp_now_peer_info_t peer = {.ifidx = WIFI_IF_STA, .channel = 0};
    memcpy(peer.peer_addr, peer_mac, 6);
    ESP_ERROR_CHECK(esp_now_add_peer(&peer));
    ESP_ERROR_CHECK(esp_now_register_send_cb(ack_sent));
    if (xTaskCreate(ack_task, "channel_ack", 3072, NULL, 4, NULL) != pdPASS)
        return ESP_ERR_NO_MEM;
    return esp_now_register_recv_cb(probe_received);
}
