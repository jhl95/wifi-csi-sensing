#include "csi_packet.h"
#include "probe_wire.h"
#include <string.h>

static void put_u16(uint8_t *p, uint16_t n)
{
    p[0] = (uint8_t)n;
    p[1] = (uint8_t)(n >> 8);
}

uint32_t csi_crc32(const uint8_t *data, size_t length)
{
    uint32_t crc = UINT32_MAX;
    while (length--) {
        crc ^= *data++;
        for (int bit = 0; bit < 8; bit++)
            crc = (crc >> 1) ^ ((crc & 1) ? UINT32_C(0xedb88320) : 0);
    }
    return ~crc;
}

bool extract_probe(const uint8_t *payload, size_t length, uint32_t *sequence, uint32_t *tick)
{
    static const uint8_t prefix[] = {0xdd, 13, 0x18, 0xfe, 0x34, 4};
    if (!payload || !sequence || !tick || length < 15)
        return false;
    for (size_t i = 0; i <= length - 15; i++) {
        if (memcmp(payload + i, prefix, sizeof(prefix)) != 0)
            continue;
        *sequence = get_u32(payload + i + 7);
        *tick = get_u32(payload + i + 11);
        return true;
    }
    return false;
}

void encode_packet(const csi_sample_t *s, uint8_t out[CSI_PACKET_SIZE])
{
    // Serialize fields explicitly to avoid struct padding.
    memset(out, 0, CSI_PACKET_SIZE);
    memcpy(out, "PCSI", 4);
    out[4] = 4;
    out[5] = s->flags & 3;
    put_u16(out + 6, CSI_PACKET_SIZE);

    put_u32(out + 8, s->rx_sequence);
    put_u32(out + 12, s->timestamp_us);
    put_u32(out + 16, s->queue_drops);
    put_u32(out + 20, s->uart_errors);
    put_u16(out + 24, s->wifi_sequence);
    put_u16(out + 26, CSI_BYTES);

    const uint8_t phy[] = {(uint8_t)s->rssi, (uint8_t)s->noise_floor,
                           s->channel,       s->secondary_channel,
                           s->signal_mode,   s->mcs,
                           s->bandwidth,     s->short_gi,
                           s->rx_state,      s->stbc};
    memcpy(out + 28, phy, sizeof(phy));
    memcpy(out + 38, s->source, 6);
    memcpy(out + 44, s->destination, 6);
    put_u16(out + 50, s->payload_length);
    memcpy(out + 52, s->raw, CSI_BYTES);

    out[180] = s->agc;
    out[181] = (uint8_t)s->fft;
    out[182] = s->baseline_agc;
    out[183] = (uint8_t)s->baseline_fft;
    _Static_assert(sizeof(float) == 4, "Gain field needs a 32-bit float");
    uint32_t gain_bits;
    memcpy(&gain_bits, &s->gain_factor, sizeof(gain_bits));
    put_u32(out + 184, gain_bits);
    out[188] = s->gain_valid;
    out[189] = s->baseline_ready;
    put_u16(out + 190, s->baseline_count);
    memcpy(out + 192, s->corrected, CSI_BYTES);

    put_u32(out + 320, s->tx_sequence);
    put_u32(out + 324, s->tx_tick);
    put_u32(out + 328, csi_crc32(out, 328));
}
