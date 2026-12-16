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

// 普通 record 1..1800：整段单会话，180 片 × 500 帧 = 90000 帧也不轮转。
static void test_normal_recording_never_rotates(void) {
    session_turn_t turn;
    session_turn_init_mode(&turn, false, 15000);
    assert(turn.limit == 0);
    assert(session_turn_remaining(&turn) == UINT32_MAX);

    for (int slice = 0; slice < 180; ++slice) {
        assert(!session_turn_must_rotate(&turn, 500));
        assert(session_turn_commit(&turn, 500));
    }
    assert(turn.used == 90000);
    assert(turn.sessions == 0);
    // 第 181 片（正常不会发生）也不得触发轮转或拒绝。
    assert(!session_turn_must_rotate(&turn, 500));
    assert(session_turn_commit(&turn, 500));
}

// 常开 cont=1：30 片（15000 帧 = 5 分钟）后必须轮转。
static void test_continuous_recording_rotates_at_boundary(void) {
    session_turn_t turn;
    session_turn_init_mode(&turn, true, 15000);
    assert(turn.limit == 15000);

    for (int slice = 0; slice < 30; ++slice) {
        assert(!session_turn_must_rotate(&turn, 500));
        assert(session_turn_commit(&turn, 500));
    }
    assert(session_turn_must_rotate(&turn, 500));

    session_turn_rollover(&turn);
    assert(turn.sessions == 1);
    assert(turn.used == 0);
    assert(!session_turn_must_rotate(&turn, 500));
}

// 停止时机 1：正好停在 500 帧片边界，finish 只声明已提交的 30 片。
static void test_finish_plan_stop_at_boundary(void) {
    session_turn_t turn;
    session_turn_init_mode(&turn, false, 15000);
    for (int slice = 0; slice < 30; ++slice) assert(session_turn_commit(&turn, 500));

    session_finish_t plan = session_finish_plan(30, turn.used, 500);
    assert(plan.valid);
    assert(plan.count == 30);
    assert(plan.frames == 15000);
    // 服务器契约：最后一个片至少 1 帧。
    assert(plan.frames > (plan.count - 1) * 500);
    assert(plan.frames <= plan.count * 500);
}

// 停止时机 2：停在片中间，最后一个片 237 帧，count 必须把它算进去。
static void test_finish_plan_stop_mid_slice(void) {
    session_turn_t turn;
    session_turn_init_mode(&turn, false, 15000);
    for (int slice = 0; slice < 30; ++slice) assert(session_turn_commit(&turn, 500));
    assert(session_turn_commit(&turn, 237));

    session_finish_t plan = session_finish_plan(31, turn.used, 500);
    assert(plan.valid);
    assert(plan.count == 31);
    assert(plan.frames == 15237);
}

// 0 帧片不得计入 count：空会话、误计空片、0 帧提交都必须被挡住。
static void test_finish_plan_rejects_zero_frame_slice(void) {
    assert(!session_finish_plan(0, 0, 500).valid);
    assert(!session_finish_plan(1, 0, 500).valid);
    // 31 片却只有 15000 帧 = 第 31 片是 0 帧，服务器会 400/409。
    assert(!session_finish_plan(31, 15000, 500).valid);

    // 180 片普通录音的合法边界不受影响。
    session_finish_t full = session_finish_plan(180, 90000, 500);
    assert(full.valid && full.count == 180 && full.frames == 90000);

    session_turn_t turn;
    session_turn_init(&turn, 15000);
    assert(!session_turn_commit(&turn, 0));
    assert(turn.used == 0 && turn.total == 0);
}

int main(void) {
    test_exact_boundary();
    test_partial_slice_and_remaining();
    test_oversized_slice();
    test_zero_limit_disables_rotation();
    test_rollover_keeps_totals();
    test_normal_recording_never_rotates();
    test_continuous_recording_rotates_at_boundary();
    test_finish_plan_stop_at_boundary();
    test_finish_plan_stop_mid_slice();
    test_finish_plan_rejects_zero_frame_slice();
    printf("test_session_rotation: OK\n");
    return 0;
}
