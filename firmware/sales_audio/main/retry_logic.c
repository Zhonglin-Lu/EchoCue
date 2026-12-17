#include "retry_logic.h"

retry_plan_t retry_plan(retry_stage_t stage, retry_error_t error,
                        unsigned failed_attempt) {
    retry_plan_t plan = { false, 0 };
    if (stage != RETRY_STAGE_OPEN && stage != RETRY_STAGE_FINISH) return plan;
    if (error != RETRY_ERR_IO) return plan;
    if (failed_attempt >= RETRY_LOGIC_MAX_ATTEMPTS) return plan;

    static const unsigned backoff[RETRY_LOGIC_MAX_ATTEMPTS] = { 200, 500, 1000 };
    plan.retry = true;
    plan.backoff_ms = backoff[failed_attempt];
    return plan;
}

retry_giveup_t retry_giveup(retry_stage_t stage, retry_error_t error,
                            bool continuous, bool has_data, bool capture_done,
                            bool at_boundary) {
    if (stage == RETRY_STAGE_FINISH) {
        // 轮转边界：常开放弃本会话并继续；其余情况（含最终 finish）结束会话。
        if (at_boundary && continuous) return RETRY_GIVEUP_ABORT_CONTINUE;
        return RETRY_GIVEUP_END_SESSION;
    }

    if (error == RETRY_ERR_NOREPLAY) {
        // 片体已发/写坏，无法重放：普通录音失败，常开放弃会话后继续。
        return continuous ? RETRY_GIVEUP_ABORT_CONTINUE : RETRY_GIVEUP_FAIL_CAPTURE;
    }

    if (!continuous) return RETRY_GIVEUP_FAIL_CAPTURE;
    if (has_data) return RETRY_GIVEUP_ABORT_CONTINUE;
    if (capture_done) return RETRY_GIVEUP_FAIL_CAPTURE;
    return RETRY_GIVEUP_WAIT;
}
