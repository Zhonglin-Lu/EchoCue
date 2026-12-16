// 主机单测：环形缓冲的回绕、覆盖最旧、帧序号与计数。
// 编译运行见 firmware/tests/run_host_tests.sh。
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "ring_buffer.h"

static void test_empty_and_basic_order(void) {
    uint32_t slots[3] = {0};
    uint32_t seqs[3] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 3, sizeof(uint32_t));

    assert(ring_buffer_count(&rb) == 0);
    assert(ring_buffer_produced(&rb) == 0);
    uint32_t out = 0xDEADBEEF;
    assert(!ring_buffer_pop(&rb, &out));
    assert(out == 0xDEADBEEF);  // 空时不得改写输出
    uint32_t seq = 0;
    assert(!ring_buffer_peek_seq(&rb, &seq));

    uint32_t values[] = {11, 22, 33};
    for (uint32_t i = 0; i < 3; ++i) assert(ring_buffer_push(&rb, i, &values[i]));
    assert(ring_buffer_count(&rb) == 3);
    assert(ring_buffer_overwrites(&rb) == 0);
    assert(ring_buffer_produced(&rb) == 3);

    assert(ring_buffer_peek(&rb, &out) && out == 11);
    assert(ring_buffer_peek_seq(&rb, &seq) && seq == 0);
    assert(ring_buffer_count(&rb) == 3);  // peek 不消费

    for (uint32_t i = 0; i < 3; ++i) {
        assert(ring_buffer_pop_seq(&rb, &out, &seq) && out == values[i] && seq == i);
    }
    assert(!ring_buffer_pop(&rb, &out));
}

static void test_overwrite_drops_oldest(void) {
    uint32_t slots[3] = {0};
    uint32_t seqs[3] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 3, sizeof(uint32_t));

    uint32_t v;
    v = 1; assert(ring_buffer_push(&rb, 0, &v));
    v = 2; assert(ring_buffer_push(&rb, 1, &v));
    v = 3; assert(ring_buffer_push(&rb, 2, &v));

    // 第 4 个进来时缓冲已满：覆盖 1（seq 0），返回 false，计数 +1。
    v = 4;
    assert(!ring_buffer_push(&rb, 3, &v));
    assert(ring_buffer_count(&rb) == 3);
    assert(ring_buffer_overwrites(&rb) == 1);
    assert(ring_buffer_produced(&rb) == 4);

    uint32_t expect[] = {2, 3, 4};
    uint32_t seq = 0;
    for (int i = 0; i < 3; ++i) {
        assert(ring_buffer_pop_seq(&rb, &v, &seq) && v == expect[i] && seq == (uint32_t)(i + 1));
    }
    assert(!ring_buffer_pop(&rb, &v));
}

static void test_wraparound_after_partial_drain(void) {
    uint32_t slots[4] = {0};
    uint32_t seqs[4] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 4, sizeof(uint32_t));

    uint32_t v;
    for (uint32_t i = 0; i < 4; ++i) { v = i; assert(ring_buffer_push(&rb, i, &v)); }
    for (uint32_t i = 0; i < 2; ++i) {
        uint32_t seq = 99;
        assert(ring_buffer_pop_seq(&rb, &v, &seq) && v == i && seq == i);
    }

    // head 已到 2，tail 回绕到 0，继续写满并覆盖。
    for (uint32_t i = 4; i < 6; ++i) { v = i; assert(ring_buffer_push(&rb, i, &v)); }
    assert(ring_buffer_count(&rb) == 4);
    assert(ring_buffer_overwrites(&rb) == 0);
    assert(ring_buffer_produced(&rb) == 6);

    uint32_t expect[] = {2, 3, 4, 5};
    uint32_t seq = 0;
    for (int i = 0; i < 4; ++i) {
        assert(ring_buffer_pop_seq(&rb, &v, &seq) && v == expect[i] && seq == (uint32_t)(i + 2));
    }
}

static void test_steady_state_overwrite_counts(void) {
    uint32_t slots[10] = {0};
    uint32_t seqs[10] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 10, sizeof(uint32_t));

    // 连续写 100 个，容量 10：应覆盖 90 个，保留最后 10 个。
    for (uint32_t i = 0; i < 100; ++i) {
        bool fresh = ring_buffer_push(&rb, i, &i);
        assert(fresh == (i < 10));
    }
    assert(ring_buffer_count(&rb) == 10);
    assert(ring_buffer_overwrites(&rb) == 90);
    assert(rb.pushed == 100);
    assert(rb.popped == 0);
    assert(ring_buffer_produced(&rb) == 100);

    uint32_t v, seq;
    for (uint32_t i = 90; i < 100; ++i) {
        assert(ring_buffer_pop_seq(&rb, &v, &seq) && v == i && seq == i);
    }
    assert(rb.popped == 10);
}

typedef struct {
    uint32_t marker;
    uint8_t payload[640];
} test_slot_t;

static void test_slot_size_memcpy(void) {
    test_slot_t slots[2];
    memset(slots, 0, sizeof(slots));
    uint32_t seqs[2] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 2, sizeof(test_slot_t));

    test_slot_t in;
    memset(&in, 0xA5, sizeof(in));
    in.marker = 7;
    assert(ring_buffer_push(&rb, 42, &in));

    test_slot_t out;
    uint32_t seq = 0;
    memset(&out, 0, sizeof(out));
    assert(ring_buffer_pop_seq(&rb, &out, &seq));
    assert(seq == 42);
    assert(out.marker == 7);
    assert(out.payload[0] == 0xA5 && out.payload[639] == 0xA5);
}

static void test_reset_clears_data_and_counters(void) {
    uint32_t slots[2] = {0};
    uint32_t seqs[2] = {0};
    ring_buffer_t rb;
    ring_buffer_init(&rb, slots, seqs, 2, sizeof(uint32_t));

    uint32_t v = 1;
    ring_buffer_push(&rb, 0, &v);
    ring_buffer_push(&rb, 1, &v);
    ring_buffer_push(&rb, 2, &v);  // 覆盖一次
    assert(ring_buffer_overwrites(&rb) == 1);
    assert(ring_buffer_produced(&rb) == 3);

    ring_buffer_reset(&rb);
    assert(ring_buffer_count(&rb) == 0);
    assert(ring_buffer_overwrites(&rb) == 0);
    assert(ring_buffer_produced(&rb) == 0);
    assert(rb.pushed == 0 && rb.popped == 0);
    assert(!ring_buffer_pop(&rb, &v));

    // 复位后序号从 0 重新开始，仍可正常写入。
    v = 42;
    assert(ring_buffer_push(&rb, 0, &v));
    uint32_t seq = 9;
    assert(ring_buffer_pop_seq(&rb, &v, &seq) && v == 42 && seq == 0);
}

int main(void) {
    test_empty_and_basic_order();
    test_overwrite_drops_oldest();
    test_wraparound_after_partial_drain();
    test_steady_state_overwrite_counts();
    test_slot_size_memcpy();
    test_reset_clears_data_and_counters();
    printf("test_ring_buffer: OK\n");
    return 0;
}
