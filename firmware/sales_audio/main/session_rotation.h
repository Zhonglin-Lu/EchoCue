// 会话轮转边界：只做帧计数，不依赖 ESP-IDF，主机 gcc 可编译并跑单测
// （firmware/tests/test_session_rotation.c）。
//
// 约定：
//   * limit == 0 表示不轮转（用于测试/关闭轮转）。
//   * 调用方在开一片之前用 session_turn_must_rotate() 判断：
//     若把这一片放进当前会话会超过 limit，就先 finish 当前会话再轮转，
//     因此 used 永远不会超过 limit。
#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef struct {
    uint32_t limit;    // 每个会话的帧上限
    uint32_t used;     // 当前会话已提交帧数
    uint32_t sessions; // 已完成的会话数
    uint32_t total;    // 累计已提交帧数（跨会话）
} session_turn_t;

void session_turn_init(session_turn_t *turn, uint32_t limit);

// 按录音模式初始化：rotate=false（普通 record）时 limit 置 0，永不轮转；
// rotate=true（cont=1 常开）时按 limit 轮转。上传任务用这个入口。
void session_turn_init_mode(session_turn_t *turn, bool rotate, uint32_t limit);

// 再放 upcoming 帧是否会越过边界（越界则调用方先轮转）。
bool session_turn_must_rotate(const session_turn_t *turn, uint32_t upcoming);

// 提交 frames 帧。超过 limit 或 frames == 0（空片）则拒绝（返回 false，状态不变）。
bool session_turn_commit(session_turn_t *turn, uint32_t frames);

// finish 参数：服务器要求 (count-1)*slice < frames <= count*slice，
// 即每个被计数的片至少 1 帧。空会话/误计空片时 valid=false，调用方不得发 finish。
typedef struct {
    uint32_t count;
    uint32_t frames;
    bool valid;
} session_finish_t;

session_finish_t session_finish_plan(uint32_t slices, uint32_t frames,
                                     uint32_t slice_frames);

// 当前会话结束：sessions++、used 归零，total 保留。
void session_turn_rollover(session_turn_t *turn);

uint32_t session_turn_remaining(const session_turn_t *turn);
