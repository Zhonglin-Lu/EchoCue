// 定长槽位环形缓冲：单生产者/单消费者，满时覆盖最旧帧。
//
// 这个文件刻意不依赖 ESP-IDF，主机 gcc 可直接编译并跑单测
// （firmware/tests/test_ring_buffer.c）。并发保护由调用方负责：
// 固件侧在 probe.c 里用 portMUX 临界区包住 push/pop。
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint8_t *slots;      // 外部提供的存储，容量 = capacity * slot_size
    size_t capacity;     // 槽位数
    size_t slot_size;    // 每槽字节数
    size_t head;         // 读位置
    size_t count;        // 当前槽位数
    uint32_t pushed;     // 累计入队次数（含覆盖）
    uint32_t popped;     // 累计出队次数
    uint32_t overwritten;// 因满而被覆盖的最旧槽位数
} ring_buffer_t;

void ring_buffer_init(ring_buffer_t *rb, void *storage, size_t capacity,
                      size_t slot_size);

// 入队一个槽位。返回 true 表示没有丢数据；返回 false 表示缓冲已满，
// 已覆盖最旧槽位并累加 overwritten。
bool ring_buffer_push(ring_buffer_t *rb, const void *slot);

// 出队。空返回 false 且不修改输出。
bool ring_buffer_pop(ring_buffer_t *rb, void *slot);

// 只读头部，不消费。空返回 false。
bool ring_buffer_peek(const ring_buffer_t *rb, void *slot);

size_t ring_buffer_count(const ring_buffer_t *rb);
size_t ring_buffer_capacity(const ring_buffer_t *rb);
uint32_t ring_buffer_overwrites(const ring_buffer_t *rb);

// 清空数据并归零所有计数（新会话开始时用）。
void ring_buffer_reset(ring_buffer_t *rb);
