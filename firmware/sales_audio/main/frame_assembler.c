#include "frame_assembler.h"

// 序号比较按有符号差值做，允许 32 位回绕（0xFFFFFFFF → 0）。
// 假设滞后不超过 2^31 帧（50 fps 下约 497 天），常开会话远达不到。
static bool seq_after(uint32_t a, uint32_t b) {
    return (int32_t)(a - b) > 0;
}

void frame_assembler_init(frame_assembler_t *fa, uint32_t start_seq) {
    if (!fa) return;
    fa->next_seq = start_seq;
    fa->gap_frames = 0;
    fa->gap_events = 0;
    fa->in_gap = false;
}

fa_result_t frame_assembler_next(frame_assembler_t *fa, bool has_frame,
                                 uint32_t head_seq, uint32_t produced) {
    if (!fa) return FA_NONE;

    // 防御：环头比期望还旧只可能是消费者漏了出队。重同步到环头，
    // 宁可重复一帧也不要永久卡死。正常路径不会走到这里。
    if (has_frame && (int32_t)(head_seq - fa->next_seq) < 0) {
        fa->next_seq = head_seq;
    }

    if (has_frame && head_seq == fa->next_seq) {
        fa->next_seq++;
        fa->in_gap = false;
        return FA_REAL;
    }

    if (seq_after(produced, fa->next_seq)) {
        if (!fa->in_gap) {
            fa->in_gap = true;
            fa->gap_events++;
        }
        fa->gap_frames++;
        fa->next_seq++;
        return FA_SILENCE;
    }

    return FA_NONE;
}

bool frame_assembler_pending(const frame_assembler_t *fa, uint32_t produced) {
    return fa && seq_after(produced, fa->next_seq);
}
