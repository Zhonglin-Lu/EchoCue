// 主机单测：常开模式的纯决策（轮询/延后响铃/页面优先级）。
// 编译运行见 firmware/tests/run_host_tests.sh。
#include <assert.h>
#include <stdio.h>

#include "probe_logic.h"

static void test_poll_allowed(void) {
    // 只读取“是否录音/是否常开”，不看屏幕或时间。
    assert(probe_logic_poll_allowed(false, false));  // 空闲
    assert(probe_logic_poll_allowed(false, true));   // 常开但未在录
    assert(!probe_logic_poll_allowed(true, false));  // 普通录音：跳过
    assert(probe_logic_poll_allowed(true, true));    // 常开录音：继续轮询
}

static void test_defer_chime(void) {
    assert(!probe_logic_defer_chime(false));  // 非录音：立即响
    assert(probe_logic_defer_chime(true));    // 录音中（普通/常开）：延后
}

static void test_view_precedence(void) {
    // 录音中优先级最高：常开录音即使有提醒也停在 CONTINUOUS，
    // 提醒由状态页覆盖层呈现，不切走录音界面。
    assert(probe_logic_view(true, true, false) == PROBE_VIEW_CONTINUOUS);
    assert(probe_logic_view(true, true, true) == PROBE_VIEW_CONTINUOUS);
    assert(probe_logic_view(true, false, false) == PROBE_VIEW_RECORDING);
    assert(probe_logic_view(true, false, true) == PROBE_VIEW_RECORDING);

    // 空闲时才让提醒页优先于普通页。
    assert(probe_logic_view(false, false, true) == PROBE_VIEW_REMINDER);
    assert(probe_logic_view(false, true, true) == PROBE_VIEW_REMINDER);
    assert(probe_logic_view(false, false, false) == PROBE_VIEW_NORMAL);
    assert(probe_logic_view(false, true, false) == PROBE_VIEW_NORMAL);
}

int main(void) {
    test_poll_allowed();
    test_defer_chime();
    test_view_precedence();
    printf("test_probe_logic: OK\n");
    return 0;
}
