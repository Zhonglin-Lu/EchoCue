// 上传重试/退避/放弃决策。不依赖 ESP-IDF，主机 gcc 可直接编译并跑单测
// （firmware/tests/test_retry_logic.c）。
//
// 与 upload.c 的对应关系：
//   * 首次失败后再重试 3 次，退避 200/500/1000 ms；
//   * 建连/开片/终止块失败可重试；片体已消费、无法重放时不重试；
//   * 重试耗尽后：普通录音结束采集；常开录音放弃当前会话、换新 id 继续；
//     常开且当前会话还没有任何数据时，先等 500 ms 再试。
#pragma once

#include <stdbool.h>

enum { RETRY_LOGIC_MAX_ATTEMPTS = 3 };

typedef enum {
    RETRY_STAGE_OPEN = 0,   // 建连 + 开片
    RETRY_STAGE_FINISH,     // finish 请求
} retry_stage_t;

typedef enum {
    RETRY_ERR_IO = 0,       // 建连/开片/终止块失败，可重试
    RETRY_ERR_NOREPLAY,     // 片体已发或写坏，无法重放，不重试
} retry_error_t;

typedef struct {
    bool retry;
    unsigned backoff_ms;    // retry 为真时有效
} retry_plan_t;

// failed_attempt：刚失败的尝试序号，0 表示首次尝试失败。
retry_plan_t retry_plan(retry_stage_t stage, retry_error_t error,
                        unsigned failed_attempt);

typedef enum {
    RETRY_GIVEUP_FAIL_CAPTURE = 0,   // probe_fail(PROBE_HTTP)，结束采集
    RETRY_GIVEUP_ABORT_CONTINUE,     // 放弃当前会话、换新 id、继续采集
    RETRY_GIVEUP_WAIT,               // 常开无数据：等 500 ms 再试
    RETRY_GIVEUP_END_SESSION,        // finish 失败：结束当前会话，不再开新会话
} retry_giveup_t;

// continuous：常开模式；has_data：当前会话已有帧；capture_done：采集已停止；
// at_boundary：5 分钟轮转边界。
retry_giveup_t retry_giveup(retry_stage_t stage, retry_error_t error,
                            bool continuous, bool has_data, bool capture_done,
                            bool at_boundary);
