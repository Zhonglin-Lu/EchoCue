#include "probe_logic.h"

bool probe_logic_poll_allowed(bool recording, bool continuous) {
    return !(recording && !continuous);
}

bool probe_logic_defer_chime(bool recording) {
    return recording;
}

probe_view_t probe_logic_view(bool active, bool continuous, bool ringing) {
    if (active) return continuous ? PROBE_VIEW_CONTINUOUS : PROBE_VIEW_RECORDING;
    if (ringing) return PROBE_VIEW_REMINDER;
    return PROBE_VIEW_NORMAL;
}
