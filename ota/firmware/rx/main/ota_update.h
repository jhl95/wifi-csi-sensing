#pragma once

#include <stdbool.h>

void ota_init(void);
void ota_validate_boot(bool capture_ready, unsigned (*valid_samples)(void));
void ota_start(void);
