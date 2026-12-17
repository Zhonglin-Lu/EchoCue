// 网络计时诊断的纯逻辑：逐帧写入耗时与片内静默。
// 不依赖 ESP-IDF，主机 gcc 可直接编译并跑单测（firmware/tests/test_transfer_timing.c）。
//
// 口径：
//   * frame：一次 send_frame() 从进入到返回的耗时；
//   * silence：上一帧 send_frame() 返回到下一帧 send_frame() 进入之间的间隔；
//   * 两者都只统计成功写入的帧；失败片不会打 SLICE_DONE，也不需要统计。
#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef struct {
    uint32_t max_frame_us;  // 单帧写入最大耗时
    uint32_t max_gap_us;    // 相邻两帧之间的最大静默
    int64_t last_end_us;    // 上一帧写完的时刻
    bool has_last;
} transfer_timing_t;

void transfer_timing_reset(transfer_timing_t *timing);

// start_us/end_us 由调用方用 esp_timer_get_time() 取；host 测试可传任意单调值。
void transfer_timing_frame(transfer_timing_t *timing, int64_t start_us, int64_t end_us);
