#include "ring_buffer.h"

#include <string.h>

static bool ring_ready(const ring_buffer_t *rb) {
    return rb && rb->slots && rb->seqs && rb->capacity && rb->slot_size;
}

void ring_buffer_init(ring_buffer_t *rb, void *storage, uint32_t *seqs,
                      size_t capacity, size_t slot_size) {
    if (!rb) return;
    rb->slots = (uint8_t *)storage;
    rb->seqs = seqs;
    rb->capacity = capacity;
    rb->slot_size = slot_size;
    rb->head = 0;
    rb->count = 0;
    rb->pushed = 0;
    rb->popped = 0;
    rb->overwritten = 0;
    rb->produced = 0;
}

bool ring_buffer_push(ring_buffer_t *rb, uint32_t seq, const void *slot) {
    if (!ring_ready(rb) || !slot) return false;

    bool overwrote = false;
    if (rb->count == rb->capacity) {
        // 满：淘汰最旧，head 前移，count 保持不变后再写入。
        rb->head = (rb->head + 1) % rb->capacity;
        rb->count--;
        rb->overwritten++;
        overwrote = true;
    }

    size_t tail = (rb->head + rb->count) % rb->capacity;
    rb->seqs[tail] = seq;
    memcpy(rb->slots + tail * rb->slot_size, slot, rb->slot_size);
    rb->count++;
    rb->pushed++;
    rb->produced = seq + 1;
    return !overwrote;
}

bool ring_buffer_pop(ring_buffer_t *rb, void *slot) {
    return ring_buffer_pop_seq(rb, slot, NULL);
}

bool ring_buffer_pop_seq(ring_buffer_t *rb, void *slot, uint32_t *seq) {
    if (!ring_ready(rb) || !slot || rb->count == 0) return false;

    if (seq) *seq = rb->seqs[rb->head];
    memcpy(slot, rb->slots + rb->head * rb->slot_size, rb->slot_size);
    rb->head = (rb->head + 1) % rb->capacity;
    rb->count--;
    rb->popped++;
    return true;
}

bool ring_buffer_peek(const ring_buffer_t *rb, void *slot) {
    if (!ring_ready(rb) || !slot || rb->count == 0) return false;
    memcpy(slot, rb->slots + rb->head * rb->slot_size, rb->slot_size);
    return true;
}

bool ring_buffer_peek_seq(const ring_buffer_t *rb, uint32_t *seq) {
    if (!ring_ready(rb) || !seq || rb->count == 0) return false;
    *seq = rb->seqs[rb->head];
    return true;
}

size_t ring_buffer_count(const ring_buffer_t *rb) {
    return rb ? rb->count : 0;
}

size_t ring_buffer_capacity(const ring_buffer_t *rb) {
    return rb ? rb->capacity : 0;
}

uint32_t ring_buffer_overwrites(const ring_buffer_t *rb) {
    return rb ? rb->overwritten : 0;
}

uint32_t ring_buffer_produced(const ring_buffer_t *rb) {
    return rb ? rb->produced : 0;
}

void ring_buffer_reset(ring_buffer_t *rb) {
    if (!rb) return;
    rb->head = 0;
    rb->count = 0;
    rb->pushed = 0;
    rb->popped = 0;
    rb->overwritten = 0;
    rb->produced = 0;
}
