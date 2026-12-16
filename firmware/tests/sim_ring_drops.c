// 主机侧仿真：常开录音在“上传阻塞 / 5 分钟轮转 finish”下的丢帧代价。
//
// 模型与假设（全部显式，改这里即可重跑）：
//   * 采集 50 帧/秒，每帧 640 B（20 ms），10 秒片 = 500 帧 = 320,000 B；
//   * 上传正常时每片结束等 100 ms 的 204，恢复后按 500 帧/秒消费
//     （10 倍实时，约 320 kB/s 应用层；这是唯一的外部假设）；
//   * 阻塞期间上传完全不消费，采集继续；缓冲满时 ring_buffer 覆盖最旧帧；
//   * 恢复时间 = 阻塞结束到环形缓冲重新变空的毫秒数。
//
// 只依赖 ring_buffer.c，不涉及固件、网络或 ESP-IDF。
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ring_buffer.h"

enum {
    FPS = 50,
    FRAME_BYTES = 640,
    SLICE_FRAMES = 500,       // 10 秒
    TICK_MS = 20,
    NORMAL_ACK_MS = 100,      // 每片 204 等待
    BLOCK_START_MS = 12000,   // 在第二片中途注入阻塞
};

typedef struct {
    uint8_t pcm[FRAME_BYTES];
} sim_frame_t;

typedef struct {
    uint32_t overwrites;
    uint32_t lost_frames;
    uint32_t max_ring;
    uint32_t recovery_ms;
    uint32_t slices;
    uint32_t finishes;
} sim_result_t;

typedef struct {
    unsigned capacity;
    unsigned block_ms;
    unsigned drain_fps;
    unsigned finish_ms;
    unsigned seconds;
} sim_cfg_t;

static sim_result_t simulate(const sim_cfg_t *cfg) {
    sim_result_t out = {0};
    ring_buffer_t rb;
    sim_frame_t *slots = calloc(cfg->capacity, sizeof(sim_frame_t));
    uint32_t *seqs = calloc(cfg->capacity, sizeof(uint32_t));
    if (!slots || !seqs) {
        fprintf(stderr, "calloc failed\n");
        exit(1);
    }
    ring_buffer_init(&rb, slots, seqs, cfg->capacity, sizeof(sim_frame_t));

    const uint32_t block_start = BLOCK_START_MS;
    const uint32_t block_end = block_start + cfg->block_ms;
    // seconds > 0 是轮转/敏感性长跑；否则是单次阻塞实验。
    const uint32_t total_ms = cfg->seconds ? cfg->seconds * 1000u : block_end + 20000u;
    const uint32_t ack_ticks = NORMAL_ACK_MS / TICK_MS;
    const uint32_t finish_ticks = cfg->finish_ms / TICK_MS;
    const uint32_t drain_per_tick = cfg->drain_fps / FPS;

    uint32_t in_slice = 0;
    uint32_t ack_left = 0;
    bool recovered = false;

    for (uint32_t t = 0; t < total_ms; t += TICK_MS) {
        sim_frame_t frame;
        memset(&frame, (int)(t / TICK_MS), sizeof(frame));
        ring_buffer_push(&rb, t / TICK_MS, &frame);

        const bool blocked = cfg->block_ms && t >= block_start && t < block_end;
        if (!blocked) {
            if (ack_left > 0) {
                --ack_left;
            } else {
                uint32_t budget = drain_per_tick;
                sim_frame_t sink;
                while (budget-- > 0 && in_slice < SLICE_FRAMES &&
                       ring_buffer_pop(&rb, &sink)) {
                    if (++in_slice == SLICE_FRAMES) {
                        in_slice = 0;
                        ++out.slices;
                        if (finish_ticks && (out.slices % 30u) == 0) {
                            ++out.finishes;
                            ack_left = finish_ticks;
                        } else {
                            ack_left = ack_ticks;
                        }
                        break;
                    }
                }
            }
        }

        size_t count = ring_buffer_count(&rb);
        if (count > out.max_ring) out.max_ring = (uint32_t)count;

        if (cfg->block_ms && !recovered && t >= block_end && count == 0) {
            out.recovery_ms = t + TICK_MS - block_end;
            recovered = true;
        }
    }

    out.overwrites = ring_buffer_overwrites(&rb);
    out.lost_frames = out.overwrites;
    free(slots);
    free(seqs);
    return out;
}

static double lost_seconds(const sim_result_t *r) {
    return (double)r->lost_frames / (double)FPS;
}

static void print_block_row(unsigned block_ms, const sim_result_t rows[3]) {
    printf("| %.1f s |", (double)block_ms / 1000.0);
    for (int i = 0; i < 3; ++i) {
        printf(" %u / %.2f s / %u ms |", rows[i].overwrites,
               lost_seconds(&rows[i]), rows[i].recovery_ms);
    }
    printf("\n");
}

static void block_matrix(void) {
    static const unsigned blocks[] = {500, 1000, 2000, 5000, 10000, 30000};
    static const unsigned caps[] = {32, 48, 64};

    printf("\n### 1) 外部阻塞（恢复后 500 帧/秒，正常片 ACK 100 ms）\n\n");
    printf("| 阻塞 | 32 帧 覆盖/丢失/恢复 | 48 帧 覆盖/丢失/恢复 | 64 帧 覆盖/丢失/恢复 |\n");
    printf("|---|---|---|---|\n");
    for (size_t b = 0; b < sizeof(blocks) / sizeof(blocks[0]); ++b) {
        sim_result_t rows[3];
        for (int i = 0; i < 3; ++i) {
            sim_cfg_t cfg = {caps[i], blocks[b], 500, 0, 0};
            rows[i] = simulate(&cfg);
        }
        print_block_row(blocks[b], rows);
    }

    printf("\n### 2) 5 分钟轮转 finish 阻塞（每 30 片一次，跑 30 分钟 = 6 次）\n\n");
    printf("| 缓冲 | finish 100 ms 覆盖/峰值 | finish 200 ms | finish 300 ms |\n");
    printf("|---|---|---|---|\n");
    static const unsigned finishes[] = {100, 200, 300};
    for (int i = 0; i < 3; ++i) {
        printf("| %u 帧 |", caps[i]);
        for (int f = 0; f < 3; ++f) {
            sim_cfg_t cfg = {caps[i], 0, 500, finishes[f], 1800};
            sim_result_t r = simulate(&cfg);
            printf(" %u / %u 帧 |", r.overwrites, r.max_ring);
        }
        printf("\n");
    }

    printf("\n### 3) 敏感性：上传只能维持 1 倍实时（50 帧/秒）\n\n");
    printf("| 缓冲 | 30 分钟普通片 ACK（100 ms） | 30 分钟含每 5 分钟 finish 300 ms |\n");
    printf("|---|---|---|\n");
    for (int i = 0; i < 3; ++i) {
        sim_cfg_t plain = {caps[i], 0, 50, 0, 1800};
        sim_cfg_t rotated = {caps[i], 0, 50, 300, 1800};
        sim_result_t a = simulate(&plain);
        sim_result_t b = simulate(&rotated);
        printf("| %u 帧 | 覆盖 %u（%.1f s），峰值 %u | 覆盖 %u（%.1f s），峰值 %u |\n",
               caps[i], a.overwrites, lost_seconds(&a), a.max_ring,
               b.overwrites, lost_seconds(&b), b.max_ring);
    }
}

static void requirements(void) {
    static const unsigned blocks[] = {5000, 10000, 30000};
    printf("\n### 4) 扛住断网需要的缓冲字节（按码率算，含当前 64 帧=40,960 B 对照）\n\n");
    printf("| 断网 | PCM 16 kHz/16 bit | IMA ADPCM 4 bit | Opus 16 kbps |\n");
    printf("|---|---|---|---|\n");
    for (size_t i = 0; i < sizeof(blocks) / sizeof(blocks[0]); ++i) {
        double sec = blocks[i] / 1000.0;
        printf("| %.0f s | %.0f B | %.0f B | %.0f B |\n", sec,
               sec * 32000.0, sec * 8000.0, sec * 2000.0);
    }
    printf("\n当前 64 帧 = 64 x 640 = 40,960 B，PCM 只能覆盖 %.2f s。\n",
           40960.0 / 32000.0);
}

int main(void) {
    printf("假设：50 帧/秒、640 B/帧、10 s 片（500 帧/320,000 B）、"
           "正常片 ACK 100 ms、恢复后 500 帧/秒（10 倍实时）。\n");
    block_matrix();
    requirements();
    printf("\nsim_ring_drops: OK\n");
    return 0;
}
