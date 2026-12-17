#include "probe.h"
#include "probe_logic.h"
#include "remind.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

// 设备侧轮询与动作。全部网络都在本文件的任务里做，主循环只入队。
// 任何失败都只记日志，绝不调用 probe_fail()。

static const char *TAG = "todo_poll";

static todo_store_t store;
static SemaphoreHandle_t store_lock;
static QueueHandle_t actions;
static TaskHandle_t poll_task;
static atomic_bool force_poll;

typedef enum { ACT_CONFIRM, ACT_CHOOSE, ACT_DISMISS, ACT_ACK } act_kind_t;

typedef struct {
    act_kind_t kind;
    char request_id[TODO_ID_LEN];
    char task_id[TODO_ID_LEN];
    int due_version;
} act_t;

void remind_lock(void) { if (store_lock) xSemaphoreTake(store_lock, portMAX_DELAY); }
void remind_unlock(void) { if (store_lock) xSemaphoreGive(store_lock); }
bool remind_trylock(uint32_t timeout_ms) {
    return store_lock && xSemaphoreTake(store_lock, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}
const todo_store_t *remind_store(void) { return &store; }

// ---------- JSON 字段读取：null / 缺失一律落到空串或 0，绝不写入 "null" ----------

static void copy_text(char *dst, size_t cap, const cJSON *node) {
    if (cJSON_IsString(node) && node->valuestring) snprintf(dst, cap, "%s", node->valuestring);
    else dst[0] = '\0';
}

static int64_t copy_int(const cJSON *node, int64_t fallback) {
    return cJSON_IsNumber(node) ? (int64_t)node->valuedouble : fallback;
}

static const cJSON *field(const cJSON *obj, const char *name) {
    return cJSON_GetObjectItemCaseSensitive(obj, name);
}

// ---------- 本地 due_version 记录（决定提醒是否已作废 / 已响过） ----------

static const todo_fired_t *find_fired(const todo_store_t *s, const char *task_id) {
    for (unsigned i = 0; i < s->fired_count; ++i)
        if (!strcmp(s->fired[i].task_id, task_id)) return &s->fired[i];
    return NULL;
}

static void note_version(todo_store_t *s, const char *task_id, int due_version, bool fired) {
    for (unsigned i = 0; i < s->fired_count; ++i) {
        if (strcmp(s->fired[i].task_id, task_id)) continue;
        if (due_version > s->fired[i].due_version) {
            s->fired[i].due_version = due_version;
            s->fired[i].fired = fired;
        } else if (due_version == s->fired[i].due_version && fired) {
            s->fired[i].fired = true;
        }
        return;
    }
    if (s->fired_count == TODO_MAX_FIRED) {
        memmove(&s->fired[0], &s->fired[1], sizeof(todo_fired_t) * (TODO_MAX_FIRED - 1));
        s->fired_count--;
    }
    todo_fired_t *slot = &s->fired[s->fired_count++];
    snprintf(slot->task_id, TODO_ID_LEN, "%s", task_id);
    slot->due_version = due_version;
    slot->fired = fired;
}

static void remove_confirm(unsigned i) {
    for (unsigned k = i; k + 1 < store.confirm_count; ++k) store.confirm[k] = store.confirm[k + 1];
    store.confirm_count--;
}

static void remove_request(unsigned i) {
    for (unsigned k = i; k + 1 < store.request_count; ++k) store.request[k] = store.request[k + 1];
    store.request_count--;
}

// 只在没人正在响铃时压缩，避免把 ringing 下标弄乱。
static void prune_reminders(todo_store_t *s) {
    if (s->ringing >= 0) return;
    unsigned keep = 0;
    for (unsigned i = 0; i < s->reminder_count; ++i)
        if (!s->reminder[i].acked) s->reminder[keep++] = s->reminder[i];
    s->reminder_count = keep;
}

// ---------- 解析三个数组 ----------

static void parse_confirm(todo_store_t *s, const cJSON *arr) {
    s->confirm_count = 0;
    int n = cJSON_GetArraySize(arr);
    for (int i = 0; i < n && s->confirm_count < TODO_MAX_CONFIRM; ++i) {
        const cJSON *it = cJSON_GetArrayItem(arr, i);
        if (!cJSON_IsObject(it)) continue;
        todo_confirm_t *c = &s->confirm[s->confirm_count];
        copy_text(c->task_id, sizeof(c->task_id), field(it, "task_id"));
        if (!c->task_id[0]) continue;
        copy_text(c->content, sizeof(c->content), field(it, "content"));
        copy_text(c->due, sizeof(c->due), field(it, "due"));
        copy_text(c->owner, sizeof(c->owner), field(it, "owner"));
        c->due_at = copy_int(field(it, "due_at"), 0);
        c->due_version = (int)copy_int(field(it, "due_version"), 0);
        // confirm 里出现更新的 due_version 时同步本地记录，旧提醒据此作废。
        note_version(s, c->task_id, c->due_version, false);
        s->confirm_count++;
    }
}

static void parse_requests(todo_store_t *s, const cJSON *arr) {
    s->request_count = 0;
    int n = cJSON_GetArraySize(arr);
    for (int i = 0; i < n && s->request_count < TODO_MAX_REQUESTS; ++i) {
        const cJSON *it = cJSON_GetArrayItem(arr, i);
        if (!cJSON_IsObject(it)) continue;
        todo_request_t *r = &s->request[s->request_count];
        copy_text(r->request_id, sizeof(r->request_id), field(it, "request_id"));
        if (!r->request_id[0]) continue;
        copy_text(r->kind, sizeof(r->kind), field(it, "kind"));
        copy_text(r->referent, sizeof(r->referent), field(it, "referent"));
        copy_text(r->new_due, sizeof(r->new_due), field(it, "new_due"));
        r->new_due_at = copy_int(field(it, "new_due_at"), 0);
        r->time_unrecognized = cJSON_IsTrue(field(it, "time_unrecognized"));
        r->candidate_count = 0;
        const cJSON *cands = field(it, "candidates");
        int cn = cJSON_GetArraySize(cands);
        for (int j = 0; j < cn && r->candidate_count < TODO_MAX_CANDIDATES; ++j) {
            const cJSON *ci = cJSON_GetArrayItem(cands, j);
            if (!cJSON_IsObject(ci)) continue;
            todo_candidate_t *c = &r->candidates[r->candidate_count];
            copy_text(c->task_id, sizeof(c->task_id), field(ci, "task_id"));
            if (!c->task_id[0]) continue;
            copy_text(c->content, sizeof(c->content), field(ci, "content"));
            copy_text(c->due, sizeof(c->due), field(ci, "due"));
            c->due_at = copy_int(field(ci, "due_at"), 0);
            c->score = (int)copy_int(field(ci, "score"), 0);
            r->candidate_count++;
        }
        s->request_count++;
    }
}

static void parse_reminders(todo_store_t *s, const cJSON *arr) {
    int n = cJSON_GetArraySize(arr);
    for (int i = 0; i < n; ++i) {
        const cJSON *it = cJSON_GetArrayItem(arr, i);
        if (!cJSON_IsObject(it)) continue;
        char task_id[TODO_ID_LEN];
        copy_text(task_id, sizeof(task_id), field(it, "task_id"));
        if (!task_id[0]) continue;
        int version = (int)copy_int(field(it, "due_version"), 0);

        const todo_fired_t *known = find_fired(s, task_id);
        if (known && known->due_version > version) {
            ESP_LOGI(TAG, "REMINDER_STALE task=%s due_version=%d local=%d", task_id, version,
                     known->due_version);
            continue;
        }
        if (known && known->due_version == version && known->fired) {
            ESP_LOGI(TAG, "REMINDER_DUP task=%s due_version=%d", task_id, version);
            continue;
        }
        bool exists = false;
        for (unsigned k = 0; k < s->reminder_count; ++k)
            if (!strcmp(s->reminder[k].task_id, task_id) && s->reminder[k].due_version == version)
                exists = true;
        if (exists) continue;
        if (s->reminder_count == TODO_MAX_REMINDERS) {
            ESP_LOGW(TAG, "REMINDER_DROPPED store full task=%s", task_id);
            continue;
        }
        todo_reminder_t *r = &s->reminder[s->reminder_count++];
        snprintf(r->task_id, sizeof(r->task_id), "%s", task_id);
        copy_text(r->content, sizeof(r->content), field(it, "content"));
        copy_text(r->due, sizeof(r->due), field(it, "due"));
        r->due_at = copy_int(field(it, "due_at"), 0);
        r->due_version = version;
        r->fired_at = copy_int(field(it, "fired_at"), 0);
        r->pending_ring = true;
        r->rung = false;
        r->acked = false;
        note_version(s, task_id, version, false);
        ESP_LOGI(TAG, "REMINDER_NEW task=%s due_version=%d due=%s", task_id, version, r->due);
    }
}

// ---------- HTTP ----------

static bool make_url(char *url, size_t cap, const char *suffix) {
    int n = snprintf(url, cap, "http://%s/v1/device/%s/%s", probe_config.host, probe_device, suffix);
    if (n < 0 || (size_t)n >= cap) {
        ESP_LOGE(TAG, "URL_TOO_LONG suffix=%s", suffix);
        return false;
    }
    return true;
}

static esp_http_client_handle_t make_client(const char *suffix, esp_http_client_method_t method) {
    char url[96];
    if (!make_url(url, sizeof(url), suffix)) return NULL;
    esp_http_client_config_t config = {
        .url = "http://127.0.0.1/",
        .method = method,
        .timeout_ms = 4000,
        .buffer_size = 512,
        .buffer_size_tx = 512,
        .disable_auto_redirect = true,
    };
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) return NULL;
    if (esp_http_client_set_url(client, url) != ESP_OK ||
        esp_http_client_set_header(client, "X-Device-Key", probe_config.key) != ESP_OK) {
        esp_http_client_cleanup(client);
        return NULL;
    }
    return client;
}

static void poll_fail(void) {
    remind_lock();
    store.poll_fails++;
    remind_unlock();
}

static void do_poll(void) {
    if (!probe_wifi_ok()) {
        ESP_LOGW(TAG, "POLL_SKIP wifi not ready");
        return;
    }
    // 普通录音仍跳过轮询；常开录音默认继续每 5 秒轮询，采集不中断。
    // 软回退开关 poll_rec=0 时，常开录音也回到“录音时不轮询”。
    bool recording = probe_recording();
    if (recording && !probe_feature_enabled(FEATURE_POLL_WHILE_RECORDING)) {
        ESP_LOGW(TAG, "POLL_SKIP recording in progress reason=poll_rec_off");
        return;
    }
    if (!probe_logic_poll_allowed(recording, probe_recording_continuous())) {
        ESP_LOGW(TAG, "POLL_SKIP recording in progress");
        return;
    }
    unsigned heap_before = (unsigned)esp_get_free_heap_size();
    esp_http_client_handle_t client = make_client("poll", HTTP_METHOD_GET);
    if (!client) {
        ESP_LOGE(TAG, "POLL_CLIENT_FAIL");
        poll_fail();
        return;
    }
    if (esp_http_client_open(client, 0) != ESP_OK) {
        ESP_LOGE(TAG, "POLL_OPEN_FAIL heap=%u", (unsigned)esp_get_free_heap_size());
        esp_http_client_cleanup(client);
        poll_fail();
        return;
    }
    int64_t declared = esp_http_client_fetch_headers(client);
    int status = esp_http_client_get_status_code(client);
    if (status != 200) {
        // 403/404/500 的响应体可能为空，先看状态码再决定要不要读 body。
        ESP_LOGE(TAG, "POLL_HTTP status=%d declared=%lld heap=%u", status, (long long)declared,
                 (unsigned)esp_get_free_heap_size());
        esp_http_client_cleanup(client);
        poll_fail();
        return;
    }
    char *body = malloc(TODO_POLL_BUF);
    if (!body) {
        ESP_LOGE(TAG, "POLL_NO_MEM");
        esp_http_client_cleanup(client);
        poll_fail();
        return;
    }
    size_t total = 0;
    while (total + 1 < TODO_POLL_BUF) {
        int n = esp_http_client_read(client, body + total, (int)(TODO_POLL_BUF - 1 - total));
        if (n <= 0) break;
        total += (size_t)n;
    }
    body[total] = '\0';
    esp_http_client_cleanup(client);
    if (declared > (int64_t)TODO_POLL_BUF) {
        ESP_LOGW(TAG, "POLL_TRUNCATED declared=%lld got=%u", (long long)declared, (unsigned)total);
    }

    cJSON *root = cJSON_Parse(body);
    free(body);
    if (!root || !cJSON_IsObject(root)) {
        ESP_LOGE(TAG, "POLL_JSON_FAIL bytes=%u heap=%u", (unsigned)total,
                 (unsigned)esp_get_free_heap_size());
        cJSON_Delete(root);
        poll_fail();
        return;
    }

    remind_lock();
    store.now = copy_int(field(root, "now"), 0);
    prune_reminders(&store);
    parse_confirm(&store, field(root, "confirm"));
    parse_requests(&store, field(root, "requests"));
    parse_reminders(&store, field(root, "reminders"));
    store.polls++;
    store.last_poll_us = esp_timer_get_time();
    unsigned confirm_n = store.confirm_count;
    unsigned request_n = store.request_count;
    unsigned reminder_n = store.reminder_count;
    int64_t now_value = store.now;
    remind_unlock();
    cJSON_Delete(root);

    ESP_LOGI(TAG, "POLL_OK now=%lld confirm=%u requests=%u reminders=%u bytes=%u heap=%u->%u "
             "recording=%u",
             (long long)now_value, confirm_n, request_n, reminder_n, (unsigned)total, heap_before,
             (unsigned)esp_get_free_heap_size(), probe_recording() ? 1u : 0u);
}

static bool post_action(const char *body, int len, int *status) {
    esp_http_client_handle_t client = make_client("action", HTTP_METHOD_POST);
    if (!client) return false;
    bool ok = esp_http_client_set_header(client, "Content-Type", "application/json") == ESP_OK &&
              esp_http_client_open(client, len) == ESP_OK &&   // 显式 Content-Length，不走 chunked
              esp_http_client_write(client, body, len) == len;
    if (!ok) {
        esp_http_client_cleanup(client);
        return false;
    }
    esp_http_client_fetch_headers(client);
    *status = esp_http_client_get_status_code(client);
    esp_http_client_cleanup(client);
    return true;
}

static void apply_success(const act_t *a) {
    remind_lock();
    switch (a->kind) {
    case ACT_CONFIRM:
        for (unsigned i = 0; i < store.confirm_count;) {
            if (!strcmp(store.confirm[i].task_id, a->task_id) &&
                store.confirm[i].due_version == a->due_version) remove_confirm(i);
            else ++i;
        }
        break;
    case ACT_CHOOSE:
    case ACT_DISMISS:
        for (unsigned i = 0; i < store.request_count;) {
            if (!strcmp(store.request[i].request_id, a->request_id)) remove_request(i);
            else ++i;
        }
        break;
    case ACT_ACK:
        for (unsigned i = 0; i < store.reminder_count; ++i)
            if (!strcmp(store.reminder[i].task_id, a->task_id) &&
                store.reminder[i].due_version == a->due_version)
                store.reminder[i].acked = true;
        break;
    }
    remind_unlock();
}

static void do_action(const act_t *a) {
    char body[320];
    const char *name = "?";
    bool idempotent = false;
    int len = -1;
    switch (a->kind) {
    case ACT_CONFIRM:
        name = "confirm";
        idempotent = true;
        len = snprintf(body, sizeof(body),
                       "{\"action\":\"confirm\",\"task_id\":\"%s\",\"due_version\":%d}",
                       a->task_id, a->due_version);
        break;
    case ACT_CHOOSE:
        name = "choose";
        len = snprintf(body, sizeof(body),
                       "{\"action\":\"choose\",\"request_id\":\"%s\",\"task_id\":\"%s\"}",
                       a->request_id, a->task_id);
        break;
    case ACT_DISMISS:
        name = "dismiss_request";
        idempotent = true;
        len = snprintf(body, sizeof(body),
                       "{\"action\":\"dismiss_request\",\"request_id\":\"%s\"}", a->request_id);
        break;
    case ACT_ACK:
        name = "ack_reminder";
        len = snprintf(body, sizeof(body),
                       "{\"action\":\"ack_reminder\",\"task_id\":\"%s\",\"due_version\":%d}",
                       a->task_id, a->due_version);
        break;
    }
    if (len <= 0 || len >= (int)sizeof(body) || len > TODO_ACTION_MAX) {
        ESP_LOGE(TAG, "ACTION_BAD_BODY %s len=%d", name, len);
        return;
    }
    ESP_LOGI(TAG, "ACTION_SEND %s len=%d heap=%u body=%s", name, len,
             (unsigned)esp_get_free_heap_size(), body);

    int status = 0;
    bool sent = post_action(body, len, &status);
    // confirm / dismiss_request 幂等，可安全重发一次；choose / ack_reminder 绝不重发。
    if (!sent && idempotent) {
        ESP_LOGW(TAG, "ACTION_RETRY %s (idempotent)", name);
        sent = post_action(body, len, &status);
    }
    if (!sent) {
        ESP_LOGE(TAG, "ACTION_TRANSPORT_FAIL %s heap=%u", name, (unsigned)esp_get_free_heap_size());
        return;
    }
    ESP_LOGI(TAG, "ACTION_RESULT %s status=%d heap=%u", name, status,
             (unsigned)esp_get_free_heap_size());
    switch (status) {
    case 200:
        apply_success(a);
        break;
    case 400:
        ESP_LOGE(TAG, "ACTION_400 %s 参数非法或任务不在候选", name);
        break;
    case 403:
        ESP_LOGE(TAG, "ACTION_403 %s 鉴权失败", name);
        break;
    case 404:
        ESP_LOGE(TAG, "ACTION_404 %s 目标不存在", name);
        break;
    case 409:
        // 状态冲突：不重试同一动作，改为立即重新轮询。
        ESP_LOGE(TAG, "ACTION_409 %s 状态冲突，改用重新轮询", name);
        atomic_store(&force_poll, true);
        break;
    default:
        ESP_LOGE(TAG, "ACTION_%d %s 未预期状态码", status, name);
        break;
    }
}

// ---------- 任务与对外接口 ----------

void remind_debug_apply(const char *body) {
    cJSON *root = cJSON_Parse(body);
    if (!root || !cJSON_IsObject(root)) {
        ESP_LOGE(TAG, "INJECT_JSON_FAIL");
        cJSON_Delete(root);
        return;
    }
    remind_lock();
    store.now = copy_int(field(root, "now"), 0);
    prune_reminders(&store);
    parse_confirm(&store, field(root, "confirm"));
    parse_requests(&store, field(root, "requests"));
    parse_reminders(&store, field(root, "reminders"));
    unsigned confirm_n = store.confirm_count;
    unsigned request_n = store.request_count;
    unsigned reminder_n = store.reminder_count;
    remind_unlock();
    cJSON_Delete(root);
    ESP_LOGI(TAG, "INJECT_OK confirm=%u requests=%u reminders=%u", confirm_n, request_n, reminder_n);
}

static void poll_task_main(void *arg) {
    (void)arg;
    int64_t last = esp_timer_get_time();
    for (;;) {
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(TODO_POLL_INTERVAL_MS));
        act_t a;
        while (actions && xQueueReceive(actions, &a, 0) == pdTRUE) do_action(&a);
        int64_t now = esp_timer_get_time();
        if (atomic_load(&force_poll) || now - last >= (int64_t)TODO_POLL_INTERVAL_MS * 1000) {
            atomic_store(&force_poll, false);
            last = now;
            do_poll();
        }
    }
}

void remind_init(void) {
    store.ringing = -1;
    store_lock = xSemaphoreCreateMutex();
    actions = xQueueCreate(4, sizeof(act_t));
    if (!store_lock || !actions ||
        xTaskCreate(poll_task_main, "todo_poll", 6144, NULL, 5, &poll_task) != pdPASS) {
        ESP_LOGE(TAG, "TODO_POLL_INIT_FAILED");
        return;
    }
    ESP_LOGI(TAG, "TODO_POLL_READY interval=%d ms heap=%u", TODO_POLL_INTERVAL_MS,
             (unsigned)esp_get_free_heap_size());
}

void remind_request_poll(void) {
    atomic_store(&force_poll, true);
    if (poll_task) xTaskNotifyGive(poll_task);
    ESP_LOGI(TAG, "POLL_REQUESTED");
}

static bool enqueue(const act_t *a) {
    if (!actions || !poll_task) return false;
    if (xQueueSend(actions, a, 0) != pdTRUE) {
        ESP_LOGE(TAG, "ACTION_QUEUE_FULL kind=%d", (int)a->kind);
        return false;
    }
    xTaskNotifyGive(poll_task);
    return true;
}

bool remind_send_confirm(const char *task_id, int due_version) {
    act_t a = {.kind = ACT_CONFIRM, .due_version = due_version};
    snprintf(a.task_id, sizeof(a.task_id), "%s", task_id);
    return enqueue(&a);
}

bool remind_send_choose(const char *request_id, const char *task_id) {
    act_t a = {.kind = ACT_CHOOSE};
    snprintf(a.request_id, sizeof(a.request_id), "%s", request_id);
    snprintf(a.task_id, sizeof(a.task_id), "%s", task_id);
    return enqueue(&a);
}

bool remind_send_dismiss(const char *request_id) {
    act_t a = {.kind = ACT_DISMISS};
    snprintf(a.request_id, sizeof(a.request_id), "%s", request_id);
    return enqueue(&a);
}

bool remind_send_ack(const char *task_id, int due_version) {
    act_t a = {.kind = ACT_ACK, .due_version = due_version};
    snprintf(a.task_id, sizeof(a.task_id), "%s", task_id);
    return enqueue(&a);
}

int remind_next_ring(void) {
    int found = -1;
    if (!remind_trylock(30)) return -1;  // 主循环调用，绝不长时间阻塞
    if (store.ringing < 0) {
        for (unsigned i = 0; i < store.reminder_count; ++i) {
            todo_reminder_t *r = &store.reminder[i];
            if (r->acked || r->rung || !r->pending_ring) continue;
            r->pending_ring = false;
            store.ringing = (int)i;
            found = (int)i;
            ESP_LOGI(TAG, "REMINDER_RING task=%s due_version=%d recording=%u", r->task_id,
                     r->due_version, probe_recording() ? 1u : 0u);
            break;
        }
    }
    remind_unlock();
    return found;
}

void remind_ring_done(int index) {
    char task_id[TODO_ID_LEN] = {0};
    int version = 0;
    remind_lock();
    if (index >= 0 && (unsigned)index < store.reminder_count) {
        todo_reminder_t *r = &store.reminder[index];
        r->rung = true;
        note_version(&store, r->task_id, r->due_version, true);
        snprintf(task_id, sizeof(task_id), "%s", r->task_id);
        version = r->due_version;
    }
    store.ringing = -1;
    remind_unlock();
    if (task_id[0]) {
        ESP_LOGI(TAG, "REMINDER_RUNG task=%s due_version=%d -> ack", task_id, version);
        remind_send_ack(task_id, version);
    }
}

void remind_ring_retry(int index) {
    char task_id[TODO_ID_LEN] = {0};
    int version = 0;
    remind_lock();
    if (index >= 0 && (unsigned)index < store.reminder_count) {
        todo_reminder_t *r = &store.reminder[index];
        // 没听到声音：回到待响状态，不写 rung、不 note_version、不 ACK。
        r->pending_ring = true;
        r->rung = false;
        snprintf(task_id, sizeof(task_id), "%s", r->task_id);
        version = r->due_version;
    }
    store.ringing = -1;
    remind_unlock();
    if (task_id[0]) {
        ESP_LOGW(TAG, "REMINDER_RETRY task=%s due_version=%d reason=chime_failed", task_id,
                 version);
    }
}

bool remind_ringing(void) {
    bool ringing;
    remind_lock();
    ringing = store.ringing >= 0;
    remind_unlock();
    return ringing;
}

void remind_log_counts(void) {
    remind_lock();
    unsigned pending = 0;
    for (unsigned i = 0; i < store.reminder_count; ++i)
        if (!store.reminder[i].acked) pending++;
    ESP_LOGI(TAG, "POLLSTATUS now=%lld confirm=%u requests=%u reminders=%u pending=%u ringing=%d "
             "polls=%u fails=%u heap=%u",
             (long long)store.now, store.confirm_count, store.request_count, store.reminder_count,
             pending, store.ringing, store.polls, store.poll_fails,
             (unsigned)esp_get_free_heap_size());
    for (unsigned i = 0; i < store.confirm_count; ++i)
        ESP_LOGI(TAG, "  confirm[%u] task=%s due_version=%d due=%s", i, store.confirm[i].task_id,
                 store.confirm[i].due_version, store.confirm[i].due);
    for (unsigned i = 0; i < store.request_count; ++i)
        ESP_LOGI(TAG, "  request[%u] id=%s kind=%s unrecognized=%u candidates=%u", i,
                 store.request[i].request_id, store.request[i].kind,
                 (unsigned)store.request[i].time_unrecognized, store.request[i].candidate_count);
    for (unsigned i = 0; i < store.reminder_count; ++i)
        ESP_LOGI(TAG, "  reminder[%u] task=%s due_version=%d rung=%u acked=%u", i,
                 store.reminder[i].task_id, store.reminder[i].due_version,
                 (unsigned)store.reminder[i].rung, (unsigned)store.reminder[i].acked);
    remind_unlock();
}
