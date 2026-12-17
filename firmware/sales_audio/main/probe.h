#pragma once

#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdatomic.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "frame_assembler.h"
#include "feature_flags.h"
#include "ring_buffer.h"

enum {
    SAMPLE_RATE = 16000,
    FRAME_SAMPLES = 320,
    FRAMES_PER_SECOND = 50,
    FRAMES_PER_SLICE = 500,
    MAX_SECONDS = 1800,
    // 连续收音的环形缓冲：64 帧 × 640 B = 40 KB = 1.28 s。
    // 无 PSRAM，缓冲再大就会挤压 Wi-Fi/HTTP；当日志显示 heap 余量充足时可再调。
    RING_FRAMES = 64,
    // 会话轮转：5 分钟 = 15000 帧 = 30 片 × 10 s。
    SESSION_SECONDS = 300,
    SESSION_FRAMES = SESSION_SECONDS * FRAMES_PER_SECOND,
    UPLOAD_RETRY_ATTEMPTS = 3,
};

// 会话轮转开关：1 = 只有常开（cont=1）会话按 5 分钟轮转；
// 0 = 所有会话都轮转（仅调试用）。普通 record 1..1800 始终单会话 180 片。
#ifndef SESSION_ROTATE_CONTINUOUS_ONLY
#define SESSION_ROTATE_CONTINUOUS_ONLY 1
#endif

typedef struct {
    char host[22];  // IPv4:port
    char key[65];
    char ssid[33];
    char password[65];
} probe_config_t;

typedef struct {
    int16_t samples[FRAME_SAMPLES];
} audio_frame_t;

typedef enum {
    PROBE_OK, PROBE_CODEC, PROBE_I2S, PROBE_DMA, PROBE_QUEUE, PROBE_HTTP, PROBE_EMPTY
} probe_error_t;

typedef struct {
    ring_buffer_t frames;   // 满时覆盖最旧帧，不再让采集失败
    char id[25];
    unsigned duration;
    unsigned gain;
    bool alc;
    bool continuous;        // 常开录音：采集不设时长上限
    atomic_bool stop;
    atomic_bool capture_done;
    atomic_bool upload_done;
    atomic_uint error;
    atomic_uint captured;
    atomic_uint uploaded;
    atomic_uint peak;
    atomic_uint clipped;
    atomic_uint full_scale;
    atomic_uint rms;
    atomic_uint overruns;
    atomic_uint read_errors;
    atomic_uint ring_overwrites;   // 缓冲满被覆盖的最旧帧数
    atomic_uint session_rotations; // 会话轮转次数（5 分钟边界 + 异常重建）
    atomic_uint session_aborts;    // 网络异常放弃上传会话的次数（采集不停）
} probe_session_t;

extern probe_config_t probe_config;
extern probe_session_t probe_session;
extern char probe_device[13];
void probe_fail(probe_error_t error);
void probe_upload_task(void *arg);

// 环形缓冲的临界区封装：生产者是采集任务，消费者是上传任务。
bool probe_ring_push(uint32_t seq, const audio_frame_t *frame);
// 取下一帧：真实帧返回 FA_REAL，缺口返回 FA_SILENCE（调用方填零），
// 缺口超过上限返回 FA_SKIP（已跳到环头，调用方记日志后继续）。
// 决策与出队在同一个临界区里完成，避免“读头/出队”之间被覆盖。
fa_result_t probe_ring_take(frame_assembler_t *assembler, audio_frame_t *frame);
size_t probe_ring_count(void);
uint32_t probe_ring_produced(void);
uint32_t probe_ring_overwrites(void);
void probe_ring_reset(void);

// 缺口统计：跨整个采集会话累加；每片另有 SLICE_DONE gap_frames。
uint32_t probe_gap_frames(void);
uint32_t probe_gap_events(void);
uint32_t probe_skip_frames(void);
uint32_t probe_skip_events(void);
void probe_gap_reset(void);

// 当前上传会话 id 与轮转。轮转只在上传任务里调用。
void probe_session_id(char *out, size_t capacity);
void probe_rotate_session(const char *reason);

// 供轮询 / 响铃任务读取，不暴露内部静态量。
bool probe_wifi_ok(void);
bool probe_recording(void);
// 常开模式（cont 1）且正在采集。普通录音返回 false。
bool probe_recording_continuous(void);
// 网络计时诊断（串口 timing 1 打开，默认关闭）。关闭时上传路径只多一次 atomic_load。
bool probe_timing_enabled(void);
void probe_timing_set(bool on);

// 软回退特性开关：默认 FEATURE_ALL_MASK（当前行为）。
// 串口命令 feat 查看；feat <name> 0/1 单独设置。
unsigned probe_features(void);
bool probe_feature_enabled(unsigned flag);
// 未知 flag 返回 false，状态不变。
bool probe_feature_set(unsigned flag, bool on);
