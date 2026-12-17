// 主机单测：上传重试/退避/放弃决策。
#include <assert.h>
#include <stdio.h>

#include "retry_logic.h"

static void test_retry_plan(void) {
    // 首次失败后 3 次重试：200/500/1000 ms。
    assert(retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, 0).retry);
    assert(retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, 0).backoff_ms == 200);
    assert(retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, 1).backoff_ms == 500);
    assert(retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, 2).backoff_ms == 1000);
    // 第 3 次重试也失败（failed_attempt==3）后放弃。
    assert(!retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, 3).retry);

    assert(retry_plan(RETRY_STAGE_FINISH, RETRY_ERR_IO, 0).backoff_ms == 200);
    assert(retry_plan(RETRY_STAGE_FINISH, RETRY_ERR_IO, 2).backoff_ms == 1000);
    assert(!retry_plan(RETRY_STAGE_FINISH, RETRY_ERR_IO, 3).retry);

    // 片体不可重放：任何一次都不重试。
    assert(!retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, 0).retry);
    assert(!retry_plan(RETRY_STAGE_FINISH, RETRY_ERR_NOREPLAY, 0).retry);
    assert(retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, 0).backoff_ms == 0);
}

static void test_giveup_open(void) {
    // 普通录音：结束采集。
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_IO, false, false, false, false) ==
           RETRY_GIVEUP_FAIL_CAPTURE);
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_IO, false, true, true, false) ==
           RETRY_GIVEUP_FAIL_CAPTURE);

    // 常开：当前会话已有数据 -> 放弃会话继续。
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_IO, true, true, false, false) ==
           RETRY_GIVEUP_ABORT_CONTINUE);
    // 常开：无数据但采集已停 -> 放弃采集。
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_IO, true, false, true, false) ==
           RETRY_GIVEUP_FAIL_CAPTURE);
    // 常开：无数据、采集还在跑 -> 等 500 ms 再试。
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_IO, true, false, false, false) ==
           RETRY_GIVEUP_WAIT);

    // 片体不可重放：普通失败，常开放弃会话继续。
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, false, true, false, false) ==
           RETRY_GIVEUP_FAIL_CAPTURE);
    assert(retry_giveup(RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, true, true, false, false) ==
           RETRY_GIVEUP_ABORT_CONTINUE);
}

static void test_giveup_finish(void) {
    // 轮转边界：常开放弃会话继续。
    assert(retry_giveup(RETRY_STAGE_FINISH, RETRY_ERR_IO, true, true, false, true) ==
           RETRY_GIVEUP_ABORT_CONTINUE);
    // 最终 finish（含普通录音）：结束会话，不换新 id。
    assert(retry_giveup(RETRY_STAGE_FINISH, RETRY_ERR_IO, true, true, true, false) ==
           RETRY_GIVEUP_END_SESSION);
    assert(retry_giveup(RETRY_STAGE_FINISH, RETRY_ERR_IO, false, true, true, false) ==
           RETRY_GIVEUP_END_SESSION);
    // 防御：普通录音不应在边界调用，这里按结束会话处理。
    assert(retry_giveup(RETRY_STAGE_FINISH, RETRY_ERR_IO, false, true, false, true) ==
           RETRY_GIVEUP_END_SESSION);
}

int main(void) {
    test_retry_plan();
    test_giveup_open();
    test_giveup_finish();
    printf("test_retry_logic: OK\n");
    return 0;
}
