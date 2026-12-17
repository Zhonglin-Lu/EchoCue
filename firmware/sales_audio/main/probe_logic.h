// 常开模式的纯决策：轮询是否跳过、提示音是否延后、屏幕该显示哪一页。
// 不依赖 ESP-IDF，主机 gcc 可直接编译并跑单测
// （firmware/tests/test_probe_logic.c）。
#pragma once

#include <stdbool.h>

typedef enum {
    PROBE_VIEW_NORMAL = 0,   // 空闲、无提醒
    PROBE_VIEW_RECORDING,    // 普通录音
    PROBE_VIEW_CONTINUOUS,   // 常开录音（有提醒时仍用这一页 + 覆盖提示）
    PROBE_VIEW_REMINDER,     // 空闲且有待响铃提醒
} probe_view_t;

// 普通录音跳过轮询；常开录音不跳。等价于 !(recording && !continuous)。
bool probe_logic_poll_allowed(bool recording, bool continuous);

// 录音中（含常开）提示音延后；非录音立即响。
bool probe_logic_defer_chime(bool recording);

// 页面优先级：录音中 > 空闲提醒 > 普通页。
// 常开录音即使有提醒也返回 CONTINUOUS，提醒以状态页覆盖层呈现。
probe_view_t probe_logic_view(bool active, bool continuous, bool ringing);
