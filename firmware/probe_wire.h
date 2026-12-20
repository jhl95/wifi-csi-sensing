#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

#define PROBE_SIZE 8
// ONGY tag (little-endian on the wire), followed by the RX channel.
#define CHANNEL_ACK_MAGIC UINT32_C(0x4F4E4759)

static inline uint32_t get_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static inline void put_u32(uint8_t *p, uint32_t value)
{
    for (unsigned i = 0; i < 4; i++)
        p[i] = (uint8_t)(value >> (8 * i));
}

static inline int hex_digit(char c)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

static inline bool parse_peer_mac(const char *text, uint8_t mac[6])
{
    if (!text || !mac)
        return false;
    uint8_t any = 0;
    for (int i = 0; i < 6; i++) {
        int hi = hex_digit(*text);
        if (hi < 0)
            return false;
        int lo = hex_digit(*++text);
        if (lo < 0)
            return false;
        mac[i] = (uint8_t)(hi * 16 + lo);
        any |= mac[i];
        if (*++text != (i == 5 ? '\0' : ':'))
            return false;
        if (i != 5)
            text++;
    }
    return any != 0 && !(mac[0] & 1); // Unicast peer only.
}

static inline uint8_t next_channel(uint8_t channel, uint8_t first, uint8_t last)
{
    return channel < first || channel >= last ? first : channel + 1;
}

static inline unsigned channel_dwell_ms(unsigned period_ms)
{
    unsigned dwell = 2 * period_ms + 100;
    return dwell < 500 ? 500 : dwell;
}

static inline bool ack_due(bool first, uint32_t now, uint32_t previous, uint32_t interval)
{
    return first || now - previous >= interval;
}
