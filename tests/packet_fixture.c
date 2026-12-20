#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "csi_packet.h"
#include "probe_wire.h"

static void test_probe(void)
{
    uint8_t mac[6];
    assert(parse_peer_mac("02:00:00:00:00:01", mac) && mac[5] == 1);
    assert(!parse_peer_mac("", mac));
    assert(!parse_peer_mac("0", mac));
    assert(!parse_peer_mac("ff:ff:ff:ff:ff:ff", mac));
    assert(!parse_peer_mac("00:00:00:00:00:00", mac));
    assert(!parse_peer_mac("02:00:00:00:00:01x", mac));
    const uint8_t vendor[] = {0xff, 0xdd, 13,   0x18, 0xfe, 0x34, 4,    1,
                              0x78, 0x56, 0x34, 0x12, 0xef, 0xcd, 0xab, 0x90};
    uint32_t seq = 0, tick = 0;
    assert(extract_probe(vendor, sizeof(vendor), &seq, &tick));
    assert(seq == 0x12345678 && tick == 0x90abcdef);
    for (size_t n = 0; n < sizeof(vendor); n++)
        assert(!extract_probe(vendor, n, &seq, &tick));
    assert(!extract_probe(NULL, 100, &seq, &tick));
    uint8_t wrong[sizeof(vendor)];
    memcpy(wrong, vendor, sizeof(wrong));
    wrong[2] = 14;
    assert(!extract_probe(wrong, sizeof(wrong), &seq, &tick));
    wrong[2] = 13;
    wrong[6] = 5;
    assert(!extract_probe(wrong, sizeof(wrong), &seq, &tick));
    assert(csi_crc32((const uint8_t *)"123456789", 9) == 0xcbf43926);
    assert(csi_crc32(NULL, 0) == 0);
}

int main(int argc, char **argv)
{
    test_probe();
    assert(next_channel(11, 1, 11) == 1);
    assert(next_channel(11, 1, 13) == 12);
    assert(next_channel(13, 1, 13) == 1);
    assert(next_channel(1, 3, 9) == 3);
    assert(channel_dwell_ms(10) == 500);
    assert(channel_dwell_ms(100) == 500);
    assert(channel_dwell_ms(1000) == 2100);
    assert(ack_due(true, 0, 0, 200));
    assert(!ack_due(false, 199, 0, 200));
    assert(ack_due(false, 200, 0, 200));
    assert(ack_due(false, 150, UINT32_MAX - 49, 200));
    if (argc != 2)
        return 1;
    csi_sample_t s = {
        .rx_sequence = 0xfffffffe,
        .timestamp_us = 0xfffffff0,
        .queue_drops = 7,
        .uart_errors = 9,
        .wifi_sequence = 321,
        .payload_length = 39,
        .rssi = -48,
        .noise_floor = -95,
        .channel = 6,
        .secondary_channel = 1,
        .signal_mode = 1,
        .mcs = 0,
        .bandwidth = 0,
        .short_gi = 0,
        .rx_state = 2,
        .stbc = 0,
        .flags = CSI_FIRST_WORD_INVALID | CSI_TX_VALID,
        .source = {2, 0, 0, 0, 0, 1},
        .destination = {2, 0, 0, 0, 0, 2},
        .agc = 17,
        .fft = -4,
        .baseline_agc = 12,
        .baseline_fft = -7,
        .gain_factor = 1.25f,
        .gain_valid = true,
        .baseline_ready = true,
        .baseline_count = 100,
        .tx_sequence = 0xffffffff,
        .tx_tick = 0xfffffffa,
    };
    for (int i = 0; i < CSI_BYTES; i++) {
        s.raw[i] = (int8_t)(i - 64);
        s.corrected[i] = (int8_t)(63 - i);
    }
    uint8_t packet[CSI_PACKET_SIZE];
    FILE *file = fopen(argv[1], "wb");
    if (!file)
        return 2;
    for (unsigned i = 0; i < 3; i++) {
        encode_packet(&s, packet);
        assert(fwrite(packet, 1, sizeof(packet), file) == sizeof(packet));
        s.rx_sequence++;
        s.tx_sequence++;
        s.tx_tick += 10;
        s.timestamp_us += 10000;
    }
    return fclose(file) != 0;
}
