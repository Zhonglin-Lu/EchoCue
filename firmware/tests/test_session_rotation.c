// 主机单测：会话轮转边界（5 分钟 = 15000 帧 = 30 片 × 500 帧）。
#include <assert.h>
#include <stdint.h>
#include <stdio.h>

#include "session_rotation.h"

static void test_exact_boundary(void) {
    session_turn_t turn;
    session_turn_init(&turn, 15000);

    assert(session_turn_remaining(&turn) == 15000);

    // 30 片正好 15000 帧，每一片都不需要提前轮转。
    for (int slice = 0; slice < 30; ++slice) {
        assert(!session_turn_must_rotate(&turn, 500));
        assert(session_turn_commit(&turn, 500));
    }
    assert(turn.used == 15000);
    assert(turn.total == 15000);
    assert(session_turn_remaining(&turn) == 0);

    // 第 31 片必须轮转。
    assert(session_turn_must_rotate(&turn, 500));
    // 越界提交被拒绝，状态不变。
    assert(!session_turn_commit(&turn, 500));
    assert(turn.used == 15000 && turn.total == 15000);

    session_turn_rollover(&turn);
    assert(turn.sessions == 1);
    assert(turn.used == 0);
    assert(turn.total == 15000);
    assert(session_turn_remaining(&turn) == 15000);
    assert(!session_turn_must_rotate(&turn, 500));
}

static void test_partial_slice_and_remaining(void) {
    session_turn_t turn;
    session_turn_init(&turn, 100);

    assert(!session_turn_must_rotate(&turn, 50));
    assert(session_turn_commit(&turn, 50));
    assert(session_turn_remaining(&turn) == 50);

    // 恰好填满：允许，不轮转。
    assert(!session_turn_must_rotate(&turn, 50));
    assert(session_turn_commit(&turn, 50));
    assert(session_turn_remaining(&turn) == 0);

    // 再多 1 帧就必须先轮转。
    assert(session_turn_must_rotate(&turn, 1));
}

static void test_oversized_slice(void) {
    session_turn_t turn;
    session_turn_init(&turn, 100);
    // 单片大于上限：提交被拒，must_rotate 为真。
    assert(session_turn_must_rotate(&turn, 101));
    assert(!session_turn_commit(&turn, 101));
    assert(turn.used == 0 && turn.total == 0);
}

static void test_zero_limit_disables_rotation(void) {
    session_turn_t turn;
    session_turn_init(&turn, 0);
    assert(session_turn_remaining(&turn) == UINT32_MAX);
    assert(!session_turn_must_rotate(&turn, 100000));
    assert(session_turn_commit(&turn, 100000));
    assert(turn.used == 100000);
    session_turn_rollover(&turn);
    assert(turn.sessions == 1 && turn.used == 0 && turn.total == 100000);
}

static void test_rollover_keeps_totals(void) {
    session_turn_t turn;
    session_turn_init(&turn, 1000);
    assert(session_turn_commit(&turn, 1000));
    session_turn_rollover(&turn);
    assert(session_turn_commit(&turn, 600));
    assert(turn.sessions == 1);
    assert(turn.used == 600);
    assert(turn.total == 1600);
    assert(session_turn_remaining(&turn) == 400);
}

int main(void) {
    test_exact_boundary();
    test_partial_slice_and_remaining();
    test_oversized_slice();
    test_zero_limit_disables_rotation();
    test_rollover_keeps_totals();
    printf("test_session_rotation: OK\n");
    return 0;
}
