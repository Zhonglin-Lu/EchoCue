#include "session_rotation.h"

void session_turn_init(session_turn_t *turn, uint32_t limit) {
    if (!turn) return;
    turn->limit = limit;
    turn->used = 0;
    turn->sessions = 0;
    turn->total = 0;
}

void session_turn_init_mode(session_turn_t *turn, bool rotate, uint32_t limit) {
    // 普通录音保持单会话：limit=0 让 must_rotate 恒为 false、commit 永不拒绝。
    session_turn_init(turn, rotate ? limit : 0);
}

uint32_t session_turn_remaining(const session_turn_t *turn) {
    if (!turn) return 0;
    if (turn->limit == 0) return UINT32_MAX;
    return turn->used < turn->limit ? turn->limit - turn->used : 0;
}

bool session_turn_must_rotate(const session_turn_t *turn, uint32_t upcoming) {
    if (!turn || turn->limit == 0) return false;
    // 用剩余量比较，避免 used + upcoming 在 uint32 上溢出。
    return upcoming > session_turn_remaining(turn);
}

bool session_turn_commit(session_turn_t *turn, uint32_t frames) {
    if (!turn) return false;
    // 0 帧片不计入会话：它不能出现在 finish 的 count 里。
    if (frames == 0) return false;
    if (turn->limit != 0 && frames > session_turn_remaining(turn)) return false;
    turn->used += frames;
    turn->total += frames;
    return true;
}

session_finish_t session_finish_plan(uint32_t slices, uint32_t frames,
                                     uint32_t slice_frames) {
    session_finish_t plan = { slices, frames, false };
    if (slices == 0 || frames == 0 || slice_frames == 0) return plan;
    if (frames <= slices * slice_frames &&
        frames > (slices - 1) * slice_frames) {
        plan.valid = true;
    }
    return plan;
}

void session_turn_rollover(session_turn_t *turn) {
    if (!turn) return;
    turn->sessions++;
    turn->used = 0;
}
