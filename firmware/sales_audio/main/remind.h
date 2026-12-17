#pragma once

#include <stdbool.h>
#include <stdint.h>

// 设备侧待办 / 提醒（SubTask 3.3 轮询 + 4.1/4.2/4.3 三个界面状态）。
// 所有结构体定长；JSON 解析完立即释放 cJSON 树，只保留下面这些字段。

enum {
    TODO_ID_LEN = 40,
    TODO_TEXT_LEN = 96,
    TODO_DUE_LEN = 48,
    TODO_KIND_LEN = 16,
    TODO_OWNER_LEN = 32,
    TODO_MAX_CONFIRM = 4,
    TODO_MAX_REQUESTS = 3,
    TODO_MAX_CANDIDATES = 4,
    TODO_MAX_REMINDERS = 3,
    TODO_MAX_FIRED = 8,
    TODO_POLL_INTERVAL_MS = 5000,
    TODO_POLL_BUF = 6144,
    TODO_ACTION_MAX = 4096,
};

// confirm 数组的一项。due / due_at / owner 允许为 null。
typedef struct {
    char task_id[TODO_ID_LEN];
    char content[TODO_TEXT_LEN];
    char due[TODO_DUE_LEN];
    int64_t due_at;
    int due_version;
    char owner[TODO_OWNER_LEN];
} todo_confirm_t;

// requests[].candidates 的一项。
typedef struct {
    char task_id[TODO_ID_LEN];
    char content[TODO_TEXT_LEN];
    char due[TODO_DUE_LEN];
    int64_t due_at;
    int score;
} todo_candidate_t;

// requests 数组的一项。time_unrecognized 为 true 时只能 dismiss，不能 choose。
typedef struct {
    char request_id[TODO_ID_LEN];
    char kind[TODO_KIND_LEN];
    char referent[TODO_TEXT_LEN];
    char new_due[TODO_DUE_LEN];
    int64_t new_due_at;
    bool time_unrecognized;
    unsigned candidate_count;
    todo_candidate_t candidates[TODO_MAX_CANDIDATES];
} todo_request_t;

// reminders 数组的一项。投递是 at-most-once，fired/rung/acked 由固件自己维护。
typedef struct {
    char task_id[TODO_ID_LEN];
    char content[TODO_TEXT_LEN];
    char due[TODO_DUE_LEN];
    int64_t due_at;
    int due_version;
    int64_t fired_at;
    bool pending_ring;  // 已收到、等待响铃（录音中会一直等）
    bool rung;          // 已经响过
    bool acked;         // ack_reminder 已成功
} todo_reminder_t;

// 本地记录：某个 task 目前已知的最大 due_version，以及是否已经为它响过铃。
typedef struct {
    char task_id[TODO_ID_LEN];
    int due_version;
    bool fired;
} todo_fired_t;

typedef struct {
    int64_t now;
    unsigned confirm_count;
    todo_confirm_t confirm[TODO_MAX_CONFIRM];
    unsigned request_count;
    todo_request_t request[TODO_MAX_REQUESTS];
    unsigned reminder_count;
    todo_reminder_t reminder[TODO_MAX_REMINDERS];
    unsigned fired_count;
    todo_fired_t fired[TODO_MAX_FIRED];
    int ringing;  // 当前正在响铃的 reminder 下标，-1 表示没有
    unsigned polls;      // 成功轮询次数
    unsigned poll_fails; // 失败次数（网络 / 非 200 / JSON）
    int64_t last_poll_us;
} todo_store_t;

// 启动轮询任务（需在 app_main 里、Wi-Fi 启动后调用）。
void remind_init(void);

// 读写 store 必须持锁；UI 与轮询任务共用。
void remind_lock(void);
void remind_unlock(void);
// 有界等待，供主循环使用：拿不到就返回 false，主循环不阻塞。
bool remind_trylock(uint32_t timeout_ms);
const todo_store_t *remind_store(void);

// 立即轮询一次（串口 poll 命令 / 409 之后）。
void remind_request_poll(void);

// 调试用：把一段 poll 响应 JSON 直接喂进解析路径（串口 inject 命令）。
// 不发网络请求，用于无人值守时把界面推到待确认 / 点选 / 提醒页做验证。
void remind_debug_apply(const char *body);

// 打印当前条数与高亮项（串口 pollstatus 用）。
void remind_log_counts(void);

// 取下一条待响铃的提醒并置为 ringing；没有则返回 -1。
int remind_next_ring(void);
// 响铃结束（自然结束或被按键打断）后调用：标记已响并排队 ack_reminder。
void remind_ring_done(int index);
// 提示音失败：保留待响、不 ACK；由调用方在退避后重新触发。
void remind_ring_retry(int index);
// 当前是否正在响铃（任意按键停止用）。
bool remind_ringing(void);

// 以下四个只是入队，真正的 HTTP 在轮询任务里做，不会阻塞主循环。
bool remind_send_confirm(const char *task_id, int due_version);
bool remind_send_choose(const char *request_id, const char *task_id);
bool remind_send_dismiss(const char *request_id);
bool remind_send_ack(const char *task_id, int due_version);
