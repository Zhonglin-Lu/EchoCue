#include "feature_flags.h"

#include <string.h>

static const struct {
    unsigned flag;
    const char *name;
} FLAGS[] = {
    {FEATURE_ROTATION, "rotate"},
    {FEATURE_GAP_SKIP, "gap_skip"},
    {FEATURE_POLL_WHILE_RECORDING, "poll_rec"},
    {FEATURE_SCREEN_ALWAYS_ON, "screen_on"},
    {FEATURE_CHIME_RETRY, "chime_retry"},
};

unsigned feature_flag_count(void) {
    return (unsigned)(sizeof(FLAGS) / sizeof(FLAGS[0]));
}

unsigned feature_flag_at(unsigned index) {
    return index < feature_flag_count() ? FLAGS[index].flag : 0;
}

unsigned feature_flag_by_name(const char *name) {
    if (!name) return 0;
    for (unsigned i = 0; i < feature_flag_count(); ++i) {
        if (strcmp(name, FLAGS[i].name) == 0) return FLAGS[i].flag;
    }
    return 0;
}

const char *feature_flag_name(unsigned flag) {
    for (unsigned i = 0; i < feature_flag_count(); ++i) {
        if (FLAGS[i].flag == flag) return FLAGS[i].name;
    }
    return "?";
}

bool feature_flag_known(unsigned flag) {
    return flag && (flag & ~(unsigned)FEATURE_ALL_MASK) == 0;
}

bool feature_flag_get(unsigned mask, unsigned flag) {
    return (mask & flag) != 0;
}

unsigned feature_mask_apply(unsigned mask, unsigned flag, bool on) {
    if (!feature_flag_known(flag)) return mask;
    return on ? (mask | flag) : (mask & ~flag);
}
