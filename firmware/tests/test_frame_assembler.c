// 主机单测：环满丢最旧帧后，frame_assembler 把缺口补成静音，
// 保证每片始终 500 帧、静音落在正确位置、gap_frames/gap_events 正确。
//
// 覆盖：中间丢 1 帧、连续丢 10 帧、整片全丢，外加两段独立缺口的事件计数。
// 编译运行见 firmware/tests/run_host_tests.sh。
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "frame_assembler.h"
#include "ring_buffer.h"

enum { FRAME_BYTES = 640, SLICE_FRAMES = 500 };

typedef struct {
    ring_buffer_t rb;
    uint8_t *slots;
    uint32_t *seqs;
    uint8_t sink[FRAME_BYTES];
    frame_assembler_t fa;
} harness_t;

static void h_init(harness_t *h, size_t capacity, uint32_t start_seq) {
    memset(h, 0, sizeof(*h));
    h->slots = calloc(capacity, FRAME_BYTES);
    h->seqs = calloc(capacity, sizeof(uint32_t));
    assert(h->slots && h->seqs);
    ring_buffer_init(&h->rb, h->slots, h->seqs, capacity, FRAME_BYTES);
    frame_assembler_init(&h->fa, start_seq);
}

static void h_free(harness_t *h) {
    free(h->slots);
    free(h->seqs);
    h->slots = NULL;
    h->seqs = NULL;
}

// 模拟生产者连续推 seq = 0..count-1，容量不足时由环形缓冲覆盖最旧帧。
static void h_produce(harness_t *h, uint32_t from, uint32_t to) {
    for (uint32_t seq = from; seq < to; ++seq) {
        memset(h->sink, (int)(seq & 0xFF), FRAME_BYTES);
        ring_buffer_push(&h->rb, seq, h->sink);
    }
}

// 与固件 probe_ring_take 相同的决策顺序：同一时刻读 has/head/produced。
static fa_result_t h_take(harness_t *h) {
    bool has = ring_buffer_count(&h->rb) > 0;
    uint32_t head = 0;
    if (has) ring_buffer_peek_seq(&h->rb, &head);
    fa_result_t r = frame_assembler_next(&h->fa, has, head, ring_buffer_produced(&h->rb));
    if (r == FA_REAL) ring_buffer_pop(&h->rb, h->sink);
    return r;
}

static void test_wait_when_empty(void) {
    harness_t h;
    h_init(&h, 4, 0);
    assert(h_take(&h) == FA_NONE);
    assert(!frame_assembler_pending(&h.fa, 0));
    h_free(&h);
}

// 场景 1：中间丢 1 帧（seq 5），前面 0..4 已输出，后面 6..9 仍在环里。
static void test_middle_drop_one(void) {
    harness_t h;
    h_init(&h, 4, 5);
    h_produce(&h, 0, 10);  // 容量 4，最终保留 6..9，seq 5 被覆盖

    assert(ring_buffer_overwrites(&h.rb) == 6);
    assert(ring_buffer_count(&h.rb) == 4);

    fa_result_t r[5];
    for (int i = 0; i < 5; ++i) r[i] = h_take(&h);

    assert(r[0] == FA_SILENCE);  // 第 5 帧原位置补静音
    for (int i = 1; i < 5; ++i) assert(r[i] == FA_REAL);
    assert(h.fa.gap_frames == 1);
    assert(h.fa.gap_events == 1);
    assert(h.fa.next_seq == 10);
    assert(h_take(&h) == FA_NONE);
    h_free(&h);
}

// 场景 2：连续丢 10 帧（seq 5..14），随后 15..19 仍是真实帧。
static void test_middle_drop_ten(void) {
    harness_t h;
    h_init(&h, 5, 5);
    h_produce(&h, 0, 20);  // 容量 5，最终保留 15..19

    assert(ring_buffer_overwrites(&h.rb) == 15);

    int silence = 0;
    for (int i = 0; i < 10; ++i) {
        assert(h_take(&h) == FA_SILENCE);
        ++silence;
    }
    for (int i = 0; i < 5; ++i) assert(h_take(&h) == FA_REAL);

    assert(silence == 10);
    assert(h.fa.gap_frames == 10);
    assert(h.fa.gap_events == 1);
    assert(h.fa.next_seq == 20);
    h_free(&h);
}

// 场景 3：整片 500 帧全丢，第二片 500 帧完好；两片都必须输出 500 帧。
static void test_whole_slice_lost(void) {
    harness_t h;
    h_init(&h, 500, 0);
    frame_assembler_set_max_gap(&h.fa, 0);  // 本用例验证“不限制时仍可整片补静音”
    h_produce(&h, 0, 1000);  // 容量 500，最终保留 500..999，前 500 帧全被覆盖

    assert(ring_buffer_overwrites(&h.rb) == 500);

    unsigned slice_frames[2] = {0, 0};
    unsigned slice_gap[2] = {0, 0};
    for (uint32_t i = 0; i < 1000; ++i) {
        unsigned slice = i / SLICE_FRAMES;
        fa_result_t r = h_take(&h);
        assert(r != FA_NONE);
        ++slice_frames[slice];
        if (r == FA_SILENCE) ++slice_gap[slice];
    }

    assert(slice_frames[0] == SLICE_FRAMES && slice_frames[1] == SLICE_FRAMES);
    assert(slice_gap[0] == SLICE_FRAMES);  // 第一片 500 帧全静音
    assert(slice_gap[1] == 0);             // 第二片全真实
    assert(h.fa.gap_frames == 500);
    assert(h.fa.gap_events == 1);
    assert(h.fa.next_seq == 1000);
    assert(h_take(&h) == FA_NONE);         // 环已空、序号已追平
    h_free(&h);
}

// 附加：两段独立缺口，gap_events 应计 2 次而不是 1 次。
static void test_two_separate_gaps(void) {
    harness_t h;
    h_init(&h, 4, 0);
    h_produce(&h, 0, 4);
    assert(h_take(&h) == FA_REAL);  // 0
    assert(h_take(&h) == FA_REAL);  // 1

    h_produce(&h, 4, 8);            // 覆盖 2、3
    for (int i = 0; i < 2; ++i) assert(h_take(&h) == FA_SILENCE);
    for (int i = 0; i < 4; ++i) assert(h_take(&h) == FA_REAL);  // 4..7
    assert(h.fa.gap_events == 1);

    h_produce(&h, 8, 12);
    assert(h_take(&h) == FA_REAL);  // 8
    assert(h_take(&h) == FA_REAL);  // 9
    h_produce(&h, 12, 16);          // 覆盖 10、11
    for (int i = 0; i < 2; ++i) assert(h_take(&h) == FA_SILENCE);
    for (int i = 0; i < 4; ++i) assert(h_take(&h) == FA_REAL);  // 12..15

    assert(h.fa.gap_frames == 4);
    assert(h.fa.gap_events == 2);
    h_free(&h);
}

// 序号回绕：0xFFFFFFFF → 0 时，`next < produced` 会失效，必须按有符号差值判断。
static void test_sequence_wrap(void) {
    // 1) 最后一帧 0xFFFFFFFF 丢失，produced 已回绕到 0：应补 1 帧静音。
    frame_assembler_t fa;
    frame_assembler_init(&fa, 0xFFFFFFFFu);
    assert(frame_assembler_pending(&fa, 0));
    assert(frame_assembler_next(&fa, false, 0, 0) == FA_SILENCE);
    assert(fa.next_seq == 0 && fa.gap_frames == 1 && fa.gap_events == 1);
    // 回绕后的 seq 0 在环头，应作为真实帧输出。
    assert(frame_assembler_next(&fa, true, 0, 1) == FA_REAL);
    assert(fa.next_seq == 1);
    assert(!frame_assembler_pending(&fa, 1));

    // 2) 跨回绕连续丢 3 帧：0xFFFFFFFE、0xFFFFFFFF、0。
    frame_assembler_init(&fa, 0xFFFFFFFEu);
    assert(frame_assembler_next(&fa, false, 0, 1) == FA_SILENCE);
    assert(frame_assembler_next(&fa, false, 0, 1) == FA_SILENCE);
    assert(frame_assembler_next(&fa, false, 0, 1) == FA_SILENCE);
    assert(fa.next_seq == 1);
    assert(fa.gap_frames == 3);
    assert(fa.gap_events == 1);
    assert(!frame_assembler_pending(&fa, 1));
}

// 缺口上限：不超过阈值时照旧补静音。
static void test_gap_below_cap_fills(void) {
    harness_t h;
    h_init(&h, 4, 0);
    frame_assembler_set_max_gap(&h.fa, 10);
    h_produce(&h, 10, 14);  // 环里只有 10..13；0..9 已丢

    for (int i = 0; i < 10; ++i) assert(h_take(&h) == FA_SILENCE);
    for (int i = 0; i < 4; ++i) assert(h_take(&h) == FA_REAL);

    assert(h.fa.gap_frames == 10);
    assert(h.fa.gap_events == 1);
    assert(h.fa.skip_frames == 0);
    assert(h.fa.skip_events == 0);
    assert(h.fa.next_seq == 14);
    h_free(&h);
}

// 缺口超过阈值：跳段，不补静音；后续真实帧仍然可用、不被覆盖。
static void test_gap_above_cap_skips(void) {
    harness_t h;
    h_init(&h, 4, 0);
    frame_assembler_set_max_gap(&h.fa, 10);
    h_produce(&h, 11, 15);  // 环里 11..14；0..10 已丢，缺口 11 > 10

    assert(h_take(&h) == FA_SKIP);
    assert(h.fa.last_skip_from == 0);
    assert(h.fa.last_skip_frames == 11);
    assert(h.fa.skip_frames == 11);
    assert(h.fa.skip_events == 1);
    assert(h.fa.gap_frames == 0);
    assert(h.fa.next_seq == 11);

    // 跳段后 11..14 仍是真实帧，没有被静音或覆盖。
    for (int i = 0; i < 4; ++i) assert(h_take(&h) == FA_REAL);
    assert(h.fa.next_seq == 15);
    assert(h.fa.gap_frames == 0);
    assert(h.fa.skip_events == 1);
    h_free(&h);
}

// 环已空、produced 已跑远：同样按上限跳段，不逐帧发静音。
static void test_gap_above_cap_when_empty(void) {
    frame_assembler_t fa;
    frame_assembler_init(&fa, 0);
    frame_assembler_set_max_gap(&fa, 10);

    assert(frame_assembler_next(&fa, false, 0, 11) == FA_SKIP);
    assert(fa.next_seq == 11);
    assert(fa.skip_frames == 11);
    assert(fa.skip_events == 1);
    assert(frame_assembler_next(&fa, false, 0, 11) == FA_NONE);
}

// 默认阈值就是 150 帧（3 s @ 50 fps），待产品确认。
static void test_default_cap(void) {
    frame_assembler_t fa;
    frame_assembler_init(&fa, 0);
    assert(FRAME_ASSEMBLER_DEFAULT_MAX_GAP == 150);
    assert(fa.max_gap_frames == 150);
}

int main(void) {
    test_wait_when_empty();
    test_middle_drop_one();
    test_middle_drop_ten();
    test_whole_slice_lost();
    test_two_separate_gaps();
    test_sequence_wrap();
    test_gap_below_cap_fills();
    test_gap_above_cap_skips();
    test_gap_above_cap_when_empty();
    test_default_cap();
    printf("test_frame_assembler: OK\n");
    return 0;
}
