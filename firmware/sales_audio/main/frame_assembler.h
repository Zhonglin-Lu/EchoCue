// 帧序号拼装：把环形缓冲里“可能缺帧”的流恢复成连续的 500 帧片。
//
// 纯逻辑，不依赖 ESP-IDF，主机 gcc 可编译并跑单测
// （firmware/tests/test_frame_assembler.c）。
//
// 约定：生产者给每一帧分配连续递增的序号；produced 是下一个待分配序号。
// 消费者按 next_seq 逐帧推进：
//   * 环头序号 == next_seq：真实帧，出队；
//   * 环头序号 >  next_seq，或环已空但 next_seq < produced：该帧已被覆盖，
//     输出一帧静音，保证片内位置不变；
//   * 其余情况：还没产出到这一帧，等待。
#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef enum {
    FA_NONE = 0,   // 还没产出到 next_seq，调用方应等待
    FA_REAL,       // 真实帧在环头，调用方应出队
    FA_SILENCE,    // 该序号已产出但丢失，调用方应补一帧静音
    FA_SKIP,       // 缺口超过上限：已跳到环头，调用方应记录跳段
} fa_result_t;

// 缺口超过该帧数时不再补静音，直接跳到环头。默认 150 帧 = 3 s @ 50 fps。
// 该参数待产品确认；代价是 WAV 时间轴出现真实缺口。
enum { FRAME_ASSEMBLER_DEFAULT_MAX_GAP = 150 };

typedef struct {
    uint32_t next_seq;    // 下一帧的绝对序号（真实帧 + 静音帧一起计数）
    uint32_t gap_frames;  // 累计补的静音帧数
    uint32_t gap_events;  // 累计缺口事件数（连续缺口算一次）
    uint32_t skip_frames; // 累计跳过的帧数（不补静音）
    uint32_t skip_events; // 累计跳段事件数
    uint32_t max_gap_frames; // 超过则跳段；0 表示不限制
    uint32_t last_skip_from;  // 最近一次跳段的起始序号
    uint32_t last_skip_frames;// 最近一次跳段跳过的帧数
    bool in_gap;          // 当前是否正处于一段连续缺口中
} frame_assembler_t;

void frame_assembler_init(frame_assembler_t *fa, uint32_t start_seq);

// 设置补静音上限（帧）；0 表示不限制（旧行为，供测试/特殊场景）。
void frame_assembler_set_max_gap(frame_assembler_t *fa, uint32_t frames);

// has_frame/head_seq 来自环形缓冲的同一时刻快照；produced 为生产者累计帧数。
// 返回 FA_REAL 时调用方必须出队；FA_SILENCE 时自行填零；FA_NONE 时等待。
fa_result_t frame_assembler_next(frame_assembler_t *fa, bool has_frame,
                                 uint32_t head_seq, uint32_t produced);

// 是否还有“已产出但尚未输出”的帧（含需要补静音的缺口）。
bool frame_assembler_pending(const frame_assembler_t *fa, uint32_t produced);
