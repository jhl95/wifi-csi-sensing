#include <assert.h>
#include "ota_outcome.h"

int main(void)
{
    assert(ota_outcome(DOWNLOADING, false, false) == INTERRUPTED);
    assert(ota_outcome(STAGED, false, true) == INTERRUPTED);
    assert(ota_outcome(BOOTING, true, false) == INTERRUPTED);
    assert(ota_outcome(BOOTING, true, true) == CONFIRMED);
    assert(ota_outcome(BOOTING, false, true) == ROLLED_BACK);
    assert(ota_outcome(REJECTED, false, false) == ROLLED_BACK);
    assert(ota_outcome(FAILED, false, true) == DOWNLOAD_FAILED);
    return 0;
}
