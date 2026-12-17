// 主机单测：逐帧写入耗时与片内静默的纯逻辑。
#include <assert.h>
#include <stdint.h>
#include <stdio.h>

#include "transfer_timing.h"

static void test_reset_and_single_frame(void) {
    transfer_timing_t timing;
    timing.max_frame_us = 123;
    timing.max_gap_us = 456;
    timing.last_end_us = 789;
    timing.has_last = true;

    transfer_timing_reset(&timing);
    assert(timing.max_frame_us == 0);
    assert(timing.max_gap_us == 0);
    assert(timing.last_end_us == 0);
    assert(!timing.has_last);

    transfer_timing_frame(&timing, 1000, 2200);
    assert(timing.max_frame_us == 1200);
    assert(timing.max_gap_us == 0);  // 第一帧没有前一帧，不算静默
    assert(timing.has_last);
    assert(timing.last_end_us == 2200);
}

static void test_max_tracking(void) {
    transfer_timing_t timing;
    transfer_timing_reset(&timing);

    transfer_timing_frame(&timing, 0, 1000);       // frame 1000
    transfer_timing_frame(&timing, 1500, 2500);    // frame 1000, gap 500
    transfer_timing_frame(&timing, 2600, 4500);    // frame 1900, gap 100
    assert(timing.max_frame_us == 1900);
    assert(timing.max_gap_us == 500);

    transfer_timing_frame(&timing, 4600, 4700);    // frame 100, gap 100
    assert(timing.max_frame_us == 1900);           // 不下降
    assert(timing.max_gap_us == 500);              // 不下降
}

static void test_clock_backwards(void) {
    transfer_timing_t timing;
    transfer_timing_reset(&timing);

    transfer_timing_frame(&timing, 5000, 6000);
    // start 早于上一帧结束：耗时正常记，静默按 0，不污染 max_gap。
    transfer_timing_frame(&timing, 5500, 7000);
    assert(timing.max_frame_us == 1500);
    assert(timing.max_gap_us == 0);
    assert(timing.last_end_us == 7000);
}

static void test_overflow_clamp(void) {
    transfer_timing_t timing;
    transfer_timing_reset(&timing);

    transfer_timing_frame(&timing, 0, (int64_t)UINT32_MAX + 1000);
    assert(timing.max_frame_us == UINT32_MAX);
}

static void test_null_safe(void) {
    transfer_timing_reset(NULL);
    transfer_timing_frame(NULL, 0, 1);
}

int main(void) {
    test_reset_and_single_frame();
    test_max_tracking();
    test_clock_backwards();
    test_overflow_clamp();
    test_null_safe();
    printf("test_transfer_timing: OK\n");
    return 0;
}
