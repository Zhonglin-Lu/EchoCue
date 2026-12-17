#include "probe.h"

#include <stdio.h>
#include <string.h>
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "session_rotation.h"
#include "retry_logic.h"
#include "transfer_timing.h"

static const char *TAG = "audio_upload";

// 重试/退避/放弃决策在 retry_logic.c；日志格式固定，便于 grep：
//   RETRY slice=<seq> attempt=<1..3> backoff_ms=<200|500|1000> stage=<open|finish>
_Static_assert(RETRY_LOGIC_MAX_ATTEMPTS == UPLOAD_RETRY_ATTEMPTS, "retry attempts drift");

static session_turn_t turn;   // 当前上传会话的帧计数与 5 分钟边界
static unsigned sequence;     // 当前会话内的分片序号
static frame_assembler_t assembler;  // 缺口补静音状态；跨会话轮转保持序号连续

uint32_t probe_gap_frames(void) { return assembler.gap_frames; }
uint32_t probe_gap_events(void) { return assembler.gap_events; }
uint32_t probe_skip_frames(void) { return assembler.skip_frames; }
uint32_t probe_skip_events(void) { return assembler.skip_events; }
void probe_gap_reset(void) { frame_assembler_init(&assembler, 0); }

static bool send_bytes(esp_http_client_handle_t client, const char *data, int length) {
    return esp_http_client_write(client, data, length) == length;
}

static bool send_frame(esp_http_client_handle_t client, const audio_frame_t *frame) {
    // ESP-IDF adds Transfer-Encoding on open(-1); write() sends raw bytes.
    char packet[sizeof(*frame) + 12];
    int header = snprintf(packet, sizeof(packet), "%x\r\n", (unsigned)sizeof(*frame));
    memcpy(packet + header, frame, sizeof(*frame));
    memcpy(packet + header + sizeof(*frame), "\r\n", 2);
    return send_bytes(client, packet, header + sizeof(*frame) + 2);
}

static bool response_ok(esp_http_client_handle_t client) {
    int64_t length = esp_http_client_fetch_headers(client);
    int status = esp_http_client_get_status_code(client);
    if (length < 0 || status != 204) {
        ESP_LOGE(TAG, "receiver status=%d length=%lld", status, (long long)length);
        return false;
    }
    return true;
}

static esp_http_client_handle_t make_client(void) {
    esp_http_client_config_t config = {
        .url = "http://127.0.0.1/",
        .method = HTTP_METHOD_POST,
        .timeout_ms = 1500,
        .buffer_size = 512,
        .buffer_size_tx = 768,
        .disable_auto_redirect = true,
        .keep_alive_enable = true,
    };
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) return NULL;
    if (esp_http_client_set_header(client, "X-Device-Key", probe_config.key) != ESP_OK ||
        esp_http_client_set_header(client, "Content-Type", "application/octet-stream") != ESP_OK) {
        esp_http_client_cleanup(client);
        return NULL;
    }
    return client;
}

static bool open_slice(esp_http_client_handle_t client, unsigned seq) {
    char session[sizeof(probe_session.id)];
    char url[160];
    probe_session_id(session, sizeof(session));
    int size = snprintf(url, sizeof(url), "http://%s/v1/audio/%s/%s/slice/%u",
                        probe_config.host, probe_device, session, seq);
    if (size < 0 || size >= (int)sizeof(url)) return false;
    return esp_http_client_set_url(client, url) == ESP_OK &&
           esp_http_client_open(client, -1) == ESP_OK;
}

// 只有常开录音才按 5 分钟轮转；普通 record 1..1800 保持单会话 180 片。
// 需要调试“所有会话都轮转”时，把 SESSION_ROTATE_CONTINUOUS_ONLY 编成 0。
static bool rotation_enabled(void) {
    bool feature = probe_feature_enabled(FEATURE_ROTATION);
#if SESSION_ROTATE_CONTINUOUS_ONLY
    return feature && probe_session.continuous;
#else
    return feature;
#endif
}

static void start_new_session(void) {
    sequence = 0;
    session_turn_init_mode(&turn, rotation_enabled(), SESSION_FRAMES);
}

// 放弃当前上传会话：采集不停，只换一个 session id 重新开始。
// 服务器 finish 要求分片序号连续且完整，缺一片就无法合成 WAV，所以只能整段放弃。
static void abort_session(const char *reason, unsigned slice_frames) {
    char session[sizeof(probe_session.id)];
    probe_session_id(session, sizeof(session));
    atomic_fetch_add(&probe_session.session_aborts, 1);
    ESP_LOGW(TAG, "SESSION_ABORT reason=%s session=%s slice=%u frames=%u ring=%u",
             reason, session, sequence, slice_frames, (unsigned)probe_ring_count());
    probe_rotate_session(reason);
    start_new_session();
}

// 结束当前会话（正常 5 分钟边界与采集结束共用）。失败重试 3 次。
static bool finish_session(void) {
    if (sequence == 0 && turn.used == 0) return true;  // 空会话不需要 finish

    // 只声明至少 1 帧的片；空片若被误计入 count，服务器会以 400/409 拒收。
    session_finish_t plan = session_finish_plan(sequence, turn.used, FRAMES_PER_SLICE);
    if (!plan.valid) {
        ESP_LOGE(TAG, "FINISH_SKIP reason=invalid_plan count=%u frames=%u",
                 sequence, turn.used);
        return false;
    }

    char suffix[48];
    snprintf(suffix, sizeof(suffix), "finish/%u/%u", plan.count, plan.frames);

    for (unsigned attempt = 0; ; ++attempt) {
        if (attempt > 0) {
            retry_plan_t plan = retry_plan(RETRY_STAGE_FINISH, RETRY_ERR_IO, attempt - 1);
            if (!plan.retry) break;
            ESP_LOGW(TAG, "RETRY slice=%u attempt=%u backoff_ms=%u stage=finish",
                     sequence, attempt, plan.backoff_ms);
            vTaskDelay(pdMS_TO_TICKS(plan.backoff_ms));
        }
        esp_http_client_handle_t client = make_client();
        if (!client) continue;

        char session[sizeof(probe_session.id)];
        char url[192];
        probe_session_id(session, sizeof(session));
        int size = snprintf(url, sizeof(url), "http://%s/v1/audio/%s/%s/%s",
                            probe_config.host, probe_device, session, suffix);
        bool ok = size > 0 && size < (int)sizeof(url);
        if (ok) {
            // The IDF streaming API retains a manually set chunked header.
            esp_http_client_delete_header(client, "Transfer-Encoding");
            esp_http_client_set_timeout_ms(client, 10000);
            ok = esp_http_client_set_url(client, url) == ESP_OK &&
                 esp_http_client_open(client, 0) == ESP_OK && response_ok(client);
        }
        esp_http_client_cleanup(client);
        if (ok) {
            ESP_LOGI(TAG, "FINISH_OK session=%s slices=%u frames=%u", session, plan.count,
                     plan.frames);
            return true;
        }
    }

    ESP_LOGE(TAG, "FINISH_FAIL slices=%u frames=%u", plan.count, plan.frames);
    return false;
}

static void upload_session(void) {
    start_new_session();
    audio_frame_t frame;

    for (;;) {
        if (atomic_load(&probe_session.error) != PROBE_OK) break;

        size_t pending = probe_ring_count();
        uint32_t produced = probe_ring_produced();
        // 环空且采集已停、也没有待补的缺口，才真正结束。
        if (pending == 0 && atomic_load(&probe_session.capture_done) &&
            !frame_assembler_pending(&assembler, produced)) break;

        // 轮转开关在运行时生效：关闭后不轮转，改用 180 片/30 分钟硬上限。
        bool rotate = rotation_enabled();
        if (rotate) {
            if (turn.limit == 0) turn.limit = SESSION_FRAMES;
            // 5 分钟边界：先把当前会话 finish 掉，再换新 id；线上协议不变。
            if (session_turn_must_rotate(&turn, FRAMES_PER_SLICE)) {
                if (!finish_session()) {
                    atomic_fetch_add(&probe_session.session_aborts, 1);
                    ESP_LOGW(TAG, "SESSION_ABORT reason=boundary_finish_failed");
                    retry_giveup_t giveup = retry_giveup(
                        RETRY_STAGE_FINISH, RETRY_ERR_IO, probe_session.continuous, true,
                        false, true);
                    if (giveup != RETRY_GIVEUP_ABORT_CONTINUE) break;
                }
                probe_rotate_session("boundary");
                start_new_session();
                continue;
            }
        } else {
            turn.limit = 0;  // 关闭轮转后 session_turn_commit 不再受 5 分钟限制
            if (turn.used >= (uint32_t)MAX_SECONDS * FRAMES_PER_SECOND) {
                // 只允许一个 session、最多 180 片：到上限就停止采集并正常封口。
                ESP_LOGW(TAG, "SESSION_CAP slices=%u frames=%u reason=rotation_off", sequence,
                         turn.used);
                atomic_store(&probe_session.stop, true);
                atomic_store(&probe_session.capture_done, true);
                break;
            }
        }

        // 环里暂时没帧、但还有缺口要补时，仍要开片把静音发出去。
        if (pending == 0 && !frame_assembler_pending(&assembler, produced)) {
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        // 计时覆盖“建连 + 重试 + 发送 + 204 等待”，供验收脚本算中位数/p95。
        int64_t slice_started_us = esp_timer_get_time();
        // 连接阶段重试：此时还没有消费任何帧，重试不会丢音频。
        esp_http_client_handle_t client = NULL;
        bool opened = false;
        for (unsigned attempt = 0; ; ++attempt) {
            if (attempt > 0) {
                retry_plan_t plan = retry_plan(RETRY_STAGE_OPEN, RETRY_ERR_IO, attempt - 1);
                if (!plan.retry) break;
                ESP_LOGW(TAG, "RETRY slice=%u attempt=%u backoff_ms=%u stage=open",
                         sequence, attempt, plan.backoff_ms);
                vTaskDelay(pdMS_TO_TICKS(plan.backoff_ms));
            }
            client = make_client();
            if (!client) continue;
            opened = open_slice(client, sequence);
            if (!opened) {
                esp_http_client_cleanup(client);
                client = NULL;
            }
            if (opened) break;
        }
        if (!opened) {
            bool has_data = turn.used != 0 || sequence != 0;
            retry_giveup_t giveup = retry_giveup(
                RETRY_STAGE_OPEN, RETRY_ERR_IO, probe_session.continuous, has_data,
                atomic_load(&probe_session.capture_done), false);
            if (giveup == RETRY_GIVEUP_FAIL_CAPTURE) {
                // 普通录音保持改动前的失败语义；常开且采集已停、无数据时才放弃采集。
                if (probe_session.continuous && !has_data)
                    ESP_LOGE(TAG, "UPLOAD_GIVE_UP reason=open_failed");
                else
                    ESP_LOGE(TAG, "UPLOAD_FAIL reason=open_failed");
                probe_fail(PROBE_HTTP);
                break;
            }
            if (giveup == RETRY_GIVEUP_ABORT_CONTINUE) {
                abort_session("open_failed", 0);
                if (atomic_load(&probe_session.capture_done)) break;
                continue;
            }
            if (giveup == RETRY_GIVEUP_WAIT) {
                ESP_LOGW(TAG, "UPLOAD_WAIT reason=open_failed ring=%u overwrites=%u",
                         (unsigned)probe_ring_count(),
                         (unsigned)atomic_load(&probe_session.ring_overwrites));
                vTaskDelay(pdMS_TO_TICKS(500));  // 避免断网空转刷屏
                continue;
            }
            break;  // END_SESSION：开片路径不应出现
        }

        unsigned in_slice = 0;
        unsigned slice_gap = 0;
        bool write_ok = true;
        // 计时诊断默认关闭；关闭时每片只多一次 atomic_load，每帧一个可预测分支。
        bool timing = probe_timing_enabled();
        transfer_timing_t timing_state = {0};
        if (timing) transfer_timing_reset(&timing_state);
        while (in_slice < FRAMES_PER_SLICE) {
            fa_result_t take = probe_ring_take(&assembler, &frame);
            if (take == FA_NONE) {
                if (atomic_load(&probe_session.capture_done)) break;
                vTaskDelay(pdMS_TO_TICKS(10));
                continue;
            }
            if (take == FA_SKIP) {
                // 缺口超过上限：不补静音，直接对齐到环头。WAV 会短一段。
                ESP_LOGW(TAG, "GAP_SKIP from=%u frames=%u total_skip_frames=%u "
                         "total_skip_events=%u",
                         assembler.last_skip_from, assembler.last_skip_frames,
                         assembler.skip_frames, assembler.skip_events);
                continue;
            }
            if (take == FA_SILENCE) {
                // 该序号已被覆盖：在它原来的位置补一帧静音，片长与时间轴不变。
                memset(&frame, 0, sizeof(frame));
                ++slice_gap;
            }
            int64_t send_started_us = 0;
            if (timing) send_started_us = esp_timer_get_time();
            if (!send_frame(client, &frame)) {
                write_ok = false;
                break;
            }
            if (timing) transfer_timing_frame(&timing_state, send_started_us, esp_timer_get_time());
            ++in_slice;
        }

        if (!write_ok) {
            esp_http_client_cleanup(client);
            // 10 s 片 = 320 KB，40 KB 缓冲无法重放，只能放弃这一片和整个会话。
            ESP_LOGE(TAG, "SLICE_LOST slice=%u sent=%u reason=write", sequence, in_slice);
            retry_giveup_t giveup = retry_giveup(
                RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, probe_session.continuous, true,
                atomic_load(&probe_session.capture_done), false);
            if (giveup == RETRY_GIVEUP_FAIL_CAPTURE) {
                probe_fail(PROBE_HTTP);
                break;
            }
            abort_session("write_failed", in_slice);
            if (atomic_load(&probe_session.capture_done)) break;
            continue;
        }

        if (in_slice == 0) {
            // 正好停在片边界：这个请求一帧都没有，不能计入 finish 的 count。
            // 不发终止块，直接关闭；否则服务端会多出一个 0 字节分片。
            ESP_LOGI(TAG, "SLICE_EMPTY slice=%u skipped", sequence);
            esp_http_client_cleanup(client);
            break;
        }

        bool acked = send_bytes(client, "0\r\n\r\n", 5) && response_ok(client);
        esp_http_client_cleanup(client);
        if (!acked) {
            ESP_LOGE(TAG, "SLICE_LOST slice=%u sent=%u reason=no_204", sequence, in_slice);
            retry_giveup_t giveup = retry_giveup(
                RETRY_STAGE_OPEN, RETRY_ERR_NOREPLAY, probe_session.continuous, true,
                atomic_load(&probe_session.capture_done), false);
            if (giveup == RETRY_GIVEUP_FAIL_CAPTURE) {
                probe_fail(PROBE_HTTP);
                break;
            }
            abort_session("end_failed", in_slice);
            if (atomic_load(&probe_session.capture_done)) break;
            continue;
        }

        if (timing) {
            ESP_LOGI(TAG, "SLICE_DONE slice=%u frames=%u gap_frames=%u ms=%u timing=on "
                     "frame_max_ms=%u silence_max_ms=%u",
                     sequence, in_slice, slice_gap,
                     (unsigned)((esp_timer_get_time() - slice_started_us) / 1000),
                     (unsigned)(timing_state.max_frame_us / 1000),
                     (unsigned)(timing_state.max_gap_us / 1000));
        } else {
            ESP_LOGI(TAG, "SLICE_DONE slice=%u frames=%u gap_frames=%u ms=%u", sequence, in_slice,
                     slice_gap, (unsigned)((esp_timer_get_time() - slice_started_us) / 1000));
        }

        if (!session_turn_commit(&turn, in_slice)) {
            // 理论上被 must_rotate 挡住；真出现说明计数错乱，保守放弃会话。
            ESP_LOGE(TAG, "SESSION_COMMIT_OVERFLOW used=%u add=%u", turn.used, in_slice);
            if (!probe_session.continuous) {
                probe_fail(PROBE_HTTP);
                break;
            }
            abort_session("commit_overflow", in_slice);
            if (atomic_load(&probe_session.capture_done)) break;
            continue;
        }
        ++sequence;
        atomic_fetch_add(&probe_session.uploaded, 1);
    }

    // 普通录音上传失败时保持原语义：不再 finish，界面显示失败。
    if (atomic_load(&probe_session.error) != PROBE_HTTP && !finish_session()) {
        atomic_fetch_add(&probe_session.session_aborts, 1);
        ESP_LOGW(TAG, "SESSION_ABORT reason=final_finish_failed");
    }
    if (atomic_load(&probe_session.captured) == 0) {
        probe_fail(PROBE_EMPTY);
    } else if (atomic_load(&probe_session.uploaded) == 0) {
        probe_fail(PROBE_HTTP);  // 有音频但一片都没成功，界面应显示失败
    }
}

void probe_upload_task(void *arg) {
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        upload_session();
        atomic_store(&probe_session.upload_done, true);
    }
}
