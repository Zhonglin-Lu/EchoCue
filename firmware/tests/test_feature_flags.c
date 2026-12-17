// 软回退特性开关的纯逻辑用例：默认全开、逐项关/开、未知输入。
#include "feature_flags.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

static void test_default_all_on(void) {
    unsigned mask = FEATURE_ALL_MASK;
    assert(feature_flag_get(mask, FEATURE_ROTATION));
    assert(feature_flag_get(mask, FEATURE_GAP_SKIP));
    assert(feature_flag_get(mask, FEATURE_POLL_WHILE_RECORDING));
    assert(feature_flag_get(mask, FEATURE_SCREEN_ALWAYS_ON));
    assert(feature_flag_get(mask, FEATURE_CHIME_RETRY));
    assert(feature_flag_count() == 5);
}

static void test_names(void) {
    assert(feature_flag_by_name("rotate") == FEATURE_ROTATION);
    assert(feature_flag_by_name("gap_skip") == FEATURE_GAP_SKIP);
    assert(feature_flag_by_name("poll_rec") == FEATURE_POLL_WHILE_RECORDING);
    assert(feature_flag_by_name("screen_on") == FEATURE_SCREEN_ALWAYS_ON);
    assert(feature_flag_by_name("chime_retry") == FEATURE_CHIME_RETRY);
    assert(feature_flag_by_name("nope") == 0);
    assert(feature_flag_by_name("") == 0);
    assert(feature_flag_by_name(NULL) == 0);
    assert(strcmp(feature_flag_name(FEATURE_ROTATION), "rotate") == 0);
    assert(strcmp(feature_flag_name(0), "?") == 0);
    assert(strcmp(feature_flag_name(1u << 7), "?") == 0);
}

static void test_apply_each_off_on(void) {
    for (unsigned i = 0; i < feature_flag_count(); ++i) {
        unsigned flag = feature_flag_at(i);
        unsigned off = feature_mask_apply(FEATURE_ALL_MASK, flag, false);
        assert(!feature_flag_get(off, flag));
        // 只关一项，其它项保持开启。
        for (unsigned j = 0; j < feature_flag_count(); ++j) {
            unsigned other = feature_flag_at(j);
            if (other != flag) assert(feature_flag_get(off, other));
        }
        unsigned on = feature_mask_apply(off, flag, true);
        assert(on == FEATURE_ALL_MASK);
    }
}

static void test_unknown_flag_noop(void) {
    assert(feature_mask_apply(FEATURE_ALL_MASK, 0, false) == FEATURE_ALL_MASK);
    assert(feature_mask_apply(FEATURE_ALL_MASK, 1u << 9, false) == FEATURE_ALL_MASK);
    assert(!feature_flag_known(0));
    assert(!feature_flag_known(1u << 9));
    assert(feature_flag_known(FEATURE_ROTATION));
    assert(feature_flag_at(feature_flag_count()) == 0);
}

static void test_independent_combinations(void) {
    unsigned mask = FEATURE_ALL_MASK;
    mask = feature_mask_apply(mask, FEATURE_ROTATION, false);
    mask = feature_mask_apply(mask, FEATURE_GAP_SKIP, false);
    assert(!feature_flag_get(mask, FEATURE_ROTATION));
    assert(!feature_flag_get(mask, FEATURE_GAP_SKIP));
    assert(feature_flag_get(mask, FEATURE_POLL_WHILE_RECORDING));
    assert(feature_flag_get(mask, FEATURE_SCREEN_ALWAYS_ON));
    assert(feature_flag_get(mask, FEATURE_CHIME_RETRY));

    mask = feature_mask_apply(mask, FEATURE_ROTATION, true);
    assert(feature_flag_get(mask, FEATURE_ROTATION));
    assert(!feature_flag_get(mask, FEATURE_GAP_SKIP));
}

int main(void) {
    test_default_all_on();
    test_names();
    test_apply_each_off_on();
    test_unknown_flag_noop();
    test_independent_combinations();
    puts("test_feature_flags: OK");
    return 0;
}
