#pragma once
#include <stdbool.h>
#include "freertos/FreeRTOS.h"
#include "csi_packet.h"
bool upload_start(void);
const char *upload_boot_id(void);
// Packet task only; appends without waiting for free slots or HTTPS.
bool upload_append(const uint8_t record[CSI_PACKET_SIZE]);
void upload_flush(void);
TickType_t upload_wait_ticks(TickType_t idle_ticks);
void upload_stats(void);
