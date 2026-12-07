#include "probe.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "bsp_audio.h"
#include "bsp_battery.h"
#include "bsp_button.h"
#include "bsp_display.h"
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
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"
#include "lvgl.h"
#include "nvs.h"
#include "nvs_flash.h"

static const char *TAG = "audio_probe";
static const char *const errors[] = {
    "none", "codec", "i2s-read", "i2s-overrun", "queue-full", "upload", "empty"
};
probe_config_t probe_config;
probe_session_t probe_session;
char probe_device[13];

static atomic_bool wifi_ready;
static bool wifi_started;
static bool active;
static bool have_result;
static unsigned gain_db = 18;
static bool alc_enabled = true;
static unsigned min_free;
static unsigned min_largest;
static unsigned queue_high;
static TaskHandle_t capture_task_handle;
static TaskHandle_t upload_task_handle;
static QueueHandle_t buttons;

typedef struct {
    bsp_btn_t button;
    bsp_btn_ev_t kind;
    int64_t at_us;
} button_event_t;

static lv_obj_t *header;
static lv_obj_t *headline;
static lv_obj_t *details;
static lv_obj_t *hint;

static int show_battery = -1;
static int show_mv = -1;
static bool screen_on = true;
static int64_t wake_until_us;
static int64_t start_us;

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
    unsigned limit = probe_session.duration * FRAMES_PER_SECOND;
    for (unsigned i = 0; i < limit && !atomic_load(&probe_session.stop); ++i) {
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
        if (xQueueSend(probe_session.frames, &frame, 0) != pdTRUE) {
            atomic_fetch_add(&probe_session.queue_drops, 1);
            probe_fail(PROBE_QUEUE);
            break;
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
        capture_session();
        if (bsp_audio_sleep() != ESP_OK) probe_fail(PROBE_CODEC);
        atomic_store(&probe_session.capture_done, true);
    }
}

static void serial_status(const char *kind) {
    unsigned heap = esp_get_free_heap_size();
    unsigned largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    ESP_LOGI(TAG, "%s id=%s wifi=%u pga=%u alc=%u frames=%u slices=%u peak=%u rms_1s=%u "
             "near_clip=%u full_scale=%u i2s_overrun=%u read_errors=%u queue_drops=%u queue_high=%u "
             "heap=%u heap_min=%u largest=%u largest_min=%u battery=%d mv=%d error=%s",
             kind, probe_session.id, atomic_load(&wifi_ready), gain_db, alc_enabled,
             atomic_load(&probe_session.captured), atomic_load(&probe_session.uploaded),
             atomic_load(&probe_session.peak), atomic_load(&probe_session.rms),
             atomic_load(&probe_session.clipped), atomic_load(&probe_session.full_scale),
             atomic_load(&probe_session.overruns), atomic_load(&probe_session.read_errors),
             atomic_load(&probe_session.queue_drops), queue_high, heap, min_free, largest, min_largest,
             show_battery, show_mv, errors[atomic_load(&probe_session.error)]);
}

static void begin_session(unsigned seconds) {
    if (active) return;
    if (!atomic_load(&wifi_ready)) {
        ESP_LOGW(TAG, "Start blocked: Wi-Fi is not ready");
        return;
    }
    uint32_t random[3];
    esp_fill_random(random, sizeof(random));
    snprintf(probe_session.id, sizeof(probe_session.id), "%08lx%08lx%08lx",
             (unsigned long)random[0], (unsigned long)random[1], (unsigned long)random[2]);
    probe_session.duration = seconds;
    probe_session.gain = gain_db;
    probe_session.alc = alc_enabled;
    xQueueReset(probe_session.frames);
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
    atomic_store(&probe_session.queue_drops, 0);
    start_us = esp_timer_get_time();
    min_free = esp_get_free_heap_size();
    min_largest = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    queue_high = 0;
    active = true;
    have_result = false;
    esp_wifi_set_ps(WIFI_PS_NONE);
    serial_status("START");
    xTaskNotifyGive(upload_task_handle);
    xTaskNotifyGive(capture_task_handle);
}

static void wake_screen(void) {
    wake_until_us = esp_timer_get_time() + 10000000;
    if (!screen_on) {
        bsp_display_backlight(60);
        screen_on = true;
    }
}

static void on_button(bsp_btn_t button, bsp_btn_ev_t event, void *user) {
    (void)user;
    if (event == BSP_BTN_PRESS || (button == BSP_BTN_OK && event == BSP_BTN_RELEASE)) {
        button_event_t input = {button, event, esp_timer_get_time()};
        xQueueSend(buttons, &input, 0);
    }
}

static void toggle_recording(void) {
    if (active) atomic_store(&probe_session.stop, true);
    else begin_session(MAX_SECONDS);
}

static void poll_buttons(void) {
    static int64_t pressed_at;
    button_event_t input;
    while (xQueueReceive(buttons, &input, 0) == pdTRUE) {
        wake_screen();
        if (input.button != BSP_BTN_OK) continue;
        if (input.kind == BSP_BTN_PRESS) {
            pressed_at = input.at_us;
        } else {
            if (pressed_at && input.at_us - pressed_at >= 1000000) toggle_recording();
            pressed_at = 0;
        }
    }
    if (pressed_at && esp_timer_get_time() - pressed_at >= 1000000) {
        toggle_recording();
        pressed_at = 0; // One action per hold, including when the screen was asleep.
    }
}

static lv_obj_t *label_at(lv_obj_t *parent, int y, const lv_font_t *font, uint32_t color) {
    lv_obj_t *label = lv_label_create(parent);
    lv_obj_set_width(label, 208);
    lv_obj_align(label, LV_ALIGN_TOP_MID, 0, y);
    lv_obj_set_style_text_align(label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(label, lv_color_hex(color), 0);
    lv_obj_set_style_text_font(label, font, 0);
    return label;
}

static void init_ui(void) {
    if (bsp_display_init() != ESP_OK || !bsp_lvgl_init() || !bsp_lvgl_lock(100)) return;
    lv_obj_t *screen = lv_screen_active();
    lv_obj_set_style_bg_color(screen, lv_color_hex(0x101B24), 0);
    lv_obj_set_style_bg_opa(screen, LV_OPA_COVER, 0);
    header = label_at(screen, 34, &lv_font_montserrat_14, 0xB2C9D9);
    headline = label_at(screen, 100, &lv_font_montserrat_20, 0xF0F6FA);
    details = label_at(screen, 153, &lv_font_montserrat_14, 0xE1EDF2);
    hint = label_at(screen, 243, &lv_font_montserrat_14, 0xB2C9D9);
    bsp_lvgl_unlock();
    bsp_display_backlight(60);
}

static void update_ui(void) {
    if (!header || !bsp_lvgl_lock(40)) return;
    bool ready = atomic_load(&wifi_ready);
    unsigned error = atomic_load(&probe_session.error);
    unsigned seconds = atomic_load(&probe_session.captured) / FRAMES_PER_SECOND;
    unsigned slices = atomic_load(&probe_session.uploaded);
    char power[12] = "--";
    if (show_battery >= 0) snprintf(power, sizeof(power), "%d%%", show_battery);
    lv_label_set_text_fmt(header, "Wi-Fi %s     BAT %s", ready ? "ON" : "OFF", power);
    lv_label_set_text(headline, active ? (atomic_load(&probe_session.stop) ||
                       atomic_load(&probe_session.capture_done) ? "FINISHING" : "RECORDING") :
                       have_result ? (error == PROBE_OK ? "SAVED" : "RECORDING FAILED") :
                       ready ? "READY" : "WAITING FOR WI-FI");
    lv_label_set_text_fmt(details, "%02u:%02u    %u slices\n\nPGA %u dB    ALC %s",
                          seconds / 60, seconds % 60, slices, gain_db, alc_enabled ? "ON" : "OFF");
    lv_label_set_text(hint, active ? "Hold OK to stop" : !wifi_started ? "Set up Wi-Fi over USB" :
                      have_result && error ? errors[error] : "Hold OK to record");
    lv_obj_set_style_text_color(headline, lv_color_hex(
        error ? 0xFF998B : active ? 0xFFBB8C : 0xF0F6FA), 0);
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
    unsigned seconds, gain, alc;
    char extra;
    if (!strcmp(line, "status")) {
        serial_status("STATUS");
    } else if (!strcmp(line, "stop")) {
        if (active) atomic_store(&probe_session.stop, true);
    } else if (sscanf(line, "record %u%c", &seconds, &extra) == 1 &&
               seconds && seconds <= MAX_SECONDS) {
        begin_session(seconds);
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
        ESP_LOGW(TAG, "Commands: status | record 1..1800 | stop | gain 0..42 (step 6) 0/1 | setup");
    }
}

static void poll_serial(void) {
    static char line[288];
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
    unsigned queued = uxQueueMessagesWaiting(probe_session.frames);
    if (heap < min_free) min_free = heap;
    if (largest < min_largest) min_largest = largest;
    if (queued > queue_high) queue_high = queued;
}

void app_main(void) {
    usb_serial_jtag_driver_config_t usb = { .rx_buffer_size = 512, .tx_buffer_size = 512 };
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

    buttons = xQueueCreate(8, sizeof(button_event_t));
    probe_session.frames = xQueueCreate(BUFFER_FRAMES, sizeof(audio_frame_t));
    if (!buttons || !probe_session.frames ||
        xTaskCreate(capture_task, "audio_capture", 4608, NULL, 8, &capture_task_handle) != pdPASS ||
        xTaskCreate(probe_upload_task, "audio_upload", 6144, NULL, 6, &upload_task_handle) != pdPASS) {
        ESP_LOGE(TAG, "Insufficient memory for capture pipeline");
        return;
    }
    esp_err_t button_error = bsp_button_init(on_button, NULL);
    if (button_error != ESP_OK) ESP_LOGE(TAG, "buttons: %s", esp_err_to_name(button_error));
    ESP_LOGI(TAG, "AUDIO_PROBE_READY device=%s configured=%d", probe_device, wifi_started);
    int64_t last_ui = 0;
    int64_t last_battery = -6000000;
    int64_t last_log = -11000000;
    for (;;) {
        poll_serial();
        poll_buttons();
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
