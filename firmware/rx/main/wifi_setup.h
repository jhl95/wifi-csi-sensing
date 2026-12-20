#pragma once
#include <stdbool.h>
bool wifi_connect(void);
bool wifi_wait_for_ip(unsigned timeout_ms);
