#pragma once

#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

enum {
    SAMPLE_RATE = 16000,
    FRAME_SAMPLES = 320,
    FRAMES_PER_SECOND = 50,
    FRAMES_PER_SLICE = 500,
    MAX_SECONDS = 1800,
    BUFFER_FRAMES = 24,
};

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
    QueueHandle_t frames;
    char id[25];
    unsigned duration;
    unsigned gain;
    bool alc;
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
    atomic_uint queue_drops;
} probe_session_t;

extern probe_config_t probe_config;
extern probe_session_t probe_session;
extern char probe_device[13];
void probe_fail(probe_error_t error);
void probe_upload_task(void *arg);

// 供轮询 / 响铃任务读取，不暴露内部静态量。
bool probe_wifi_ok(void);
bool probe_recording(void);
