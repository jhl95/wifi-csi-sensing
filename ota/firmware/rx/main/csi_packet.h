#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define CSI_BYTES 128
#define CSI_PACKET_SIZE 332
#define CSI_FIRST_WORD_INVALID 1u
#define CSI_TX_VALID 2u

typedef struct {
    uint32_t rx_sequence;
    uint32_t timestamp_us;
    uint32_t queue_drops;
    uint32_t uart_errors;
    uint16_t wifi_sequence;
    uint16_t payload_length;
    int8_t rssi;
    int8_t noise_floor;
    uint8_t channel;
    uint8_t secondary_channel;
    uint8_t signal_mode;
    uint8_t mcs;
    uint8_t bandwidth;
    uint8_t short_gi;
    uint8_t rx_state;
    uint8_t stbc;
    uint8_t flags;
    uint8_t source[6];
    uint8_t destination[6];
    int8_t raw[CSI_BYTES];
    int8_t corrected[CSI_BYTES];
    uint8_t agc;
    uint8_t baseline_agc;
    int8_t fft;
    int8_t baseline_fft;
    float gain_factor;
    bool gain_valid;
    bool baseline_ready;
    uint16_t baseline_count;
    uint32_t tx_sequence;
    uint32_t tx_tick;
} csi_sample_t;

uint32_t csi_crc32(const uint8_t *data, size_t length);
void encode_packet(const csi_sample_t *sample, uint8_t out[CSI_PACKET_SIZE]);
bool extract_probe(const uint8_t *payload, size_t length, uint32_t *sequence, uint32_t *tick);
