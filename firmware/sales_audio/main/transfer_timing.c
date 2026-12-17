#include "transfer_timing.h"

static uint32_t clamp_us(int64_t value) {
    if (value <= 0) return 0;
    if ((uint64_t)value > UINT32_MAX) return UINT32_MAX;
    return (uint32_t)value;
}

void transfer_timing_reset(transfer_timing_t *timing) {
    if (!timing) return;
    timing->max_frame_us = 0;
    timing->max_gap_us = 0;
    timing->last_end_us = 0;
    timing->has_last = false;
}

void transfer_timing_frame(transfer_timing_t *timing, int64_t start_us, int64_t end_us) {
    if (!timing) return;
    if (end_us < start_us) end_us = start_us;  // 时钟异常时按 0 耗时处理

    uint32_t frame_us = clamp_us(end_us - start_us);
    if (frame_us > timing->max_frame_us) timing->max_frame_us = frame_us;

    if (timing->has_last) {
        // 时钟回退时不算静默，避免把异常值打成最大静默。
        uint32_t gap_us = clamp_us(start_us - timing->last_end_us);
        if (gap_us > timing->max_gap_us) timing->max_gap_us = gap_us;
    }

    timing->last_end_us = end_us;
    timing->has_last = true;
}
