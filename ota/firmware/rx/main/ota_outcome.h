#pragma once

#include <stdbool.h>

enum ota_phase { DOWNLOADING = 1, STAGED, BOOTING, REJECTED, FAILED };
enum ota_outcome { INTERRUPTED, CONFIRMED, ROLLED_BACK, DOWNLOAD_FAILED };

static inline enum ota_outcome ota_outcome(enum ota_phase phase, bool target_running,
                                           bool target_valid)
{
    if (target_running && target_valid)
        return CONFIRMED;
    if (!target_running && (phase == REJECTED || phase == BOOTING))
        return ROLLED_BACK;
    if (phase == FAILED)
        return DOWNLOAD_FAILED;
    return INTERRUPTED;
}
