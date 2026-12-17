#!/usr/bin/env bash
# 主机单测：只覆盖纯逻辑（环形缓冲 / 会话轮转 / 常开决策），不需要 ESP-IDF。
#
# 用法：
#   bash firmware/tests/run_host_tests.sh
# 依赖：gcc（Windows 可用 Git Bash + mingw-w64 的 gcc，或 WSL）。
set -euo pipefail

cd "$(dirname "$0")"
CC=${CC:-gcc}
CFLAGS="-std=c11 -Wall -Wextra -Werror -O2 -UNDEBUG -I../sales_audio/main"
mkdir -p build

$CC $CFLAGS test_ring_buffer.c ../sales_audio/main/ring_buffer.c -o build/test_ring_buffer
$CC $CFLAGS test_frame_assembler.c ../sales_audio/main/frame_assembler.c \
    ../sales_audio/main/ring_buffer.c -o build/test_frame_assembler
$CC $CFLAGS test_session_rotation.c ../sales_audio/main/session_rotation.c -o build/test_session_rotation
$CC $CFLAGS test_probe_logic.c ../sales_audio/main/probe_logic.c -o build/test_probe_logic
$CC $CFLAGS test_retry_logic.c ../sales_audio/main/retry_logic.c -o build/test_retry_logic
$CC $CFLAGS test_transfer_timing.c ../sales_audio/main/transfer_timing.c -o build/test_transfer_timing
$CC $CFLAGS test_feature_flags.c ../sales_audio/main/feature_flags.c -o build/test_feature_flags
$CC $CFLAGS sim_ring_drops.c ../sales_audio/main/ring_buffer.c -o build/sim_ring_drops

./build/test_ring_buffer
./build/test_frame_assembler
./build/test_session_rotation
./build/test_probe_logic
./build/test_retry_logic
./build/test_transfer_timing
./build/test_feature_flags
./build/sim_ring_drops
echo "host tests: all passed"
