// 软回退特性开关：纯位掩码逻辑，不依赖 ESP-IDF，主机 gcc 可编译并跑单测
// （firmware/tests/test_feature_flags.c）。
//
// 默认全部开启 = 当前（12/17）行为；关闭某项后回到 12/16 基线语义。
#pragma once

#include <stdbool.h>

typedef enum {
    FEATURE_ROTATION = 1u << 0,          // 常开 5 分钟会话轮转
    FEATURE_GAP_SKIP = 1u << 1,          // 缺口 >150 帧时跳段
    FEATURE_POLL_WHILE_RECORDING = 1u << 2,  // 录音期间仍轮询
    FEATURE_SCREEN_ALWAYS_ON = 1u << 3,  // 常开录音 20% 背光常亮
    FEATURE_CHIME_RETRY = 1u << 4,       // 提示音失败保持待响并重试
} feature_flag_t;

enum {
    FEATURE_ALL_MASK = FEATURE_ROTATION | FEATURE_GAP_SKIP | FEATURE_POLL_WHILE_RECORDING |
                       FEATURE_SCREEN_ALWAYS_ON | FEATURE_CHIME_RETRY,
};

// 名称 → 单个 flag；未知返回 0。名称是串口命令使用的短名。
unsigned feature_flag_by_name(const char *name);
// flag → 短名；未知返回 "?"。
const char *feature_flag_name(unsigned flag);
// 遍历用：0..feature_flag_count()-1；越界返回 0。
unsigned feature_flag_count(void);
unsigned feature_flag_at(unsigned index);
// 是否为单个已知 flag。
bool feature_flag_known(unsigned flag);
// mask 中是否包含 flag。
bool feature_flag_get(unsigned mask, unsigned flag);
// 设置/清除 flag；未知 flag 原样返回。
unsigned feature_mask_apply(unsigned mask, unsigned flag, bool on);
