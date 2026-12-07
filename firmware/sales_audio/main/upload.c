#include "probe.h"

#include <stdio.h>
#include <string.h>
#include "esp_http_client.h"
#include "esp_log.h"
#include "freertos/task.h"

static const char *TAG = "audio_upload";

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

static bool request(esp_http_client_handle_t client, const char *suffix, int length) {
    char url[160];
    int size = snprintf(url, sizeof(url), "http://%s/v1/audio/%s/%s/%s",
                        probe_config.host, probe_device, probe_session.id, suffix);
    if (size < 0 || size >= sizeof(url)) return false;
    return esp_http_client_set_url(client, url) == ESP_OK &&
        esp_http_client_open(client, length) == ESP_OK;
}

static bool end_slice(esp_http_client_handle_t client) {
    if (!send_bytes(client, "0\r\n\r\n", 5) || !response_ok(client)) return false;
    atomic_fetch_add(&probe_session.uploaded, 1);
    return true;
}

static void upload_session(void) {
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
    if (!client) {
        probe_fail(PROBE_HTTP);
        return;
    }

    bool ok = esp_http_client_set_header(client, "X-Device-Key", probe_config.key) == ESP_OK &&
              esp_http_client_set_header(client, "Content-Type", "application/octet-stream") == ESP_OK;
    unsigned sequence = 0;
    unsigned in_slice = 0;
    unsigned sent_frames = 0;
    audio_frame_t frame;
    while (ok && atomic_load(&probe_session.error) == PROBE_OK) {
        if (atomic_load(&probe_session.capture_done) &&
            uxQueueMessagesWaiting(probe_session.frames) == 0) break;
        if (xQueueReceive(probe_session.frames, &frame, pdMS_TO_TICKS(40)) != pdTRUE) continue;
        if (!in_slice) {
            char suffix[20];
            snprintf(suffix, sizeof(suffix), "slice/%u", sequence);
            ok = request(client, suffix, -1);
            if (!ok) break;
        }
        ok = send_frame(client, &frame);
        if (!ok) break;
        ++sent_frames;
        if (++in_slice == FRAMES_PER_SLICE) {
            ok = end_slice(client);
            in_slice = 0;
            ++sequence;
        }
    }
    if (ok && atomic_load(&probe_session.error) == PROBE_OK) {
        if (!sent_frames) {
            probe_fail(PROBE_EMPTY);
        } else {
            if (in_slice) {
                ok = end_slice(client);
                ++sequence;
            }
            if (ok) {
                char suffix[48];
                snprintf(suffix, sizeof(suffix), "finish/%u/%u", sequence, sent_frames);
                // The IDF streaming API retains a manually set chunked header.
                esp_http_client_delete_header(client, "Transfer-Encoding");
                esp_http_client_set_timeout_ms(client, 10000);
                ok = request(client, suffix, 0) && response_ok(client);
            }
        }
    }
    if (!ok) probe_fail(PROBE_HTTP);
    esp_http_client_cleanup(client);
}

void probe_upload_task(void *arg) {
    (void)arg;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        upload_session();
        atomic_store(&probe_session.upload_done, true);
    }
}
