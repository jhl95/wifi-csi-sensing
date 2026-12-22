#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef struct {
    char device_id[65];
    char tx_mac[18];
    char pop[65];
    char ota_origin[192];
    char ota_key[129];
    char ingest_url[256];
    char ingest_key[129];
    bool require_csi;
    uint8_t test_fail_gpio;
} rx_settings_t;

bool rx_settings_load(void);
const rx_settings_t *rx_settings(void);
