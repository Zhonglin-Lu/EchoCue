#include "probe.h"
#include "remind.h"
#include "probe_logic.h"

#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "bsp_audio.h"
#include "bsp_battery.h"
#include "bsp_button.h"
#include "bsp_display.h"
#include "bsp_pins.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_check.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"
#include "lvgl.h"
#include "nvs.h"
#include "nvs_flash.h"

// 中文子集字库（lv_font_conv 生成，见 main/font_cn_*.c）。14 / 20 两档。
LV_FONT_DECLARE(font_cn_14);
LV_FONT_DECLARE(font_cn_20);

static const char *TAG = "audio_probe";
static const char *const errors[] = {
    "none", "codec", "i2s-read", "i2s-overrun", "queue-full", "upload", "empty"
};
probe_config_t probe_config;
probe_session_t probe_session;
char probe_device[13];

static atomic_bool wifi_ready;
static bool wifi_started;
static atomic_bool active;        // 主循环写，采集/响铃/轮询任务读
static bool have_result;
static unsigned gain_db = 18;
static bool alc_enabled = true;
static unsigned min_free;
static unsigned min_largest;
static unsigned queue_high;
static TaskHandle_t capture_task_handle;
static TaskHandle_t upload_task_handle;
static QueueHandle_t buttons;

// 连续收音：环形缓冲存储与临界区。64 帧 × 640 B = 40 KB 静态 BSS，
// 另加 64 × 4 B 帧序号，供消费者发现缺口并补静音。
// 上传任务只在这块缓冲上消费，满了由采集侧覆盖最旧帧，不再让会话失败。
static audio_frame_t s_ring_slots[RING_FRAMES];
static uint32_t s_ring_seqs[RING_FRAMES];
static portMUX_TYPE s_ring_lock = portMUX_INITIALIZER_UNLOCKED;
static portMUX_TYPE s_id_lock = portMUX_INITIALIZER_UNLOCKED;
static atomic_bool continuous_mode;   // 串口 cont 1 打开，默认关闭；轮询任务会读
static atomic_bool timing_enabled;  // 串口 timing 1 打开，默认关闭
// 软回退开关：默认全开 = 当前行为；串口 feat <name> 0 可逐项退回 12/16 基线。
static atomic_uint features = FEATURE_ALL_MASK;

typedef struct {
    bsp_btn_t button;
    bsp_btn_ev_t kind;
    int64_t at_us;
} button_event_t;

static lv_obj_t *status_left;
static lv_obj_t *status_right;
static lv_obj_t *card;
static lv_obj_t *accent;
static lv_obj_t *headline;
static lv_obj_t *details;
static lv_obj_t *hint;

// 按键回执：状态页上/下键与短按 OK 本来无事可做，必须给一次可见反馈，
// 否则用户只会认为"键坏了"。
static char key_toast[40];
static int64_t key_toast_until;

static void show_key_toast(const char *text) {
    snprintf(key_toast, sizeof(key_toast), "%s", text);
    key_toast_until = esp_timer_get_time() + 1500000;
}

static int show_battery = -1;
static int show_mv = -1;
static bool screen_on = true;
static bool cont_screen_lit;  // 常开录音时屏幕保持低亮度常亮
static int64_t wake_until_us;
static int64_t start_us;

// ---- 待办 / 提醒页面状态 ----
typedef enum { PAGE_STATUS, PAGE_CONFIRM, PAGE_REQUEST, PAGE_REMINDER } page_t;
static unsigned confirm_index;
static unsigned request_index;
static unsigned candidate_index;

// ---- 提示音 ----
static SemaphoreHandle_t audio_mutex;   // 串行化 capture 与响铃对 codec 的使用
static TaskHandle_t chime_task_handle;
static atomic_bool chime_busy;
static atomic_bool chime_stop;
static atomic_bool chime_playing;  // 只有真正出声时才允许按键打断
// 提示音失败后的重试间隔：避免 codec 持续失败时热循环刷屏/耗电。
enum { CHIME_RETRY_DELAY_US = 30 * 1000 * 1000 };
static int64_t chime_retry_at_us;

bool probe_wifi_ok(void) { return atomic_load(&wifi_ready); }
bool probe_recording(void) { return active; }
bool probe_recording_continuous(void) { return active && continuous_mode; }
bool probe_timing_enabled(void) { return atomic_load(&timing_enabled); }
void probe_timing_set(bool on) { atomic_store(&timing_enabled, on); }

unsigned probe_features(void) { return atomic_load(&features); }
bool probe_feature_enabled(unsigned flag) {
    return feature_flag_get(probe_features(), flag);
}

bool probe_feature_set(unsigned flag, bool on) {
    if (!feature_flag_known(flag)) {
        ESP_LOGE(TAG, "FEATURE_UNKNOWN flag=0x%X", flag);
        return false;
    }
    unsigned old = probe_features();
    unsigned next = feature_mask_apply(old, flag, on);
    atomic_store(&features, next);
    ESP_LOGI(TAG, "FEATURE_SET name=%s value=%u mask=0x%X", feature_flag_name(flag),
             on ? 1u : 0u, next);
    // 关闭提示音失败重试时，解除已排队的 30 s 退避，让待响提醒立刻走旧语义。
    if (flag == FEATURE_CHIME_RETRY && !on) chime_retry_at_us = 0;
    return true;
}

// ---- 环形缓冲 / 会话 id 的临界区封装 ----
// ESP32-C3 是单核，但采集与上传两个任务会互相抢占；640 B 的 memcpy 必须
// 在临界区里完成，否则消费者可能读到写了一半的槽位。

bool probe_ring_push(uint32_t seq, const audio_frame_t *frame) {
    portENTER_CRITICAL(&s_ring_lock);
    bool fresh = ring_buffer_push(&probe_session.frames, seq, frame);
    portEXIT_CRITICAL(&s_ring_lock);
    return fresh;
}

fa_result_t probe_ring_take(frame_assembler_t *assembler, audio_frame_t *frame) {
    // 跳段开关关闭时等价 MAX_GAP=0：缺口再大也只补静音，不跳到环头。
    unsigned max_gap = probe_feature_enabled(FEATURE_GAP_SKIP)
                           ? (unsigned)FRAME_ASSEMBLER_DEFAULT_MAX_GAP
                           : 0u;
    bool keep_large_gap = false;
    uint32_t kept_gap = 0;
    portENTER_CRITICAL(&s_ring_lock);
    ring_buffer_t *rb = &probe_session.frames;
    bool has = rb->count > 0;
    uint32_t head = 0;
    if (has) ring_buffer_peek_seq(rb, &head);
    // 关闭跳段时，在新缺口起点记一次“大缺口仍补静音”，临界区外再打印。
    if (max_gap == 0 && !assembler->in_gap) {
        uint32_t gap = 0;
        if (has && (int32_t)(head - assembler->next_seq) > 0) {
            gap = head - assembler->next_seq;
        } else if (!has && (int32_t)(rb->produced - assembler->next_seq) > 0) {
            gap = rb->produced - assembler->next_seq;
        }
        if (gap > (uint32_t)FRAME_ASSEMBLER_DEFAULT_MAX_GAP) {
            keep_large_gap = true;
            kept_gap = gap;
        }
    }
    frame_assembler_set_max_gap(assembler, max_gap);
    fa_result_t result = frame_assembler_next(assembler, has, head, rb->produced);
    if (result == FA_REAL) ring_buffer_pop(rb, frame);
    portEXIT_CRITICAL(&s_ring_lock);
    if (keep_large_gap && result == FA_SILENCE) {
        ESP_LOGW(TAG, "GAP_KEEP frames=%u max_gap=0 reason=gap_skip_off", kept_gap);
    }
    return result;
}

size_t probe_ring_count(void) {
    portENTER_CRITICAL(&s_ring_lock);
    size_t count = ring_buffer_count(&probe_session.frames);
    portEXIT_CRITICAL(&s_ring_lock);
    return count;
}

uint32_t probe_ring_produced(void) {
    portENTER_CRITICAL(&s_ring_lock);
    uint32_t produced = ring_buffer_produced(&probe_session.frames);
    portEXIT_CRITICAL(&s_ring_lock);
    return produced;
}

uint32_t probe_ring_overwrites(void) {
    portENTER_CRITICAL(&s_ring_lock);
    uint32_t count = ring_buffer_overwrites(&probe_session.frames);
    portEXIT_CRITICAL(&s_ring_lock);
    return count;
}

void probe_ring_reset(void) {
    portENTER_CRITICAL(&s_ring_lock);
    ring_buffer_reset(&probe_session.frames);
    portEXIT_CRITICAL(&s_ring_lock);
}

void probe_session_id(char *out, size_t capacity) {
    if (!out || !capacity) return;
    portENTER_CRITICAL(&s_id_lock);
    snprintf(out, capacity, "%s", probe_session.id);
    portEXIT_CRITICAL(&s_id_lock);
}

void probe_rotate_session(const char *reason) {
    uint32_t random[3];
    char id[sizeof(probe_session.id)];
    esp_fill_random(random, sizeof(random));
    portENTER_CRITICAL(&s_id_lock);
    snprintf(probe_session.id, sizeof(probe_session.id), "%08lx%08lx%08lx",
             (unsigned long)random[0], (unsigned long)random[1], (unsigned long)random[2]);
    snprintf(id, sizeof(id), "%s", probe_session.id);
    portEXIT_CRITICAL(&s_id_lock);
    atomic_fetch_add(&probe_session.session_rotations, 1);
    ESP_LOGI(TAG, "SESSION_ROTATE id=%s reason=%s", id, reason ? reason : "?");
}

void probe_fail(probe_error_t error) {
    unsigned expected = PROBE_OK;
    atomic_compare_exchange_strong(&probe_session.error, &expected, error);
    atomic_store(&probe_session.stop, true);
}

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    (void)arg;
    if (base == WIFI_EVENT) {
        if (id == WIFI_EVENT_STA_DISCONNECTED) atomic_store(&wifi_ready, false);
        if (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED) {
            esp_wifi_connect();
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const ip_event_got_ip_t *ip = data;
        atomic_store(&wifi_ready, true);
        ESP_LOGI(TAG, "WIFI_READY " IPSTR, IP2STR(&ip->ip_info.ip));
    }
}

static esp_err_t start_wifi(void) {
    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop");
    if (!esp_netif_create_default_wifi_sta()) return ESP_ERR_NO_MEM;
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init), TAG, "wifi init");
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), TAG, "wifi storage");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL),
                        TAG, "wifi event");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL),
                        TAG, "IP event");
    wifi_config_t wifi = {0};
    memcpy(wifi.sta.ssid, probe_config.ssid, strlen(probe_config.ssid));
    memcpy(wifi.sta.password, probe_config.password, strlen(probe_config.password));
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "wifi mode");
    ESP_RETURN_ON_ERROR(esp_wifi_set_config(WIFI_IF_STA, &wifi), TAG, "wifi config");
    return esp_wifi_start();
}

static bool read_frame(audio_frame_t *frame) {
    size_t received = 0;
    esp_err_t err = bsp_audio_probe_read(frame, sizeof(*frame), &received, 80);
    if (err == ESP_OK && received == sizeof(*frame)) return true;
    atomic_fetch_add(&probe_session.read_errors, 1);
    ESP_LOGE(TAG, "I2S read %s bytes=%u", esp_err_to_name(err), (unsigned)received);
    probe_fail(PROBE_I2S);
    return false;
}

static bool prepare_codec(void) {
    esp_err_t err = bsp_audio_init();
    if (err == ESP_OK) err = bsp_audio_wake();
    if (err == ESP_OK) err = bsp_audio_set_format(SAMPLE_RATE, 16, 1);
    if (err == ESP_OK) err = bsp_audio_probe_gain(probe_session.gain, probe_session.alc);
    if (err == ESP_OK) return true;
    ESP_LOGE(TAG, "codec %s", esp_err_to_name(err));
    probe_fail(PROBE_CODEC);
    return false;
}

static void capture_session(void) {
    audio_frame_t frame;
    if (!prepare_codec()) return;
    // Flush initial DMA contents while the codec and gain settle.
    for (unsigned i = 0; i < 8; ++i) {
        if (!read_frame(&frame)) return;
    }
    uint32_t initial_overruns = bsp_audio_probe_overruns();
    uint64_t power = 0;
    unsigned peak = 0;
    unsigned near_clip = 0;
    unsigned full_scale = 0;
    // 常开模式下不设上限，直到长按 stop；普通录音仍受 duration 限制。
    uint32_t limit = probe_session.continuous ? UINT32_MAX
                                              : probe_session.duration * FRAMES_PER_SECOND;
    uint32_t next_overwrite_log = 0;
    for (uint32_t i = 0; i < limit && !atomic_load(&probe_session.stop); ++i) {
        if (!read_frame(&frame)) break;
        unsigned overruns = bsp_audio_probe_overruns() - initial_overruns;
        atomic_store(&probe_session.overruns, overruns);
        if (overruns) {
            probe_fail(PROBE_DMA);
            break;
        }
        for (unsigned j = 0; j < FRAME_SAMPLES; ++j) {
            int32_t sample = frame.samples[j];
            unsigned magnitude = sample < 0 ? -sample : sample;
            if (magnitude > peak) peak = magnitude;
            near_clip += magnitude >= 32700;
            full_scale += sample == INT16_MAX || sample == INT16_MIN;
            power += (uint32_t)(sample * sample);
        }
        // 缓冲满只丢最旧帧，绝不终止采集；计数用于判断链路是否长期跟不上。
        if (!probe_ring_push(i, &frame)) {
            uint32_t dropped = probe_ring_overwrites();
            atomic_store(&probe_session.ring_overwrites, dropped);
            if (dropped >= next_overwrite_log) {
                ESP_LOGW(TAG, "RING_OVERWRITE dropped=%u heap=%u", (unsigned)dropped,
                         (unsigned)esp_get_free_heap_size());
                next_overwrite_log = dropped + FRAMES_PER_SECOND;  // 最多每秒一行
            }
        }
        atomic_store(&probe_session.captured, i + 1);
        atomic_store(&probe_session.peak, peak);
        atomic_store(&probe_session.clipped, near_clip);
        atomic_store(&probe_session.full_scale, full_scale);
        if ((i + 1) % FRAMES_PER_SECOND == 0) {
            atomic_store(&probe_session.rms, (unsigned)sqrt((double)power / SAMPLE_RATE));
            power = 0;
        }
    }
}

static void capture_task(void *arg) {
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        // 与提示音互斥：bsp_audio 要求格式/休眠/唤醒与 PCM 读写串行。
        if (audio_mutex) xSemaphoreTake(audio_mutex, portMAX_DELAY);
        capture_session();
        if (bsp_audio_sleep() != ESP_OK) probe_fail(PROBE_CODEC);
        if (audio_mutex) xSemaphoreGive(audio_mutex);
        atomic_store(&probe_session.capture_done, true);
    }
}

// ---- 提示音：代码生成的 1 kHz / 1.25 kHz 双音，不引入音频文件 ----

enum {
    CHIME_TONE_SAMPLES = 1920,  // 120 ms @ 16 kHz
    CHIME_GAP_SAMPLES = 1280,   // 80 ms
    CHIME_TOTAL_SAMPLES = CHIME_TONE_SAMPLES * 2 + CHIME_GAP_SAMPLES,
    CHIME_CHUNK_SAMPLES = 320,  // 20 ms：检查停止标志的粒度
    CHIME_RAMP_SAMPLES = 80,    // 5 ms 淡入淡出，避免爆音
};

static int16_t chime_sample(unsigned n) {
    unsigned seg;
    unsigned freq;
    if (n < CHIME_TONE_SAMPLES) {
        seg = n;
        freq = 1000;
    } else if (n < CHIME_TONE_SAMPLES + CHIME_GAP_SAMPLES) {
        return 0;
    } else {
        seg = n - CHIME_TONE_SAMPLES - CHIME_GAP_SAMPLES;
        freq = 1250;
    }
    unsigned envelope = 1000;
    if (seg < CHIME_RAMP_SAMPLES) {
        envelope = seg * 1000 / CHIME_RAMP_SAMPLES;
    } else if (seg > CHIME_TONE_SAMPLES - CHIME_RAMP_SAMPLES) {
        envelope = (CHIME_TONE_SAMPLES - seg) * 1000 / CHIME_RAMP_SAMPLES;
    }
    double phase = 2.0 * 3.14159265358979 * (double)freq * (double)seg / (double)SAMPLE_RATE;
    return (int16_t)(sin(phase) * 11469.0 * (double)envelope / 1000.0);
}

static bool play_chime(void) {
    esp_err_t err = bsp_audio_init();
    if (err == ESP_OK) err = bsp_audio_wake();
    if (err == ESP_OK) err = bsp_audio_set_format(SAMPLE_RATE, 16, 1);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "CHIME_FAIL reason=codec err=%s", esp_err_to_name(err));
        bsp_audio_sleep();
        return false;
    }
    bsp_audio_set_volume(70);
    static int16_t chunk[CHIME_CHUNK_SAMPLES];
    unsigned played = 0;
    bool ok = true;
    for (unsigned n = 0; n < CHIME_TOTAL_SAMPLES && !atomic_load(&chime_stop);
         n += CHIME_CHUNK_SAMPLES) {
        unsigned count = CHIME_TOTAL_SAMPLES - n;
        if (count > CHIME_CHUNK_SAMPLES) count = CHIME_CHUNK_SAMPLES;
        for (unsigned i = 0; i < count; ++i) chunk[i] = chime_sample(n + i);
        esp_err_t write_error = bsp_audio_write(chunk, count * sizeof(int16_t));
        if (write_error != ESP_OK) {
            ESP_LOGE(TAG, "CHIME_FAIL reason=write at=%u err=%s", n,
                     esp_err_to_name(write_error));
            ok = false;
            break;
        }
        played += count;
    }
    if (ok) {
        ESP_LOGI(TAG, "CHIME_DONE samples=%u stopped=%u heap=%u", played,
                 (unsigned)atomic_load(&chime_stop), (unsigned)esp_get_free_heap_size());
    }
    bsp_audio_sleep();
    return ok;
}

static void chime_task(void *arg) {
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        // 常开录音中到点：屏幕先提示，提示音等录音结束再响。
        if (probe_logic_defer_chime(probe_recording())) {
            ESP_LOGI(TAG, "REMINDER_DEFERRED reason=recording");
            while (probe_recording()) vTaskDelay(pdMS_TO_TICKS(200));
        }
        remind_lock();
        int index = remind_store()->ringing;
        remind_unlock();
        if (audio_mutex) xSemaphoreTake(audio_mutex, portMAX_DELAY);
        atomic_store(&chime_playing, true);
        bool ok = play_chime();
        atomic_store(&chime_playing, false);
        if (audio_mutex) xSemaphoreGive(audio_mutex);
        atomic_store(&chime_busy, false);
        if (ok || !probe_feature_enabled(FEATURE_CHIME_RETRY)) {
            // 软回退 chime_retry=0：播放失败也按 12/16 旧语义标已响并 ACK。
            if (!ok) {
                ESP_LOGW(TAG, "CHIME_ACK_ON_FAIL index=%d reason=chime_retry_off", index);
            }
            remind_ring_done(index);
        } else {
            // 没听到声音就不算已响：保留 pending，30 s 后重试；不 ACK。
            chime_retry_at_us = esp_timer_get_time() + CHIME_RETRY_DELAY_US;
            remind_ring_retry(index);
        }
    }
}

static void serial_status(const char *kind) {
    unsigned heap = esp_get_free_heap_size();
    unsigned largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    char id[sizeof(probe_session.id)];
    probe_session_id(id, sizeof(id));
    ESP_LOGI(TAG, "%s id=%s wifi=%u pga=%u alc=%u frames=%u slices=%u peak=%u rms_1s=%u "
             "near_clip=%u full_scale=%u i2s_overrun=%u read_errors=%u ring_overwrites=%u "
             "gap_frames=%u gap_events=%u skip_frames=%u skip_events=%u ring_high=%u "
             "rotations=%u session_aborts=%u "
             "timing=%u features=0x%X heap=%u heap_min=%u largest=%u largest_min=%u "
             "battery=%d mv=%d error=%s",
             kind, id, atomic_load(&wifi_ready), gain_db, alc_enabled,
             atomic_load(&probe_session.captured), atomic_load(&probe_session.uploaded),
             atomic_load(&probe_session.peak), atomic_load(&probe_session.rms),
             atomic_load(&probe_session.clipped), atomic_load(&probe_session.full_scale),
             atomic_load(&probe_session.overruns), atomic_load(&probe_session.read_errors),
             atomic_load(&probe_session.ring_overwrites),
             probe_gap_frames(), probe_gap_events(), probe_skip_frames(), probe_skip_events(),
             queue_high,
             atomic_load(&probe_session.session_rotations),
             atomic_load(&probe_session.session_aborts),
             (unsigned)probe_timing_enabled(), probe_features(),
             heap, min_free, largest, min_largest,
             show_battery, show_mv, errors[atomic_load(&probe_session.error)]);
}

static void begin_session(unsigned seconds, bool continuous) {
    if (active) return;
    if (!atomic_load(&wifi_ready)) {
        ESP_LOGW(TAG, "Start blocked: Wi-Fi is not ready");
        return;
    }
    // 正在响的提示音立刻让路，录音优先。
    atomic_store(&chime_stop, true);
    uint32_t random[3];
    esp_fill_random(random, sizeof(random));
    portENTER_CRITICAL(&s_id_lock);
    snprintf(probe_session.id, sizeof(probe_session.id), "%08lx%08lx%08lx",
             (unsigned long)random[0], (unsigned long)random[1], (unsigned long)random[2]);
    portEXIT_CRITICAL(&s_id_lock);
    probe_session.duration = seconds;
    probe_session.gain = gain_db;
    probe_session.alc = alc_enabled;
    probe_session.continuous = continuous;
    probe_ring_reset();
    probe_gap_reset();
    atomic_store(&probe_session.stop, false);
    atomic_store(&probe_session.capture_done, false);
    atomic_store(&probe_session.upload_done, false);
    atomic_store(&probe_session.error, PROBE_OK);
    atomic_store(&probe_session.captured, 0);
    atomic_store(&probe_session.uploaded, 0);
    atomic_store(&probe_session.peak, 0);
    atomic_store(&probe_session.clipped, 0);
    atomic_store(&probe_session.full_scale, 0);
    atomic_store(&probe_session.rms, 0);
    atomic_store(&probe_session.overruns, 0);
    atomic_store(&probe_session.read_errors, 0);
    atomic_store(&probe_session.ring_overwrites, 0);
    atomic_store(&probe_session.session_rotations, 0);
    atomic_store(&probe_session.session_aborts, 0);
    start_us = esp_timer_get_time();
    min_free = esp_get_free_heap_size();
    min_largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    queue_high = 0;
    active = true;
    have_result = false;
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_LOGI(TAG, "SESSION_START continuous=%u seconds=%u", (unsigned)continuous, seconds);
    // 本次会话实际生效的软回退开关，便于回退当天对照日志。
    ESP_LOGI(TAG,
             "FEATURE_EFFECT rotate=%u gap_skip=%u poll_rec=%u screen_on=%u chime_retry=%u "
             "mask=0x%X",
             probe_feature_enabled(FEATURE_ROTATION) ? 1u : 0u,
             probe_feature_enabled(FEATURE_GAP_SKIP) ? 1u : 0u,
             probe_feature_enabled(FEATURE_POLL_WHILE_RECORDING) ? 1u : 0u,
             probe_feature_enabled(FEATURE_SCREEN_ALWAYS_ON) ? 1u : 0u,
             probe_feature_enabled(FEATURE_CHIME_RETRY) ? 1u : 0u, probe_features());
    serial_status("START");
    xTaskNotifyGive(upload_task_handle);
    xTaskNotifyGive(capture_task_handle);
}

static void wake_screen(void) {
    // 常亮开关关闭时，常开录音也走普通 10 秒熄屏，不降到 20%。
    bool dim = probe_feature_enabled(FEATURE_SCREEN_ALWAYS_ON) &&
               atomic_load(&continuous_mode) && atomic_load(&active);
    wake_until_us = esp_timer_get_time() + 10000000;
    if (!screen_on) {
        bsp_display_backlight(dim ? 20 : 60);
        screen_on = true;
    } else if (dim && !cont_screen_lit) {
        bsp_display_backlight(20);
    } else if (!dim && cont_screen_lit) {
        bsp_display_backlight(60);
    }
    cont_screen_lit = dim;
}

static void on_button(bsp_btn_t button, bsp_btn_ev_t event, void *user) {
    (void)user;
    // 这里跑在 esp_timer 任务里，只入队 + 打一行日志。绝不能在此读 ADC：
    // 与按键轮询共用同一把 oneshot 锁，曾导致按键回调整体失效。
    ESP_LOGI(TAG, "BTN_EV btn=%d ev=%d", (int)button, (int)event);
    if (event == BSP_BTN_PRESS || (button == BSP_BTN_OK && event == BSP_BTN_RELEASE)) {
        button_event_t input = {button, event, esp_timer_get_time()};
        xQueueSend(buttons, &input, 0);
    }
}

static void toggle_recording(void) {
    if (active) atomic_store(&probe_session.stop, true);
    else begin_session(MAX_SECONDS, continuous_mode);
}

// ---- 页面优先级与按键语义 ----

static page_t page_of(const todo_store_t *s) {
    // 决策抽到 probe_logic，主机可测；这里只做枚举到页面的映射。
    probe_view_t view = probe_logic_view(active, continuous_mode, s->ringing >= 0);
    if (view == PROBE_VIEW_REMINDER) return PAGE_REMINDER;
    if (view == PROBE_VIEW_CONTINUOUS || view == PROBE_VIEW_RECORDING) return PAGE_STATUS;
    if (s->request_count) return PAGE_REQUEST;
    if (s->confirm_count) return PAGE_CONFIRM;
    return PAGE_STATUS;
}

// request 的可选条目 = candidates[0..n-1] + 下标 n 的"放弃"项。
static void clamp_selection(const todo_store_t *s) {
    if (confirm_index >= s->confirm_count) confirm_index = 0;
    if (request_index >= s->request_count) request_index = 0;
    if (!s->request_count) {
        candidate_index = 0;
        return;
    }
    const todo_request_t *r = &s->request[request_index];
    unsigned last = r->candidate_count;
    if (candidate_index > last) candidate_index = last;
    if (r->time_unrecognized) candidate_index = last;  // 时间没听清：只能落在"放弃"
}

// 返回按键时所在的页面（拿不到锁返回 -1），供调用方决定要不要给"无事可做"的回执。
static int page_move(int delta) {
    if (!remind_trylock(50)) {
        ESP_LOGW(TAG, "UI_MOVE_LOCK_FAIL delta=%d", delta);
        return -1;  // 主循环里不做无界等待
    }
    const todo_store_t *s = remind_store();
    clamp_selection(s);
    page_t page = page_of(s);
    if (page == PAGE_REQUEST) {
        const todo_request_t *r = &s->request[request_index];
        unsigned last = r->candidate_count;
        if (delta < 0) {
            if (!r->time_unrecognized && candidate_index > 0) {
                candidate_index--;
            } else if (request_index > 0) {
                request_index--;
                candidate_index = 0xFFFF;  // 落到上一条的"放弃"项，由 clamp 修正
            }
        } else {
            if (!r->time_unrecognized && candidate_index < last) {
                candidate_index++;
            } else if (request_index + 1 < s->request_count) {
                request_index++;
                candidate_index = 0;
            }
        }
    } else if (page == PAGE_CONFIRM && s->confirm_count) {
        confirm_index = delta < 0 ? (confirm_index + s->confirm_count - 1) % s->confirm_count
                                  : (confirm_index + 1) % s->confirm_count;
    }
    clamp_selection(s);
    ESP_LOGI(TAG, "UI_MOVE delta=%d page=%d confirm=%u/%u request=%u/%u cand=%u/%u", delta,
             (int)page, confirm_index, s->confirm_count, request_index, s->request_count,
             candidate_index, s->request_count ? s->request[request_index].candidate_count : 0);
    remind_unlock();
    return (int)page;
}

// 返回这次短按是否真的作用在待确认 / 点选页上（状态页无事可做）。
static bool page_confirm(void) {
    char request_id[TODO_ID_LEN] = {0};
    char task_id[TODO_ID_LEN] = {0};
    int version = 0;
    bool dismiss = false;
    if (!remind_trylock(50)) return false;  // 主循环里不做无界等待
    const todo_store_t *s = remind_store();
    clamp_selection(s);
    page_t page = page_of(s);
    if (page == PAGE_REQUEST) {
        const todo_request_t *r = &s->request[request_index];
        snprintf(request_id, sizeof(request_id), "%s", r->request_id);
        if (r->time_unrecognized || candidate_index >= r->candidate_count) dismiss = true;
        else snprintf(task_id, sizeof(task_id), "%s", r->candidates[candidate_index].task_id);
    } else if (page == PAGE_CONFIRM) {
        const todo_confirm_t *c = &s->confirm[confirm_index];
        snprintf(task_id, sizeof(task_id), "%s", c->task_id);
        version = c->due_version;
    }
    remind_unlock();

    if (page == PAGE_REQUEST) {
        if (dismiss) {
            ESP_LOGI(TAG, "UI_DISMISS request=%s", request_id);
            remind_send_dismiss(request_id);
        } else {
            ESP_LOGI(TAG, "UI_CHOOSE request=%s task=%s", request_id, task_id);
            remind_send_choose(request_id, task_id);
        }
    } else if (page == PAGE_CONFIRM) {
        ESP_LOGI(TAG, "UI_CONFIRM task=%s due_version=%d", task_id, version);
        remind_send_confirm(task_id, version);
    }
    return page == PAGE_REQUEST || page == PAGE_CONFIRM;
}

static void poll_buttons(void) {
    static int64_t pressed_at;
    button_event_t input;
    while (xQueueReceive(buttons, &input, 0) == pdTRUE) {
        wake_screen();
        bool ok_press = input.button == BSP_BTN_OK && input.kind == BSP_BTN_PRESS;
        bool ok_release = input.button == BSP_BTN_OK && input.kind == BSP_BTN_RELEASE;
        if (ok_press) pressed_at = input.at_us;
        // 提醒页：任意按下立刻停铃。pressed_at 已记下，长按 OK 仍按原逻辑开/停录。
        if (input.kind == BSP_BTN_PRESS && atomic_load(&chime_playing)) {
            atomic_store(&chime_stop, true);
            continue;
        }
        if (input.button != BSP_BTN_OK) {
            if (input.kind == BSP_BTN_PRESS) {
                bool up = input.button == BSP_BTN_UP;
                if (page_move(up ? -1 : 1) == PAGE_STATUS)
                    show_key_toast(up ? "↑ 已收到，暂无待办" : "↓ 已收到，暂无待办");
            }
            continue;
        }
        if (ok_release) {
            if (pressed_at && input.at_us - pressed_at >= 1000000) {
                toggle_recording();
            } else if (pressed_at) {
                // 短按 OK：确认 / 选定；状态页上无事可做，给一次回执。
                if (!page_confirm()) show_key_toast("OK 已收到，暂无待办");
            }
            pressed_at = 0;
        }
    }
    if (pressed_at && esp_timer_get_time() - pressed_at >= 1000000) {
        toggle_recording();
        pressed_at = 0; // One action per hold, including when the screen was asleep.
    }
}

// ---- 屏幕回读（串口 shot 命令）----
// 借 LVGL 的刷屏事件把每一条像素带按行转成十六进制发到串口，主机侧拼成 PNG。
// 这台设备没有相机也没有截图通路，只有这样才能真正看见界面与中文渲染是否正确，
// 也才能产出开发截图（Task 8.2）。每行带校验和，串口日志穿插进来时主机能识别出坏行。
static lv_display_t *display;
static atomic_bool shot_active;
static unsigned shot_rows;

static void shot_write(const char *data, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        int n = usb_serial_jtag_write_bytes(data + sent, len - sent, pdMS_TO_TICKS(500));
        if (n <= 0) break;  // 主机没在读：丢弃这一行，主机侧靠行数与校验和发现缺行
        sent += (size_t)n;
    }
}

static void shot_send_row(int32_t y, int32_t x1, int32_t width, const uint16_t *row) {
    static char line[1200];
    static const char digits[] = "0123456789abcdef";
    unsigned sum = 0;
    for (int32_t i = 0; i < width; ++i) sum += row[i];
    int used = snprintf(line, sizeof(line), "SHOTROW %ld %ld %ld %04x ", (long)y, (long)x1,
                        (long)width, sum & 0xFFFF);
    if (used < 0 || used >= (int)sizeof(line)) return;
    for (int32_t i = 0; i < width && used + 5 < (int)sizeof(line); ++i) {
        uint16_t v = row[i];
        line[used++] = digits[v >> 12];
        line[used++] = digits[(v >> 8) & 0xF];
        line[used++] = digits[(v >> 4) & 0xF];
        line[used++] = digits[v & 0xF];
    }
    line[used++] = '\n';
    shot_write(line, (size_t)used);
}

static void shot_flush(lv_event_t *event) {
    if (!atomic_load(&shot_active)) return;
    lv_display_t *disp = lv_event_get_target(event);
    const lv_area_t *area = lv_event_get_param(event);
    lv_draw_buf_t *buf = lv_display_get_buf_active(disp);
    if (!area || !buf || !buf->data) return;
    int32_t width = lv_area_get_width(area);
    if (buf->header.stride < (uint32_t)width * sizeof(uint16_t)) return;
    for (int32_t y = area->y1; y <= area->y2; ++y) {
        const uint16_t *row = (const uint16_t *)(buf->data + (y - area->y1) * buf->header.stride);
        shot_send_row(y, area->x1, width, row);
        shot_rows++;
    }
}

static lv_obj_t *make_label(lv_obj_t *parent, int x, int y, int width, lv_text_align_t align,
                            const lv_font_t *font, uint32_t color) {
    lv_obj_t *label = lv_label_create(parent);
    lv_obj_set_width(label, width);
    lv_obj_set_style_text_align(label, align, 0);
    lv_obj_set_style_text_color(label, lv_color_hex(color), 0);
    lv_obj_set_style_text_font(label, font, 0);
    lv_obj_align(label, LV_ALIGN_TOP_LEFT, x, y);
    return label;
}

static void set_accent(uint32_t color) { lv_obj_set_style_bg_color(accent, lv_color_hex(color), 0); }

static void init_ui(void) {
    if (bsp_display_init() != ESP_OK) return;
    display = bsp_lvgl_init();
    if (!display || !bsp_lvgl_lock(100)) return;
    // 排在 BSP 的圆角遮罩回调之后注册，才能抓到遮罩后的最终像素。
    lv_display_add_event_cb(display, shot_flush, LV_EVENT_FLUSH_START, NULL);
    lv_obj_t *screen = lv_screen_active();
    lv_obj_set_style_bg_color(screen, lv_color_hex(0x0D141C), 0);
    lv_obj_set_style_bg_opa(screen, LV_OPA_COVER, 0);

    // 顶部状态栏：左网络、右电量。
    status_left = make_label(screen, 24, 22, 100, LV_TEXT_ALIGN_LEFT, &font_cn_14, 0x7E97A8);
    status_right = make_label(screen, 116, 22, 100, LV_TEXT_ALIGN_RIGHT, &font_cn_14, 0x7E97A8);

    // 中间内容卡片：把标题和正文框起来，状态色条一眼看出当前处于什么阶段。
    card = lv_obj_create(screen);
    lv_obj_set_size(card, 216, 200);
    lv_obj_align(card, LV_ALIGN_TOP_MID, 0, 54);
    lv_obj_set_style_bg_color(card, lv_color_hex(0x17222C), 0);
    lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(card, 20, 0);
    lv_obj_set_style_border_width(card, 1, 0);
    lv_obj_set_style_border_color(card, lv_color_hex(0x26384A), 0);
    lv_obj_set_style_pad_all(card, 0, 0);
    lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

    accent = lv_obj_create(card);
    lv_obj_set_size(accent, 176, 6);
    lv_obj_align(accent, LV_ALIGN_TOP_MID, 0, 14);
    lv_obj_set_style_bg_color(accent, lv_color_hex(0x4FC3A1), 0);
    lv_obj_set_style_bg_opa(accent, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(accent, 3, 0);
    lv_obj_set_style_border_width(accent, 0, 0);
    lv_obj_clear_flag(accent, LV_OBJ_FLAG_SCROLLABLE);

    headline = make_label(card, 8, 34, 200, LV_TEXT_ALIGN_CENTER, &font_cn_20, 0xF0F6FA);
    details = make_label(card, 8, 76, 200, LV_TEXT_ALIGN_CENTER, &font_cn_14, 0xD6E4EC);
    hint = make_label(screen, 16, 266, 208, LV_TEXT_ALIGN_CENTER, &font_cn_14, 0x8FA6B8);
    bsp_lvgl_unlock();
    bsp_display_backlight(60);
}

// 按 UTF-8 字符边界截断，超出部分用 "…" 代替，避免出现半个汉字。
static void clip_utf8(char *dst, size_t cap, const char *src, size_t budget) {
    if (strlen(src) <= budget) {
        snprintf(dst, cap, "%s", src);
        return;
    }
    size_t cut = budget;
    while (cut > 0 && ((unsigned char)src[cut] & 0xC0) == 0x80) --cut;
    if (cut + 4 > cap) cut = cap > 4 ? cap - 4 : 0;
    memcpy(dst, src, cut);
    dst[cut] = '\0';
    strncat(dst, "\xE2\x80\xA6", cap - cut - 1);
}

// 原来的录音状态页；常开时保持“常开录音中”并叠加到点提醒（不打断采集）。
static void render_status(bool ready, unsigned error, unsigned seconds, unsigned slices,
                          const todo_store_t *s) {
    static const char *const errors_cn[] = {
        "无", "编解码器故障", "I2S 读取失败", "I2S 溢出", "队列已满", "上传失败", "录音为空"
    };
    const todo_reminder_t *ring = NULL;
    if (active && continuous_mode && s && s->ringing >= 0 &&
        (unsigned)s->ringing < s->reminder_count)
        ring = &s->reminder[s->ringing];

    const char *title;
    if (active) {
        if (atomic_load(&probe_session.stop) || atomic_load(&probe_session.capture_done))
            title = "正在保存";
        else
            title = probe_logic_view(active, continuous_mode, ring != NULL) ==
                            PROBE_VIEW_CONTINUOUS ? "常开录音中" : "录音中";
    } else {
        title = have_result ? (error == PROBE_OK ? "已保存" : "录音失败")
                            : ready ? "就绪" : "等待 Wi-Fi";
    }
    lv_label_set_text(headline, title);

    if (ring) {
        char content[TODO_TEXT_LEN], due[TODO_DUE_LEN];
        clip_utf8(content, sizeof(content), ring->content, 54);
        clip_utf8(due, sizeof(due), ring->due, 22);
        lv_label_set_text_fmt(details, "提醒 %s\n%s", due[0] ? due : "到点", content);
        lv_label_set_text(hint, "录音继续 · 停止后响铃");
    } else {
        lv_label_set_text_fmt(details, "%02u:%02u    %u 片\n\n增益 %u dB    ALC %s",
                              seconds / 60, seconds % 60, slices, gain_db,
                              alc_enabled ? "开" : "关");
        lv_label_set_text(hint, active ? "长按 OK 停止" : !wifi_started ? "用 USB 配置 Wi-Fi" :
                          have_result && error ? errors_cn[error] : "长按 OK 录音");
    }
    lv_obj_set_style_text_color(headline, lv_color_hex(
        error ? 0xFF998B : ring ? 0xFFD08A : continuous_mode && active ? 0xFF9A8C :
        active ? 0xFFBB8C : 0xF0F6FA), 0);
    set_accent(error ? 0xFF8A7A : ring ? 0xFFC078 : continuous_mode && active ? 0xFF6B6B :
               active ? 0xFFB067 : ready ? 0x4FC3A1 : 0x7E97A8);
}

static void render_confirm(const todo_store_t *s) {
    const todo_confirm_t *c = &s->confirm[confirm_index];
    char content[TODO_TEXT_LEN], due[TODO_DUE_LEN];
    clip_utf8(content, sizeof(content), c->content, 84);
    clip_utf8(due, sizeof(due), c->due, 30);
    lv_label_set_text_fmt(headline, "待确认 %u/%u", confirm_index + 1, s->confirm_count);
    lv_label_set_text_fmt(details, "%s\n截止 %s", content, due[0] ? due : "未定");
    lv_label_set_text(hint, "OK 确认    ↑↓ 换一条");
    lv_obj_set_style_text_color(headline, lv_color_hex(0xF0F6FA), 0);
    set_accent(0x4FC3A1);
}

static void render_reminder(const todo_store_t *s) {
    char content[TODO_TEXT_LEN] = "";
    char due[TODO_DUE_LEN] = "";
    if (s->ringing >= 0 && (unsigned)s->ringing < s->reminder_count) {
        const todo_reminder_t *r = &s->reminder[s->ringing];
        clip_utf8(content, sizeof(content), r->content, 84);
        clip_utf8(due, sizeof(due), r->due, 30);
    }
    lv_label_set_text(headline, "提醒");
    lv_label_set_text_fmt(details, "%s\n截止 %s", content, due[0] ? due : "未定");
    lv_label_set_text(hint, "按任意键停止");
    lv_obj_set_style_text_color(headline, lv_color_hex(0xFFBB8C), 0);
    set_accent(0xFFB067);
}

static void render_request(const todo_store_t *s) {
    const todo_request_t *r = &s->request[request_index];
    char text[512];
    char referent[40], new_due[40];
    clip_utf8(referent, sizeof(referent), r->referent, 18);
    clip_utf8(new_due, sizeof(new_due), r->new_due, 18);
    int used = snprintf(text, sizeof(text), "%s 改到 %s", referent, new_due[0] ? new_due : "未定");
    if (used < 0) used = 0;
    if (used >= (int)sizeof(text)) used = (int)sizeof(text) - 1;

    unsigned entries = r->candidate_count + 1;  // 末尾多一项"放弃"
    unsigned window = r->time_unrecognized ? 3 : 4;
    if (window > entries) window = entries;
    unsigned start = 0;
    if (candidate_index >= window) start = candidate_index - window + 1;
    if (start + window > entries) start = entries - window;

    if (r->time_unrecognized) {
        used += snprintf(text + used, sizeof(text) - used, "\n时间没听清，不能点选");
        if (used >= (int)sizeof(text)) used = (int)sizeof(text) - 1;
    }
    for (unsigned i = start; i < start + window; ++i) {
        const char *mark = i == candidate_index ? ">" : " ";
        if (i < r->candidate_count) {
            char content[32], due[32];
            // 一行必须放得下「序号 + 内容 + 截止」，否则 LVGL 会折行把 5 行撑成 7 行。
            clip_utf8(content, sizeof(content), r->candidates[i].content, 15);
            clip_utf8(due, sizeof(due), r->candidates[i].due, 12);
            used += snprintf(text + used, sizeof(text) - used, "\n%s%u.%s %s", mark, i + 1,
                             content, due);
        } else {
            used += snprintf(text + used, sizeof(text) - used, "\n%s放弃这条", mark);
        }
        if (used >= (int)sizeof(text)) used = (int)sizeof(text) - 1;
    }
    lv_label_set_text_fmt(headline, "改期点选 %u/%u", request_index + 1, s->request_count);
    lv_label_set_text(details, text);
    lv_label_set_text(hint, r->time_unrecognized ? "时间没听清，只能放弃\nOK 放弃这条"
                                                 : "OK 选定    ↑↓ 移动");
    lv_obj_set_style_text_color(headline, lv_color_hex(0x9CC8FF), 0);
    set_accent(0x5FB8FF);
}

// 待处理项变多（轮询到新的待确认 / 待点选 / 提醒）时主动点亮屏幕。背光 10 秒后会熄，
// 而 update_ui() 只在亮屏时刷新——不唤醒的话用户看到的是熄屏前最后一帧，
// 完全不知道工牌在等他按键。只在数量增加时唤醒，避免每次轮询都把屏幕顶亮。
static unsigned seen_pending;

static void check_pending(void) {
    if (!remind_trylock(20)) return;  // 拿不到锁就下一轮再看，不阻塞主循环
    const todo_store_t *s = remind_store();
    unsigned pending = s->confirm_count + s->request_count + s->reminder_count;
    remind_unlock();
    if (pending > seen_pending) {
        ESP_LOGI(TAG, "UI_WAKE pending %u->%u", seen_pending, pending);
        wake_screen();
    }
    seen_pending = pending;
}

static void update_ui(void) {
    if (!status_left || !bsp_lvgl_lock(40)) return;
    bool ready = atomic_load(&wifi_ready);
    unsigned error = atomic_load(&probe_session.error);
    unsigned seconds = atomic_load(&probe_session.captured) / FRAMES_PER_SECOND;
    unsigned slices = atomic_load(&probe_session.uploaded);
    char power[12] = "--";
    if (show_battery >= 0) snprintf(power, sizeof(power), "%d%%", show_battery);
    lv_label_set_text_fmt(status_left, "Wi-Fi %s", ready ? "已连接" : "未连接");
    lv_obj_set_style_text_color(status_left, lv_color_hex(ready ? 0x4FC3A1 : 0xFF8A7A), 0);
    lv_label_set_text_fmt(status_right, "电量 %s", power);

    // 轮询任务只在解析 JSON 的几毫秒内持锁；这里有界等待，拿不到就本轮不刷新待办页。
    if (!remind_trylock(30)) {
        render_status(ready, error, seconds, slices, NULL);
        bsp_lvgl_unlock();
        return;
    }
    const todo_store_t *s = remind_store();
    clamp_selection(s);
    page_t page = page_of(s);
    if (page == PAGE_REMINDER) render_reminder(s);
    else if (page == PAGE_REQUEST) render_request(s);
    else if (page == PAGE_CONFIRM) render_confirm(s);
    else render_status(ready, error, seconds, slices, s);
    remind_unlock();

    // 按键回执：状态页上/下/短按 OK 本来无事可做，不给反馈的话用户只会觉得"键坏了"。
    if (key_toast[0] && esp_timer_get_time() < key_toast_until) lv_label_set_text(hint, key_toast);
    else if (key_toast[0]) key_toast[0] = '\0';

    bsp_lvgl_unlock();
}

static bool hex_decode(const char *encoded, char *out, size_t capacity) {
    if (!strcmp(encoded, "-")) { *out = '\0'; return true; }
    size_t len = strlen(encoded);
    if (!len || len % 2 || len / 2 >= capacity) return false;
    for (size_t i = 0; i < len / 2; ++i) {
        char pair[3] = {encoded[2 * i], encoded[2 * i + 1], 0};
        char *end;
        unsigned long byte = strtoul(pair, &end, 16);
        if (end != pair + 2 || !byte || byte > 255 || pair[0] == '+' ||
            pair[0] == '-' || pair[0] == ' ') return false;
        out[i] = (char)byte;
    }
    out[len / 2] = '\0';
    return true;
}

static bool valid_host(const char *host) {
    char ip[16], extra;
    unsigned port;
    struct in_addr address;
    return sscanf(host, "%15[0-9.]:%u%c", ip, &port, &extra) == 2 &&
           port && port <= 65535 && inet_pton(AF_INET, ip, &address) == 1;
}

static bool store_config(const probe_config_t *cfg) {
    nvs_handle_t nvs;
    if (nvs_open("audio_probe", NVS_READWRITE, &nvs) != ESP_OK) return false;
    esp_err_t err = nvs_set_blob(nvs, "config", cfg, sizeof(*cfg));
    if (err == ESP_OK) err = nvs_commit(nvs);
    nvs_close(nvs);
    return err == ESP_OK;
}

static void load_config(void) {
    nvs_handle_t nvs;
    if (nvs_open("audio_probe", NVS_READONLY, &nvs) != ESP_OK) return;
    size_t size = sizeof(probe_config);
    if (nvs_get_blob(nvs, "config", &probe_config, &size) != ESP_OK || size != sizeof(probe_config)) {
        memset(&probe_config, 0, sizeof(probe_config));
    }
    nvs_close(nvs);
}

static void command(const char *line) {
    unsigned seconds, gain, alc, button_id, event_id, cont, timing;
    unsigned feature_value;
    char feature_name[16];
    char extra;
    if (!strcmp(line, "status")) {
        serial_status("STATUS");
    } else if (!strcmp(line, "stop")) {
        if (active) atomic_store(&probe_session.stop, true);
    } else if (!strcmp(line, "poll")) {
        remind_request_poll();
    } else if (!strcmp(line, "pollstatus")) {
        remind_log_counts();
        if (remind_trylock(50)) {
            const todo_store_t *s = remind_store();
            clamp_selection(s);
            ESP_LOGI(TAG, "POLLSTATUS_UI page=%d confirm_idx=%u request_idx=%u candidate_idx=%u "
                     "chime_busy=%u heap=%u", (int)page_of(s), confirm_index, request_index,
                     candidate_index, (unsigned)atomic_load(&chime_busy),
                     (unsigned)esp_get_free_heap_size());
            remind_unlock();
        }
    } else if (!strcmp(line, "btn")) {
        // 在主循环里读 ADC 是安全的；按键回调里读会与轮询抢同一把 oneshot 锁。
        static const uint16_t windows[BSP_BTN_COUNT][2] = BSP_BTN_MV_TABLE;
        int mv = bsp_button_read_mv();
        const char *key = "?";
        if (mv >= 0) {
            key = mv >= BSP_BTN_MV_RELEASED_MIN ? "released" : "none";
            for (unsigned i = 0; i < BSP_BTN_COUNT; ++i)
                if (mv >= windows[i][0] && mv < windows[i][1])
                    key = i == BSP_BTN_UP ? "UP" : i == BSP_BTN_DOWN ? "DOWN" : "OK";
        }
        ESP_LOGI(TAG, "BTN_MV mv=%d key=%s", mv, key);
    } else if (sscanf(line, "btnsim %u %u%c", &button_id, &event_id, &extra) == 2 &&
               button_id < BSP_BTN_COUNT && event_id <= BSP_BTN_RELEASE) {
        // 注入合成按键事件（不经过 ADC）：无人值守时也能验证按键之后的界面与逻辑。
        button_event_t input = {(bsp_btn_t)button_id, (bsp_btn_ev_t)event_id,
                                esp_timer_get_time()};
        xQueueSend(buttons, &input, 0);
        ESP_LOGI(TAG, "BTNSIM btn=%u ev=%u", button_id, event_id);
    } else if (!strcmp(line, "shot")) {
        update_ui();
        if (!display || !bsp_lvgl_lock(200)) {
            ESP_LOGE(TAG, "SHOT_NO_DISPLAY");
        } else {
            shot_rows = 0;
            atomic_store(&shot_active, true);
            lv_obj_invalidate(lv_screen_active());
            lv_refr_now(display);
            atomic_store(&shot_active, false);
            bsp_lvgl_unlock();
            ESP_LOGI(TAG, "SHOT_DONE rows=%u", shot_rows);
        }
    } else if (!strncmp(line, "inject ", 7)) {
        remind_debug_apply(line + 7);
    } else if (!strcmp(line, "feat")) {
        unsigned mask = probe_features();
        ESP_LOGI(TAG, "FEATURES mask=0x%X", mask);
        for (unsigned i = 0; i < feature_flag_count(); ++i) {
            unsigned flag = feature_flag_at(i);
            ESP_LOGI(TAG, "FEATURE name=%s value=%u", feature_flag_name(flag),
                     feature_flag_get(mask, flag) ? 1u : 0u);
        }
    } else if (sscanf(line, "feat %15s %u%c", feature_name, &feature_value, &extra) == 2) {
        if (feature_value > 1) {
            ESP_LOGE(TAG, "FEATURE_INVALID name=%s value=%u", feature_name, feature_value);
        } else if (!strcmp(feature_name, "all")) {
            for (unsigned i = 0; i < feature_flag_count(); ++i) {
                probe_feature_set(feature_flag_at(i), feature_value != 0);
            }
        } else {
            unsigned flag = feature_flag_by_name(feature_name);
            if (!flag || !probe_feature_set(flag, feature_value != 0)) {
                ESP_LOGE(TAG, "FEATURE_UNKNOWN name=%s", feature_name);
            }
        }
    } else if (sscanf(line, "record %u%c", &seconds, &extra) == 1 &&
               seconds && seconds <= MAX_SECONDS) {
        begin_session(seconds, false);
    } else if (sscanf(line, "cont %u%c", &cont, &extra) == 1 && cont <= 1) {
        if (cont && !continuous_mode) {
            continuous_mode = true;
            ESP_LOGI(TAG, "CONT_ON");
            if (!active) begin_session(MAX_SECONDS, true);
        } else if (!cont && continuous_mode) {
            continuous_mode = false;
            ESP_LOGI(TAG, "CONT_OFF");
            // 只停常开会话；record 命令起的普通录音不受影响。
            if (active && probe_session.continuous) atomic_store(&probe_session.stop, true);
        }
    } else if (sscanf(line, "timing %u%c", &timing, &extra) == 1 && timing <= 1) {
        probe_timing_set(timing != 0);
        ESP_LOGI(TAG, "TIMING %s", timing ? "on" : "off");
    } else if (!active && sscanf(line, "gain %u %u%c", &gain, &alc, &extra) == 2 &&
               gain <= 42 && gain % 6 == 0 && alc <= 1) {
        gain_db = gain;
        alc_enabled = alc;
        ESP_LOGI(TAG, "GAIN_OK pga=%u alc=%u", gain, alc);
    } else if (!active && !strncmp(line, "setup ", 6)) {
        probe_config_t cfg = {0};
        char ssid[65], pass[129];
        if (sscanf(line + 6, "%21s %64s %64s %128s %c", cfg.host, cfg.key,
                   ssid, pass, &extra) == 4 && valid_host(cfg.host) &&
            strlen(cfg.key) == 64 && strspn(cfg.key, "0123456789abcdef") == 64 &&
            hex_decode(ssid, cfg.ssid, sizeof(cfg.ssid)) && cfg.ssid[0] &&
            hex_decode(pass, cfg.password, sizeof(cfg.password)) && store_config(&cfg)) {
            ESP_LOGI(TAG, "SETUP_OK restarting");
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
        } else {
            ESP_LOGE(TAG, "SETUP_ERROR");
        }
    } else {
        ESP_LOGW(TAG, "Commands: status | record 1..1800 | cont 0/1 | stop | timing 0/1 | "
                 "feat [name 0/1] | "
                 "gain 0..42 (step 6) 0/1 | setup | poll | pollstatus | btn | "
                 "btnsim <btn> <ev> | shot | inject <json>");
    }
}

static void poll_serial(void) {
    static char line[1024];
    static unsigned count;
    static bool discard;
    char bytes[128];
    int length = usb_serial_jtag_read_bytes(bytes, sizeof(bytes), 0);
    for (int i = 0; i < length; ++i) {
        char byte = bytes[i];
        if (byte == '\n' || byte == '\r') {
            if (count && !discard) {
                line[count] = 0;
                wake_screen();
                command(line);
            }
            count = 0;
            discard = false;
        } else if (count + 1 < sizeof(line) && !discard) {
            line[count++] = byte;
        } else {
            discard = true;
        }
    }
}

static void sample_heap(void) {
    if (!active) return;
    unsigned heap = esp_get_free_heap_size();
    unsigned largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    unsigned queued = (unsigned)probe_ring_count();
    if (heap < min_free) min_free = heap;
    if (largest < min_largest) min_largest = largest;
    if (queued > queue_high) queue_high = queued;
}

void app_main(void) {
    usb_serial_jtag_driver_config_t usb = { .rx_buffer_size = 2048, .tx_buffer_size = 4096 };
    if (usb_serial_jtag_driver_install(&usb) == ESP_OK) usb_serial_jtag_vfs_use_driver();

    uint8_t mac[6];
    ESP_ERROR_CHECK(esp_read_mac(mac, ESP_MAC_WIFI_STA));
    snprintf(probe_device, sizeof(probe_device), "%02x%02x%02x%02x%02x%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    if (nvs_flash_init() == ESP_OK) load_config();
    if (probe_config.ssid[0]) wifi_started = start_wifi() == ESP_OK;
    bsp_battery_init();
    init_ui();
    wake_screen();

    audio_mutex = xSemaphoreCreateMutex();
    buttons = xQueueCreate(8, sizeof(button_event_t));
    ring_buffer_init(&probe_session.frames, s_ring_slots, s_ring_seqs,
                     RING_FRAMES, sizeof(audio_frame_t));
    if (!audio_mutex || !buttons ||
        xTaskCreate(capture_task, "audio_capture", 4608, NULL, 8, &capture_task_handle) != pdPASS ||
        xTaskCreate(probe_upload_task, "audio_upload", 6144, NULL, 6, &upload_task_handle) != pdPASS ||
        xTaskCreate(chime_task, "todo_chime", 3072, NULL, 7, &chime_task_handle) != pdPASS) {
        ESP_LOGE(TAG, "Insufficient memory for capture pipeline");
        return;
    }
    remind_init();
    esp_err_t button_error = bsp_button_init(on_button, NULL);
    if (button_error != ESP_OK) ESP_LOGE(TAG, "buttons: %s", esp_err_to_name(button_error));
    ESP_LOGI(TAG, "AUDIO_PROBE_READY device=%s configured=%d", probe_device, wifi_started);
    int64_t last_ui = 0;
    int64_t last_battery = -6000000;
    int64_t last_log = -11000000;
    for (;;) {
        poll_serial();
        poll_buttons();
        check_pending();
        // 普通录音中不响铃；常开录音允许到点提醒进入 ringing（屏幕提示，提示音延后）。
        if (!atomic_load(&chime_busy) && (!active || continuous_mode) &&
            esp_timer_get_time() >= chime_retry_at_us && remind_next_ring() >= 0) {
            atomic_store(&chime_stop, false);
            atomic_store(&chime_busy, true);
            xTaskNotifyGive(chime_task_handle);
        }
        int64_t now = esp_timer_get_time();
        sample_heap();
        if (active && atomic_load(&probe_session.capture_done) &&
            atomic_load(&probe_session.upload_done)) {
            esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
            active = false;
            have_result = true;
            int64_t elapsed_ms = (now - start_us) / 1000;
            ESP_LOGI(TAG, "ELAPSED_MS %lld", (long long)elapsed_ms);
            serial_status(atomic_load(&probe_session.error) ? "FAIL" : "SAVED");
            wake_screen();
        }
        if (now - last_battery >= 5000000) {
            show_battery = bsp_battery_soc();
            show_mv = bsp_battery_mv();
            last_battery = now;
        }
        if (now - last_log >= 10000000) {
            serial_status(active ? "RUN" : "HEARTBEAT");
            last_log = now;
        }
        // 常开录音期间屏幕低亮度常亮；软回退 screen_on=0 时回到 10 秒熄屏。
        if (continuous_mode && active && probe_feature_enabled(FEATURE_SCREEN_ALWAYS_ON)) {
            if (!screen_on) {
                bsp_display_backlight(20);
                screen_on = true;
                cont_screen_lit = true;
            } else if (!cont_screen_lit) {
                bsp_display_backlight(20);
                cont_screen_lit = true;
            }
            wake_until_us = now + 2000000;
        } else if (cont_screen_lit) {
            // 从常亮切回普通模式：重新给满 10 秒，避免刚关开关就立即熄屏。
            cont_screen_lit = false;
            wake_until_us = now + 10000000;
            if (screen_on) bsp_display_backlight(60);
        }
        if (screen_on && now >= wake_until_us) {
            bsp_display_backlight(0);
            screen_on = false;
        }
        if (screen_on && now - last_ui >= 250000) {
            update_ui();
            last_ui = now;
        }
        vTaskDelay(pdMS_TO_TICKS(25));
    }
}
