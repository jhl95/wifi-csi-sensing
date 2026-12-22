#include <math.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "esp_csi_gain_ctrl.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_log.h"
#include "esp_mac.h"
#ifdef CSI_CAPTURE_RATE
#include "esp_timer.h"
#endif
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "probe_wire.h"
#include "csi_packet.h"
#include "channel_ack.h"
#include "wifi_setup.h"
#include "https_upload.h"
#include "rx_settings.h"
#include "ota_update.h"

static const char *TAG = "csi_rx";
static uint8_t transmitter[6];
static QueueHandle_t samples;
static atomic_uint received, dropped;
static atomic_uint encoded_probes;
#ifdef CONFIG_CSI_SERIAL_CAPTURE
#include "driver/uart.h"
static atomic_uint serial_errors;

static bool start_capture_radio(void)
{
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
    if (CONFIG_CSI_CAPTURE_CHANNEL < country.schan ||
        CONFIG_CSI_CAPTURE_CHANNEL >= country.schan + country.nchan) {
        ESP_LOGE(TAG, "Capture channel is unavailable for the configured country");
        return false;
    }
    ESP_ERROR_CHECK(esp_wifi_set_channel(CONFIG_CSI_CAPTURE_CHANNEL, WIFI_SECOND_CHAN_NONE));
    return true;
}

static void start_binary_uart(void)
{
    const uart_config_t config = {
        .baud_rate = 921600,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_param_config(UART_NUM_0, &config));
    ESP_ERROR_CHECK(uart_set_pin(UART_NUM_0, 43, 44, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, 1024, 8192, 0, NULL, 0));
    esp_log_level_set("*", ESP_LOG_NONE);
}

static void write_serial(const uint8_t packet[CSI_PACKET_SIZE])
{
    size_t offset = 0;
    while (offset < CSI_PACKET_SIZE) {
        int n = uart_write_bytes(UART_NUM_0, packet + offset, CSI_PACKET_SIZE - offset);
        if (n <= 0) {
            atomic_fetch_add(&serial_errors, 1);
            break;
        }
        offset += (size_t)n;
    }
}
#endif

static uint16_t baseline_count;
static uint8_t baseline_agc;
static int8_t baseline_fft;
static bool baseline_ready;

static void apply_gain(const wifi_csi_info_t *info, csi_sample_t *s)
{
    esp_csi_gain_ctrl_get_rx_gain(&info->rx_ctrl, &s->agc, &s->fft);
    memcpy(s->corrected, s->raw, CSI_BYTES);
    s->gain_factor = 1.0f;

    if (!baseline_ready) {
        if (baseline_count < 100) {
            if (esp_csi_gain_ctrl_record_rx_gain(s->agc, s->fft) == ESP_OK)
                baseline_count++;
        } else {
            baseline_ready =
                esp_csi_gain_ctrl_get_rx_gain_baseline(&baseline_agc, &baseline_fft) == ESP_OK;
        }
    }

    if (baseline_ready) {
        float factor = 1.0f;
        if (esp_csi_gain_ctrl_compensate_rx_gain(s->corrected, CSI_BYTES, false, &factor, s->agc,
                                                 s->fft) == ESP_OK &&
            isfinite(factor) && factor > 0) {
            s->gain_factor = factor;
            s->gain_valid = true;
        } else {
            memcpy(s->corrected, s->raw, CSI_BYTES);
        }
        s->baseline_agc = baseline_agc;
        s->baseline_fft = baseline_fft;
    }

    s->baseline_ready = baseline_ready;
    s->baseline_count = baseline_count;
}

static void csi_callback(void *ctx, wifi_csi_info_t *info)
{
    (void)ctx;
    if (!info || !info->buf || info->len != CSI_BYTES || memcmp(info->mac, transmitter, 6))
        return;

    csi_sample_t s = {0};
    s.rx_sequence = atomic_fetch_add(&received, 1) + 1;
    s.queue_drops = atomic_load(&dropped);
#ifdef CONFIG_CSI_SERIAL_CAPTURE
    s.uart_errors = atomic_load(&serial_errors);
#endif

    s.timestamp_us = info->rx_ctrl.timestamp;
    s.wifi_sequence = info->rx_seq;
    s.payload_length = info->payload_len;
    s.rssi = info->rx_ctrl.rssi;
    s.noise_floor = info->rx_ctrl.noise_floor;
    s.channel = info->rx_ctrl.channel;
    s.secondary_channel = info->rx_ctrl.secondary_channel;
    s.signal_mode = info->rx_ctrl.sig_mode;
    s.mcs = info->rx_ctrl.mcs;
    s.bandwidth = info->rx_ctrl.cwb;
    s.short_gi = info->rx_ctrl.sgi;
    s.rx_state = info->rx_ctrl.rx_state;
    s.stbc = info->rx_ctrl.stbc;

    memcpy(s.source, info->mac, 6);
    memcpy(s.destination, info->dmac, 6);
    memcpy(s.raw, info->buf, CSI_BYTES);

    if (info->first_word_invalid)
        s.flags |= CSI_FIRST_WORD_INVALID;
    if (extract_probe(info->payload, info->payload_len, &s.tx_sequence, &s.tx_tick))
        s.flags |= CSI_TX_VALID;
    apply_gain(info, &s);

    if (!xQueueSend(samples, &s, 0))
        atomic_fetch_add(&dropped, 1);
}

static void packet_task(void *arg)
{
    (void)arg;
    csi_sample_t sample;
    uint8_t packet[CSI_PACKET_SIZE];
    for (;;) {
        TickType_t wait = pdMS_TO_TICKS(200);
#ifndef CONFIG_CSI_SERIAL_CAPTURE
        wait = upload_wait_ticks(wait);
#endif
        if (xQueueReceive(samples, &sample, wait)) {
            encode_packet(&sample, packet);
            if ((sample.flags & CSI_TX_VALID) && atomic_fetch_add(&encoded_probes, 1) == 0)
                ESP_LOGI(TAG, "first valid CSI encoded rx_seq=%" PRIu32, sample.rx_sequence);
#ifdef CONFIG_CSI_SERIAL_CAPTURE
            write_serial(packet);
#else
            upload_append(packet);
#endif
        }
#ifndef CONFIG_CSI_SERIAL_CAPTURE
        else
            upload_flush();
#endif
    }
}

static unsigned valid_samples(void)
{
    return atomic_load(&encoded_probes);
}

void app_main(void)
{
    uint8_t mac[6];
    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
    ESP_LOGI(TAG, "RX STA MAC=" MACSTR, MAC2STR(mac));
    ESP_ERROR_CHECK(nvs_flash_init());
    ota_init();
    if (!rx_settings_load() || !parse_peer_mac(rx_settings()->tx_mac, transmitter)) {
        ESP_LOGE(TAG, "Configure the receiver and transmitter in device_cfg");
        ota_validate_boot(false, NULL);
        return;
    }

#ifdef CONFIG_CSI_SERIAL_CAPTURE
    bool started = start_capture_radio();
#else
    bool started = wifi_start();
#endif
    if (!started) {
        ota_validate_boot(false, NULL);
        return;
    }

#ifdef CONFIG_CSI_SERIAL_CAPTURE
    samples = xQueueCreate(32, sizeof(csi_sample_t));
#else
    samples = xQueueCreate(64, sizeof(csi_sample_t));
#endif
    if (!samples) {
        ESP_LOGE(TAG, "Cannot allocate capture buffers");
        ota_validate_boot(false, NULL);
        return;
    }

#ifdef CONFIG_CSI_SERIAL_CAPTURE
    start_binary_uart();
#else
    if (!upload_start()) {
        ESP_LOGE(TAG, "Cannot allocate upload buffers");
        ota_validate_boot(false, NULL);
        return;
    }
#endif

    ESP_ERROR_CHECK(start_channel_ack(transmitter));
    if (xTaskCreate(packet_task, "csi_packet", 4096, NULL, 5, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Cannot start packet task");
        ota_validate_boot(false, NULL);
        return;
    }

    esp_csi_gain_ctrl_reset_rx_gain_baseline();
    wifi_csi_config_t cfg = {.htltf_en = true, .lltf_en = false, .stbc_htltf2_en = false};
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous(true));
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(csi_callback, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));

    ota_validate_boot(true, valid_samples);
#ifndef CONFIG_CSI_SERIAL_CAPTURE
    ota_start();
#endif

#ifdef CSI_CAPTURE_RATE
    int64_t last_report_us = esp_timer_get_time();
    unsigned last_received = atomic_load(&received);
#endif
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(10000));
        ESP_LOGI(TAG, "received=%u queue_drops=%u depth=%u", atomic_load(&received),
                 atomic_load(&dropped), (unsigned)uxQueueMessagesWaiting(samples));
#ifdef CSI_CAPTURE_RATE
        int64_t now_us = esp_timer_get_time();
        unsigned total = atomic_load(&received);
        double rate = (double)(total - last_received) * 1000000 / (now_us - last_report_us);
        ESP_LOGI(TAG, "capture_hz=%.2f", rate);
        last_received = total;
        last_report_us = now_us;
#endif
#ifndef CONFIG_CSI_SERIAL_CAPTURE
        upload_stats();
#endif
    }
}
