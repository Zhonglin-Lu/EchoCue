"""Receive badge audio slices, export PCM WAV files and queue each session for ASR.

同时提供工牌侧的轮询与动作接口：设备是纯 HTTP 客户端，服务端没有推送能力，
提醒、待确认任务与待点选的改期请求都要靠设备主动轮询取回。

================== 受控测试期声明（务必先读） ==================
当前处于受控测试期：
  * 传输仍是明文 HTTP，HTTPS 尚未落实；
  * 鉴权只有一把「全设备共享密钥」（请求头 X-Device-Key），逐设备认证尚未落实；
  * 因此只允许用虚构音频做测试，**不得采集真实课堂或真实会议录音**。
正式试用前必须先补上 HTTPS 与逐设备密钥。

================== 1) 轮询：GET /v1/device/<device>/poll ==================
请求头：X-Device-Key: <64 位十六进制，与服务端共享密钥一致>
响应：200 application/json
    {
      "now": 1796000000,                  # 服务端当前时间，epoch 秒
      "confirm": [                        # status 为 pending、等待用户确认的任务
        {"task_id": "t_...", "content": "...", "due": "周三",
         "due_at": "2026-12-09T09:00:00", "due_version": 1, "owner": "self"}
      ],
      "requests": [                       # state 为 needs_choice 的改期请求
        {"request_id": "r_...", "kind": "reschedule", "referent": "初稿",
         "new_due": "周五晚八点", "new_due_at": "2026-12-11T20:00:00",
         "time_unrecognized": false,
         "candidates": [{"task_id": "t_...", "content": "...", "due": "周三",
                         "due_at": "...", "score": 0.82}]}
      ],
      "reminders": [                      # 到点且尚未提醒的任务
        {"task_id": "t_...", "content": "...", "due": "...", "due_at": "...",
         "due_version": 2, "fired_at": 1796000000}
      ]
    }
due / due_at / owner / new_due_at / fired_at 允许为 null（时间解析不出绝对时间时 due_at 为 null）。

提醒投递与「只响一次」：
  * reminders 由 tasks.due_reminders 选出，**放进响应即视为已投递**：服务端在同一个
    请求里就把提醒记录改写成 fired 并落盘（at-most-once），重复轮询不再返回同一条。
  * 服务端只保证 at-most-once：已投递给设备的提醒无法撤回、也不会重发。设备离线、丢包
    或响铃失败都会让这一条提醒永久丢失，所以设备轮询间隔不能太长。

过期提醒约定（设备端必须实现）：
  * 每条提醒都带 due_version；任务改期时 due_version 加一，基于旧 due 的提醒随之作废。
  * 设备拿到提醒后必须先比对本地已知的 due_version：若本地记录的值更大（说明任务在此
    期间又改过期），**直接丢弃这条提醒，不要响铃**。
  * 响铃后调用 ack_reminder 上报，带上同一份 due_version。
  * 响铃前建议再核对当前时间与 due_at 的差距，落后太多的提醒可以只记录不响铃。

================== 2) 动作：POST /v1/device/<device>/action ==================
请求头：X-Device-Key: <同上>；Content-Type: application/json；Content-Length: 1..4096
请求体（JSON 对象，四种动作）：
    {"action": "confirm",         "task_id": "t_...", "due_version": 1}
    {"action": "choose",          "request_id": "r_...", "task_id": "t_..."}
    {"action": "dismiss_request", "request_id": "r_..."}
    {"action": "ack_reminder",    "task_id": "t_...", "due_version": 2}
响应：200 application/json，含 action / state 以及该动作涉及的 id 与版本，例如
    {"action": "confirm", "state": "confirmed", "task_id": "t_...", "due_version": 1}

状态码：
  200 成功。confirm 对已 confirmed 的任务、dismiss_request 对已放弃的请求按幂等成功处理。
  400 请求体不是合法 JSON 对象、缺字段、字段类型非法（含 choose 的 task_id 不在候选列表里）。
  403 X-Device-Key 缺失或不匹配。
  404 任务或改期请求不存在。
  409 状态冲突：confirm 的任务不是 pending、due_version 与服务端当前值不一致、
      choose 的请求已不是 needs_choice、ack_reminder 没有对应的已投递提醒。
  500 存储读写失败。
出错时响应体为 {"error": "...", ...}，设备应记录后重新轮询。

================== 3) 与上传链路的关系 ==================
音频分片上传仍是 POST /v1/audio/<device>/<session>/slice/<n> 与
POST /v1/audio/<device>/<session>/finish/<count>/<frames>。
分片总超时按分片大小换算（20 秒下限、120 秒上限）；finish 失败时 409 响应体
为 JSON，missing 列出缺失的分片序号（旧固件忽略响应体即可）。合成 WAV 在全局锁
外完成，job.json 只在 WAV 落盘后原子发布，启动时会修复上次崩溃留下的半发布状态。
任务数据落在 <output>/memories/<device>.json，由 cloud/store.py 管理。

================== 4) 事件拉取：GET /v1/events?cursor=N&limit=M ==================
给 Agent Team 的只读接口，与设备协议无关，不引入推送。鉴权同样用共享密钥
（X-Device-Key），因此只适合在内网/受控测试期使用。
响应：200 application/json
    {
      "events": [                         # 按发生顺序，每条都是一个记忆变更
        {"event_id": "e_...", "type": "memory.added|memory.rescheduled|
         memory.confirmed|memory.completed|memory.dismissed",
         "device": "<12 位设备 id>", "memory_id": "t_...", "memory_type": "todo",
         "revision": "added|due:<n>|status:<s>", "at": 1796000000.0,
         "memory": {...}}                 # 变更后的完整记忆快照
      ],
      "next_cursor": 3, "has_more": false, "total": 3
    }
cursor 是「已消费的事件条数」，从 0 开始；读取不改变日志，处理成功后再用 next_cursor
继续拉取。同一段重复拉取会重复返回同样的事件（at-least-once），消费端按 event_id 去重。
limit 默认 100，范围 1..500；cursor 超过末尾按末尾处理。事件日志在 <output>/events.jsonl，
只追加、不改写；同一变更重复提交只产生一个事件。
400 表示 cursor / limit 非法，403 表示密钥缺失或不匹配。

================== 5) 运维接口 ==================
GET /healthz 不需要鉴权，返回 uptime_seconds、data_free_bytes、sessions_on_disk、
orphan_sessions 等计数，不含设备 id、密钥或文件路径。
磁盘低于 ECHOCUE_MIN_FREE_BYTES（默认 500 MB）时，新会话的 slice 与 finish 返回 503，
已有会话继续收片与合成。请求日志为单行 JSON（method/path/status/duration_ms/bytes），
路径中的设备 id 只保留前 6 位，64 位十六进制密钥会被脱敏。

未 finish 且没有 job.json 的会话目录可用以下命令只读检查；只有显式给出小时数才会删除：
    python3 receiver.py --output data --report-orphans
    python3 receiver.py --output data --report-orphans --cleanup-orphans-hours 24

启动时会打印一行 DATA_USAGE（总字节数、会话数、WAV/transcript/events 各自的字节与文件数），
只统计不删除。过期数据的清理走独立命令，默认 dry-run 之外才真正删除：
    python3 retention.py --data data --dry-run
    python3 retention.py --data data

================== 6) 每设备限流 ==================
slice / finish / poll 各自一个内存令牌桶，按设备 id 隔离，互不影响；超限返回
429 application/json（含 bucket 与 retry_after），并带 Retry-After 响应头（整数秒）。
默认值见 cloud/ratelimit.py，均可用 ECHOCUE_RL_<桶>_RATE / _BURST 覆盖；
设备空闲 10 分钟后桶自动回收。默认值按 32 KB/s 实时留了约 20 倍余量，
正常上传一个会话不会触发限流。

================== 7) 设备凭据（默认关闭） ==================
默认 ECHOCUE_AUTH_MODE=shared、ECHOCUE_REQUIRE_SIGNATURE=0，行为与升级前完全一致：
X-Device-Key 必须等于 receiver.key，未签名请求照常放行。
  * ECHOCUE_AUTH_MODE=device：按 <output>/devices.json 校验逐设备密钥，
    未登记或 enabled=false 的设备返回 403；共享密钥不再能访问设备接口。
    用 python3 auth.py --data <output> --add-device <12 位设备 id> 登记并打印密钥。
  * ECHOCUE_REQUIRE_SIGNATURE=1：所有设备请求必须带 X-Device-Timestamp 与
    X-Device-Signature，否则 401 并返回错误码（auth.signature_required /
    auth.bad_timestamp / auth.stale_timestamp / auth.bad_signature / auth.replay）。
    待签字符串与 HMAC key 见 cloud/auth.py 顶部说明。
事件接口 /v1/events 始终只用共享密钥，不随设备模式变化。
"""

import argparse
import json
import math
import os
import re
import secrets
import shutil
import sys
import threading
import time
import wave
import weakref
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import auth
import ratelimit

RATE = 16000
FRAME_BYTES = 640
FRAMES_PER_SECOND = 50
FRAMES_PER_SLICE = 500
SLICE_BYTES = FRAME_BYTES * FRAMES_PER_SLICE
MAX_SLICES = 180
JOB_NAME = "job.json"
PREFIX = re.compile(r"/v1/audio/([a-f0-9]{12})/([a-f0-9]{24})/"
                    r"(?:slice/(\d{1,3})|finish/(\d{1,3})/(\d{1,5}))")
DEVICE_ROUTE = re.compile(r"/v1/device/([a-f0-9]{12})/(poll|action)")
EVENTS_PATH = "/v1/events"
KEY = re.compile(r"[a-f0-9]{64}")
# 数据目录里只有 <session>.wav / <session>.tmp / <session>.part 属于接收端。
SESSION_FILE = re.compile(r"[a-f0-9]{24}\.(?:wav|tmp|part)")
SESSION_DIR = re.compile(r"[a-f0-9]{24}")
DEVICE_DIR = re.compile(r"[a-f0-9]{12}")
ACTIONS = ("confirm", "choose", "dismiss_request", "ack_reminder")
MAX_ACTION_BYTES = 4096
# 分片总超时：按最大分片大小换算，8 KiB/s 是仍接受的最低速率；
# 5 秒余量覆盖 chunk 头与 TCP 重传抖动；20 秒下限保住短尾片，
# 120 秒上限避免慢连接长期占用处理线程。
MIN_SLICE_RATE = 8 * 1024
SLICE_TIMEOUT_MARGIN = 5.0
SLICE_TIMEOUT_MIN = 20.0
SLICE_TIMEOUT_MAX = 120.0
# 磁盘水位：低于该值时拒绝新会话，已有会话继续。环境变量可覆盖（字节，0 表示关闭）。
MIN_FREE_BYTES = 500 * 1024 * 1024
MIN_FREE_ENV = "ECHOCUE_MIN_FREE_BYTES"
# poll 响应硬上限：固件 TODO_POLL_BUF=6144，留出 644 B 余量给 HTTP/JSON 解析。
POLL_MAX_BYTES = 5500
# 设备侧定长字段（remind.h）：服务端先按字节截断，避免单条超长把整页撑爆。
DEVICE_TEXT_LIMITS = {"content": 96, "due": 48, "owner": 32,
                      "referent": 96, "kind": 16, "new_due": 48}
# 输入上限：合法请求最长路径约 70 字符、头部 5 个左右，这里留足余量。
# 超限在 parse_request 阶段直接拒绝（414 / 431），不进入路由与业务逻辑。
MAX_URL_LENGTH = 2048
MAX_HEADER_COUNT = 32
MAX_HEADER_BYTES = 8192
MAX_HEADER_LINE = 2048
# 合法设备每片 500 个 chunk（一帧一个），留 8 倍余量；防 1 字节 chunk 洪水。
MAX_CHUNKS_PER_SLICE = 4096


def _clip_text(value, field):
    """按设备定长字段的 UTF-8 字节数截断，避免半个汉字。"""
    if not isinstance(value, str):
        return value
    limit = DEVICE_TEXT_LIMITS[field]
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", "ignore")


def _poll_size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _int_param(params, name, default):
    """取一个整数查询参数；缺省用默认值，非法值抛 ValueError。"""
    values = params.get(name)
    if not values:
        return default
    try:
        return int(values[-1])
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None


def _time_key(value):
    """同类按时间升序；缺时间的排最后。"""
    return (value is None, value or "")


def _append_within_cap(payload, name, view):
    payload[name].append(view)
    if _poll_size(payload) <= POLL_MAX_BYTES:
        return True
    payload[name].pop()
    return False


def slice_timeout(size=SLICE_BYTES):
    """Deadline for one chunked slice, scaled by its maximum size.

    The device sends chunked bodies without Content-Length, so the deadline is
    derived from the largest possible slice. A 320,000-byte slice at 8 KiB/s
    needs about 40 s and gets a 5 s margin instead of the old fixed 20 s.
    """
    scaled = math.ceil(size / MIN_SLICE_RATE) + SLICE_TIMEOUT_MARGIN
    return min(SLICE_TIMEOUT_MAX, max(SLICE_TIMEOUT_MIN, scaled))


def min_free_bytes_from_env(default=MIN_FREE_BYTES):
    """Read the disk watermark from the environment; invalid values fall back."""
    raw = os.environ.get(MIN_FREE_ENV)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"WARNING invalid {MIN_FREE_ENV}={raw!r}; using {default}", flush=True)
        return default
    if value < 0:
        print(f"WARNING negative {MIN_FREE_ENV}={raw!r}; using {default}", flush=True)
        return default
    return value


def short_device(device):
    """Device id for logs: first 6 hex chars only."""
    return f"{device[:6]}******" if len(device) == 12 else "unknown"


def redact_device_path(path):
    """Mask the device directory inside an absolute data path used in logs."""
    return re.sub(r"([/\\])([a-f0-9]{6})[a-f0-9]{6}(?=[/\\])", r"\1\2******", str(path))


def redact_path(path):
    """Remove keys and most of the device id before a path reaches any log line."""
    safe = re.sub(r"[0-9a-fA-F]{64}", "<redacted-key>", path)
    safe = re.sub(r"(/v1/(?:audio|device)/[a-f0-9]{6})[a-f0-9]{6}", r"\1******", safe)
    return safe[:200]


def validate_ids(device, session_id=None):
    """路径白名单：设备 12 位、会话 24 位小写十六进制，别的形状一律拒绝。

    路由正则已经限制了形状，这里再做一次「拼路径之前」的强制校验：
    以后新增路由忘了写正则可控字符时，也不会把 ../、绝对路径、Unicode 变体带进文件系统。
    """
    if not isinstance(device, str) or not DEVICE_DIR.fullmatch(device):
        raise ValueError("invalid device id")
    if session_id is not None and (not isinstance(session_id, str)
                                   or not SESSION_DIR.fullmatch(session_id)):
        raise ValueError("invalid session id")


def session_path(root, device, session_id):
    """拼出会话目录，并确认解析后仍在数据根目录内（防符号链接逃逸）。"""
    validate_ids(device, session_id)
    base = Path(root).resolve()
    candidate = base / device / session_id
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError("session path escapes data root")
    return candidate


def session_is_orphan(session):
    """True for a session dir that has files but neither job.json nor a WAV.

    A just-created empty dir is not counted; an upload in progress is (it has
    slices but no finish yet), which is why the report prints file counts and
    ages instead of deleting by default.
    """
    session = Path(session)
    if session.is_symlink():
        return False
    if (session / JOB_NAME).exists() or session.with_suffix(".wav").exists():
        return False
    try:
        return any(item.is_file() for item in session.iterdir())
    except OSError:
        return False


def find_orphans(output):
    """List unfinished session dirs with their size and newest file time."""
    orphans = []
    for session in sorted(Path(output).glob("*/*")):
        if not session.is_dir() or session.is_symlink():
            continue
        if (not DEVICE_DIR.fullmatch(session.parent.name)
                or not SESSION_DIR.fullmatch(session.name)
                or not session_is_orphan(session)):
            continue
        try:
            files = [item for item in session.iterdir() if item.is_file()]
            stats = [item.stat() for item in files]
        except OSError:
            continue
        if not files:
            continue
        orphans.append({
            "device": session.parent.name,
            "session": session.name,
            "path": session,
            "files": len(files),
            "bytes": sum(stat.st_size for stat in stats),
            "newest": max(stat.st_mtime for stat in stats),
        })
    return orphans


def report_orphans(output, cleanup_hours=None, now=None):
    """Report (and only if explicitly asked, delete) unfinished session dirs.

    ``cleanup_hours=None`` is read-only. Age comes from the newest file in the
    session, not the directory mtime, so a large upload is judged by its last
    slice rather than when the directory happened to be created.
    """
    now = time.time() if now is None else now
    orphans = find_orphans(output)
    total_files = total_bytes = deleted = 0
    for item in orphans:
        age_hours = max(0.0, (now - item["newest"]) / 3600.0)
        print(f"ORPHAN_SESSION device={short_device(item['device'])} "
              f"session={item['session']} files={item['files']} bytes={item['bytes']} "
              f"age_hours={age_hours:.1f}", flush=True)
        total_files += item["files"]
        total_bytes += item["bytes"]
        if cleanup_hours is not None and age_hours >= cleanup_hours:
            try:
                shutil.rmtree(item["path"])
            except OSError as error:
                print(f"ORPHAN_DELETE_FAILED session={item['session']} "
                      f"error={type(error).__name__}: {error}", flush=True)
            else:
                deleted += 1
                print(f"ORPHAN_DELETED session={item['session']}", flush=True)
    print(f"ORPHAN_SUMMARY count={len(orphans)} files={total_files} bytes={total_bytes} "
          f"deleted={deleted} cleanup_hours={cleanup_hours}", flush=True)
    return {"count": len(orphans), "files": total_files, "bytes": total_bytes,
            "deleted": deleted}


def task_model():
    """延迟导入任务模型与存储层：音频上传链路不依赖它们。"""
    import store
    import tasks
    return store, tasks


class AudioServer(ThreadingHTTPServer):
    daemon_threads = True
    # 默认 listen backlog 只有 5；设备一多（10 台同时上传 + 轮询）会出现 SYN 重试，
    # 表现为 poll 延迟整 1 秒。128 够覆盖几十台设备的瞬时并发。
    request_queue_size = 128
    # 用 __new__ 构造的测试替身不会走 __init__；这些默认值让它们也能调用 check_disk。
    min_free_bytes = MIN_FREE_BYTES
    _started_at = None
    _disk_state = None
    _disk_lock = threading.Lock()
    locks_lock = threading.Lock()
    session_locks = weakref.WeakValueDictionary()
    poll_seen = {}
    limiter = None          # 测试替身默认不限流；真实实例在 __init__ 里创建
    credentials = None      # 测试替身默认回退到老的共享密钥校验；真实实例在 __init__ 里创建

    def __init__(self, address, output, key, min_free_bytes=None):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.key = key
        self.lock = threading.Lock()          # 只保护索引/状态：sealing、WAV/job 发布
        self.locks_lock = threading.Lock()    # 保护 session_locks 索引
        self.session_locks = weakref.WeakValueDictionary()
        self.poll_seen = {}                   # 设备 -> {confirm/requests: 已下发的 id}
        self.assembly_cv = threading.Condition()
        self.assemblies = set()   # 正在 finish 的会话，防止同一会话并发重复合成
        self.sealing = set()      # 已通过校验、正在发布 WAV 的会话
        self.min_free_bytes = (min_free_bytes_from_env() if min_free_bytes is None
                               else int(min_free_bytes))
        self.limiter = ratelimit.Limiter(ratelimit.limits_from_env())
        self.credentials = auth.credentials_from_env(self.key, self.output)
        self._started_at = time.monotonic()
        self._disk_state = None
        self.check_disk()         # 启动时打一次水位日志；低水位不阻止启动
        super().__init__(address, AudioHandler)

    def _session_lock(self, session):
        """Per-session lock: slice writes and the seal window for this session."""
        key = str(session)
        with self.locks_lock:
            lock = self.session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self.session_locks[key] = lock
            return lock

    def disk_free(self):
        """Data directory free bytes; None means it cannot be determined."""
        try:
            return shutil.disk_usage(self.output).free
        except OSError:
            return None

    def check_disk(self):
        """Return (free_bytes, low) and log only when crossing the watermark."""
        free = self.disk_free()
        low = free is not None and free < self.min_free_bytes
        with self._disk_lock:
            if self._disk_state != low:
                if low or self._disk_state is not None:
                    print(f"DISK_{'LOW' if low else 'OK'} free={free} "
                          f"threshold={self.min_free_bytes}", flush=True)
                self._disk_state = low
        return free, low

    def health(self):
        """Low-cost health payload: counts and bytes only, never ids or paths."""
        free, low = self.check_disk()
        sessions = orphan_sessions = 0
        try:
            for item in self.output.glob("*/*"):
                if (item.is_dir() and not item.is_symlink()
                        and SESSION_DIR.fullmatch(item.name)
                        and DEVICE_DIR.fullmatch(item.parent.name)):
                    sessions += 1
                    if session_is_orphan(item):
                        orphan_sessions += 1
        except OSError:
            sessions = orphan_sessions = None
        uptime = 0.0 if self._started_at is None else time.monotonic() - self._started_at
        return {
            "status": "degraded" if low else "ok",
            "uptime_seconds": round(uptime, 1),
            "data_free_bytes": free,
            "min_free_bytes": self.min_free_bytes,
            "disk_low": low,
            "sessions_on_disk": sessions,
            "orphan_sessions": orphan_sessions,
            "active_sessions": len(self.assemblies),
        }

    @staticmethod
    def _session_key(session):
        return str(session)

    def save_slice(self, session, seq, pcm):
        part = session / f"{seq:03d}.pcm"
        with self._session_lock(session):
            if part.exists():
                return 204 if part.read_bytes() == pcm else 409
            with self.lock:
                if (self._session_key(session) in self.sealing
                        or session.with_suffix(".wav").exists()):
                    return 409
            if not session.exists():
                # 低水位只拦新会话；已有会话允许继续收片。
                _, low = self.check_disk()
                if low:
                    print(f"REJECT disk_low slice dev={short_device(session.parent.name)}",
                          flush=True)
                    return 503
            session.mkdir(parents=True, exist_ok=True)
            pending = part.with_suffix(".tmp")
            try:
                # 320 KB 写盘不持全局锁，只占本会话锁；其他会话和 poll 不受影响。
                pending.write_bytes(pcm)
                pending.replace(part)
            except Exception:
                pending.unlink(missing_ok=True)
                raise
        return 204

    def finish(self, session, count, frames):
        """校验、合成并发布一个会话，返回 (状态码, 响应体)；成功时响应体为 None。

        合成与落盘在全局锁外完成，全局锁只保护分片校验、sealing 标记与两次 rename。
        同一会话的 finish 由 assembly_cv 串行化，后来者等前者发布完直接返回 204。
        """
        if (not 1 <= count <= MAX_SLICES
                or not (count - 1) * FRAMES_PER_SLICE < frames <= count * FRAMES_PER_SLICE):
            return 400, {"error": "invalid slice count or frame count",
                         "count": count, "frames": frames}
        key = self._session_key(session)
        with self.assembly_cv:
            while key in self.assemblies:
                self.assembly_cv.wait()
            self.assemblies.add(key)
        try:
            return self._finish(session, count, frames)
        finally:
            with self.assembly_cv:
                self.assemblies.discard(key)
                self.assembly_cv.notify_all()

    def _finish(self, session, count, frames):
        key = self._session_key(session)
        # 本会话锁只覆盖“收尾判定 + 封口”：与 save_slice 的写盘串行，
        # 但合成、fsync、写 WAV 都在锁外，不影响其他会话和 poll。
        with self._session_lock(session):
            # 每次 finish 都检查水位；低水位只拒绝尚未建立的新会话。
            _, low = self.check_disk()
            if low and not session.exists():
                print(f"REJECT disk_low finish dev={short_device(session.parent.name)}",
                      flush=True)
                return 503, {"error": "insufficient disk space"}
            self.recover_session(session, drop_dangling=False)
            wav = session.with_suffix(".wav")
            job = session / JOB_NAME
            with self.lock:
                wav_ready, job_ready = wav.exists(), job.exists()
                if job_ready and not wav_ready:
                    # 旧状态：job 指向不存在的 WAV，删掉旧 job 并按本次请求重建。
                    job.unlink(missing_ok=True)
                    job_ready = False
            if wav_ready and job_ready:
                # 已发布：PCM 可能已被删，重复 finish 必须继续返回 204；
                # 顺手重试上次失败的 PCM 清理。
                self._cleanup_pcm(session)
                return 204, None
            parts, missing, invalid, unexpected = self._inspect(session, count, frames)
            if missing or invalid or unexpected:
                return 409, {"error": "finish mismatch", "missing": missing,
                             "invalid": invalid, "unexpected": unexpected,
                             "expected": count}
            with self.lock:
                self.sealing.add(key)

        job_tmp = wav_tmp = None
        created_wav = False
        pcm_removed = 0
        try:
            # 提交顺序：job.json.tmp（意图）→ WAV → fsync → 删 PCM → job.json。
            # 崩在任一步都能被恢复补齐；删 PCM 失败不阻断 job 发布。
            if not job_ready:
                job_tmp = self._write_job_intent(session, frames, count)
            if not wav_ready:
                wav_tmp = self._assemble_wav(session, parts)
                with self.lock:
                    wav_tmp.replace(wav)
                    wav_tmp = None
                    created_wav = True
            self._fsync(wav)
            pcm_removed = self._cleanup_pcm(session)
            if job_tmp is not None:
                with self.lock:
                    self._publish(job_tmp, job)
                    job_tmp = None
            if created_wav:
                print(f"SAVED {redact_device_path(wav)} ({frames / FRAMES_PER_SECOND:.2f} s, "
                      f"{count} slices)", flush=True)
            if not job_ready:
                print(f"QUEUED {redact_device_path(job)}", flush=True)
            return 204, None
        except Exception:
            # PCM 已经删掉一部分时保留 WAV，让恢复路径能补 job，不能把唯一音频回滚掉。
            self._rollback(wav, job, job_tmp, wav_tmp, created_wav,
                           keep_wav=pcm_removed > 0)
            raise
        finally:
            with self.lock:
                self.sealing.discard(self._session_key(session))

    def _rollback(self, wav, job, job_tmp, wav_tmp, created_wav, keep_wav=False):
        """异常回滚：只删除本次调用新建的文件，不动已有 WAV 与分片。"""
        if job_tmp is not None:
            job_tmp.unlink(missing_ok=True)
        if wav_tmp is not None:
            wav_tmp.unlink(missing_ok=True)
        if created_wav and not keep_wav and wav.exists() and not job.exists():
            wav.unlink(missing_ok=True)

    def _cleanup_pcm(self, session):
        """封口后删除本会话的 .pcm；失败只记日志，保留文件供下次启动重试。"""
        removed = failed = bytes_removed = 0
        first_error = None
        try:
            parts = sorted(session.glob("*.pcm"))
        except OSError as error:
            print(f"PCM_DELETE_FAILED {redact_device_path(session)} files=0 "
                  f"first_error={type(error).__name__}: {error}", flush=True)
            return 0
        for part in parts:
            try:
                size = part.stat().st_size
                part.unlink()
                removed += 1
                bytes_removed += size
            except Exception as error:
                failed += 1
                if first_error is None:
                    first_error = f"{type(error).__name__}: {error}"
        if removed:
            print(f"PCM_DELETED {redact_device_path(session)} files={removed} "
                  f"bytes={bytes_removed}", flush=True)
        if failed:
            print(f"PCM_DELETE_FAILED {redact_device_path(session)} files={failed} "
                  f"first_error={first_error}", flush=True)
        return removed

    @staticmethod
    def _inspect(session, count, frames):
        """返回 (按序分片, 缺失序号, 尺寸不符序号, 多余文件名)。

        非末片必须是完整 320000 B；末片允许短尾，只要总帧数等于 finish 声明的
        frames。短尾必须是整帧，且不能超过一个完整分片。
        """
        by_name = {part.name: part for part in session.glob("*.pcm")}
        ordered, missing, invalid = [], [], []
        expected = set()
        for index in range(count):
            name = f"{index:03d}.pcm"
            expected.add(name)
            part = by_name.get(name)
            if part is None:
                missing.append(index)
                continue
            size = part.stat().st_size
            if index < count - 1:
                if size != SLICE_BYTES:
                    invalid.append(index)
                else:
                    ordered.append(part)
            else:
                # 末片：1 帧到一整个分片，且必须整帧。
                if not (0 < size <= SLICE_BYTES) or size % FRAME_BYTES:
                    invalid.append(index)
                else:
                    ordered.append(part)
        unexpected = sorted(set(by_name) - expected)
        if not missing and not invalid and not unexpected:
            actual_frames = sum(part.stat().st_size // FRAME_BYTES for part in ordered)
            if actual_frames != frames and count - 1 not in invalid:
                invalid.append(count - 1)
        invalid.sort()
        return ordered, missing, invalid, unexpected

    def _assemble_wav(self, session, parts):
        """在全局锁外把分片拼成 WAV 临时文件，返回临时路径。

        先写 <session>.part，成功关闭并 fsync 后才改名为 <session>.tmp；
        崩溃留下的 .part 一律视为半成品，恢复时直接丢弃。
        """
        wav = session.with_suffix(".wav")
        partial = session.with_suffix(".part")
        pending = wav.with_suffix(".tmp")
        try:
            with wave.open(str(partial), "wb") as output:
                output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                for part in parts:
                    with part.open("rb") as pcm:
                        while block := pcm.read(64 * 1024):
                            output.writeframesraw(block)
            self._fsync(partial)
            partial.replace(pending)
        except Exception:
            partial.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
            raise
        return pending

    @staticmethod
    def _fsync(path):
        with path.open("rb+") as handle:
            os.fsync(handle.fileno())

    @staticmethod
    def _job_payload(session, frames, count, **extra):
        payload = {
            "device": session.parent.name,
            "session": session.name,
            "wav": session.with_suffix(".wav").name,
            "frames": frames,
            "seconds": round(frames / FRAMES_PER_SECOND, 2),
            "slices": count,
            "status": "pending",
            "attempts": 0,
            "created": time.time(),
        }
        payload.update(extra)
        return payload

    def _write_job_intent(self, session, frames, count, **extra):
        """先写 job.json.tmp，崩溃后恢复进程可据此补齐或丢弃整笔发布。"""
        job_tmp = session / (JOB_NAME + ".tmp")
        payload = self._job_payload(session, frames, count, **extra)
        try:
            job_tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self._fsync(job_tmp)
        except Exception:
            job_tmp.unlink(missing_ok=True)
            raise
        return job_tmp

    @staticmethod
    def _publish(source, target):
        source.replace(target)

    @staticmethod
    def _read_json(path):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None

    def recover_session(self, session, drop_dangling=True):
        """处理一次崩溃留下的半发布状态：能补则补，不能补则清理。"""
        job = session / JOB_NAME
        job_tmp = session / (JOB_NAME + ".tmp")
        wav = session.with_suffix(".wav")
        wav_tmp = wav.with_suffix(".tmp")
        partial = session.with_suffix(".part")
        # .part 是合成到一半的音频，任何恢复路径都不能采用。
        partial.unlink(missing_ok=True)
        if job_tmp.exists():
            payload = self._read_json(job_tmp)
            if payload is not None and payload.get("wav") == wav.name and (
                    wav.exists() or wav_tmp.exists()):
                if wav_tmp.exists() and not wav.exists():
                    wav_tmp.replace(wav)
                elif wav_tmp.exists():
                    wav_tmp.unlink(missing_ok=True)
                if job.exists():
                    job_tmp.unlink(missing_ok=True)
                else:
                    job_tmp.replace(job)
                    print(f"RECOVERED {redact_device_path(job)}", flush=True)
                self._cleanup_pcm(session)
                return
            job_tmp.unlink(missing_ok=True)
            wav_tmp.unlink(missing_ok=True)
        elif wav_tmp.exists():
            wav_tmp.unlink(missing_ok=True)
        if wav.exists() and not job.exists():
            self._adopt_wav(session, wav)
        elif job.exists() and not wav.exists() and drop_dangling:
            job.unlink()
            print(f"DROPPED {redact_device_path(job)} (missing wav)", flush=True)
        if wav.exists() and job.exists():
            # 上次 finish 在删 PCM 或写 job 之间崩溃/失败：补 job 后清掉残留分片。
            self._cleanup_pcm(session)

    def _adopt_wav(self, session, wav):
        """给旧写入顺序遗留的无 job WAV 补一条 job，避免孤儿音频。"""
        try:
            with wave.open(str(wav), "rb") as audio:
                if (audio.getnchannels(), audio.getsampwidth(),
                        audio.getframerate()) != (1, 2, RATE):
                    return
                frames = audio.getnframes() // (FRAME_BYTES // 2)
        except (OSError, wave.Error):
            return
        if frames <= 0:
            return
        count = max(1, math.ceil(frames / FRAMES_PER_SLICE))
        job_tmp = self._write_job_intent(session, frames, count, recovered=True)
        with self.lock:
            self._publish(job_tmp, session / JOB_NAME)
        print(f"ADOPTED {redact_device_path(wav)} ({frames} frames)", flush=True)

    def recover_pending(self):
        """启动时扫描数据目录，修复上次进程崩溃留下的半发布会话。"""
        for job_tmp in sorted(self.output.glob(f"*/*/{JOB_NAME}.tmp")):
            if SESSION_DIR.fullmatch(job_tmp.parent.name):
                self.recover_session(job_tmp.parent)
        for wav in sorted(self.output.glob("*/*.wav")):
            if SESSION_FILE.fullmatch(wav.name):
                self.recover_session(wav.parent / wav.stem)
        for wav_tmp in sorted(self.output.glob("*/*.tmp")):
            if SESSION_FILE.fullmatch(wav_tmp.name):
                self.recover_session(wav_tmp.parent / wav_tmp.stem)
        for partial in sorted(self.output.glob("*/*.part")):
            if SESSION_FILE.fullmatch(partial.name):
                self.recover_session(partial.parent / partial.stem)

    def poll(self, device):
        """组装一次轮询响应：提醒 → 改期请求 → 待确认，按字节封顶分页。

        单个响应不超过 POLL_MAX_BYTES；放不下的条目留到下一次。提醒只放进本次
        响应，但 fired 由 deliver_poll() 在响应成功写出后提交；写失败保持 armed。
        """
        _, tasks = task_model()
        now = time.time()
        with self.lock:
            pending = tasks.list_tasks(self.output, device, ("pending",))
            requests = tasks.list_requests(self.output, device, "needs_choice")
            reminders = tasks.due_reminders(self.output, device, now=now, mark=False)
            reminder_views = sorted(
                (self.reminder_view(task) for task in reminders),
                key=lambda view: (_time_key(view.get("due_at")), view.get("task_id") or ""))
            for view in reminder_views:
                if view.get("fired_at") is None:
                    # 先填 fired_at 再算字节数；否则放得下的条目会因为补字段而超限。
                    view["fired_at"] = now
            request_views = sorted(
                (self.request_view(item) for item in requests),
                key=lambda view: (_time_key(view.get("new_due_at")),
                                  view.get("request_id") or ""))
            confirm_views = sorted(
                (self.task_view(task) for task in pending),
                key=lambda view: (_time_key(view.get("due_at")), view.get("task_id") or ""))
            selected_reminders = []
            payload = {"now": int(now), "confirm": [], "requests": [], "reminders": []}
            stopped = False
            for view in reminder_views:
                if not _append_within_cap(payload, "reminders", view):
                    stopped = True
                    break
                selected_reminders.append(view["task_id"])
            if not stopped:
                stopped = self._fill_page(payload, "requests", request_views, device)
            if not stopped:
                self._fill_page(payload, "confirm", confirm_views, device)
        return payload, selected_reminders, now

    def commit_reminders(self, device, reminder_ids, now):
        """响应已成功写出后再标 fired；写失败时保持 armed，下一次重投。"""
        if not reminder_ids:
            return
        _, tasks = task_model()
        try:
            with self.lock:
                tasks.mark_reminders_fired(self.output, device, reminder_ids, now=now)
        except OSError as error:
            print(f"REMINDER_COMMIT_FAILED device_prefix={device[:6]} "
                  f"count={len(reminder_ids)} error={error}", flush=True)

    def deliver_poll(self, device, send):
        """build → send → commit。send 返回 False 表示响应没有成功写出。"""
        payload, reminder_ids, now = self.poll(device)
        if not send(payload):
            return False
        self.commit_reminders(device, reminder_ids, now)
        return True

    def _fill_page(self, payload, name, views, device):
        """按时间顺序下发未发过的一页；一轮发完后再从头开始。"""
        if not views:
            self.poll_seen.get(device, {}).pop(name, None)
            return False
        key = "request_id" if name == "requests" else "task_id"
        state = getattr(self, "poll_seen", None)
        if state is None:
            state = self.poll_seen = {}
        seen = state.setdefault(device, {}).setdefault(name, set())
        active = {view[key] for view in views}
        seen.intersection_update(active)
        candidates = [view for view in views if view[key] not in seen]
        if not candidates:
            # 当前条目都下发过一轮；重置后开始新循环，避免未确认条目永久消失。
            seen.clear()
            candidates = views
        for view in candidates:
            if not _append_within_cap(payload, name, view):
                return True
            seen.add(view[key])
        return False

    @staticmethod
    def task_view(task):
        """待确认任务 → 设备契约字段（长文本按设备定长截断）。"""
        return {"task_id": task["id"],
                "content": _clip_text(task.get("content"), "content"),
                "due": _clip_text(task.get("due"), "due"),
                "due_at": task.get("due_at"), "due_version": task.get("due_version"),
                "owner": _clip_text(task.get("owner"), "owner")}

    @staticmethod
    def reminder_view(task):
        """到点提醒 → 设备契约字段；due_version 供设备丢弃过期提醒。"""
        return {"task_id": task["id"],
                "content": _clip_text(task.get("content"), "content"),
                "due": _clip_text(task.get("due"), "due"),
                "due_at": task.get("due_at"), "due_version": task.get("due_version"),
                "fired_at": (task.get("reminder") or {}).get("fired_at")}

    @staticmethod
    def request_view(request):
        """待点选的改期请求 → 设备契约字段（长文本按设备定长截断）。"""
        flag = request.get("time_unrecognized")
        if flag is None:  # 存储里没有显式标记时，按新时间解析不出绝对时间推断
            flag = not request.get("new_due_at")
        return {"request_id": request["id"],
                "kind": _clip_text(request.get("kind"), "kind"),
                "referent": _clip_text(request.get("referent"), "referent"),
                "new_due": _clip_text(request.get("new_due"), "new_due"),
                "new_due_at": request.get("new_due_at"), "time_unrecognized": bool(flag),
                "candidates": [{"task_id": item["task_id"],
                                "content": _clip_text(item.get("content"), "content"),
                                "due": _clip_text(item.get("due"), "due"),
                                "due_at": item.get("due_at"),
                                "score": item.get("score")}
                               for item in request.get("candidates") or []]}

    def act(self, device, body):
        """执行一个设备动作，返回 (状态码, 响应体)。"""
        if not isinstance(body, dict):
            return 400, {"error": "request body must be a JSON object"}
        action = body.get("action")
        if action not in ACTIONS:
            return 400, {"error": "unsupported action", "action": action,
                         "supported": list(ACTIONS)}
        handlers = {"confirm": self._confirm, "choose": self._choose,
                    "dismiss_request": self._dismiss_request, "ack_reminder": self._ack_reminder}
        try:
            with self.lock:
                return handlers[action](device, body)
        except ValueError as error:
            return 400, {"error": str(error)}

    @staticmethod
    def _text(body, name):
        value = body.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} must be a non-empty string")
        return value

    @staticmethod
    def _integer(body, name):
        value = body.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        return value

    def _todo(self, device, task_id):
        """按 id 取一条待办；不存在或不是待办都返回 None。"""
        store, tasks = task_model()
        memory = store.get(self.output, device, task_id)
        return memory if memory and memory.get("type") == tasks.TASK_TYPE else None

    def _confirm(self, device, body):
        """confirm：把 pending 任务确认为 confirmed；重复提交按幂等成功处理。"""
        store, _ = task_model()
        task_id = self._text(body, "task_id")
        version = self._integer(body, "due_version")
        task = self._todo(device, task_id)
        if task is None:
            return 404, {"error": "unknown task", "task_id": task_id}
        current = task.get("due_version")
        if version != current:
            return 409, {"error": "stale due_version", "task_id": task_id, "due_version": current}
        status = task.get("status")
        if status == "confirmed":
            return 200, {"action": "confirm", "state": "already_confirmed",
                         "task_id": task_id, "due_version": current}
        if status != "pending":
            return 409, {"error": f"task is {status}, not pending",
                         "task_id": task_id, "due_version": current}
        store.update_status(self.output, device, task_id, "confirmed")
        return 200, {"action": "confirm", "state": "confirmed",
                     "task_id": task_id, "due_version": current}

    def _choose(self, device, body):
        """choose：为改期请求选定候选任务，改期只落到被选中的那一条。"""
        _, tasks = task_model()
        request_id = self._text(body, "request_id")
        task_id = self._text(body, "task_id")
        request = next((item for item in tasks.list_requests(self.output, device)
                        if item["id"] == request_id), None)
        if request is None:
            return 404, {"error": "unknown request", "request_id": request_id}
        if request.get("state") != "needs_choice":
            return 409, {"error": f"request is {request.get('state')}", "request_id": request_id}
        if self._todo(device, task_id) is None:
            return 404, {"error": "unknown task", "task_id": task_id}
        if task_id not in {item["task_id"] for item in request.get("candidates") or []}:
            return 400, {"error": "task is not a candidate",
                         "request_id": request_id, "task_id": task_id}
        outcome = tasks.resolve_choice(self.output, device, request_id, task_id)
        task = outcome["task"]
        return 200, {"action": "choose", "state": outcome["state"], "request_id": request_id,
                     "task_id": task_id, "due": task.get("due"), "due_at": task.get("due_at"),
                     "due_version": task.get("due_version")}

    def _dismiss_request(self, device, body):
        """dismiss_request：放弃一个改期请求，它不再出现在轮询里。"""
        store, _ = task_model()
        request_id = self._text(body, "request_id")
        data = store.load(self.output, device)
        for item in data.get("requests", []):
            if item["id"] != request_id:
                continue
            state = item.get("state")
            if state == "dismissed":
                return 200, {"action": "dismiss_request", "state": "already_dismissed",
                             "request_id": request_id}
            if state != "needs_choice":
                return 409, {"error": f"request is {state}", "request_id": request_id}
            item["state"] = "dismissed"
            store.save(self.output, device, data)
            return 200, {"action": "dismiss_request", "state": "dismissed",
                         "request_id": request_id}
        return 404, {"error": "unknown request", "request_id": request_id}

    def _ack_reminder(self, device, body):
        """ack_reminder：设备已响铃确认；只接受与当前 due_version 对应的已投递提醒。"""
        store, _ = task_model()
        task_id = self._text(body, "task_id")
        version = self._integer(body, "due_version")
        task = self._todo(device, task_id)
        if task is None:
            return 404, {"error": "unknown task", "task_id": task_id}
        reminder = task.get("reminder") or {}
        if (version != task.get("due_version") or reminder.get("version") != version
                or reminder.get("state") != "fired"):
            return 409, {"error": "no delivered reminder for this due_version",
                         "task_id": task_id, "due_version": task.get("due_version")}
        reminder["acked_at"] = time.time()
        store.update_fields(self.output, device, task_id, {"reminder": reminder})
        return 200, {"action": "ack_reminder", "state": "acked", "task_id": task_id,
                     "due_version": version, "acked_at": reminder["acked_at"]}


class AudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def _reject_input(self, status, code, detail=""):
        """输入超限/越界：回明确状态码并留一行结构化日志，然后断开连接。"""
        print(json.dumps({"event": "reject", "code": code, "status": status,
                          "detail": str(detail)[:120],
                          "path": redact_path(getattr(self, "path", "-") or "-")},
                         ensure_ascii=False), flush=True)
        self._status = status
        self.close_connection = True
        try:
            self.reply_json(status, {"error": code})
        except OSError:
            pass

    def parse_request(self):
        """在进入路由前限制 URL 与头部体积，并拒绝非 origin-form 的请求行。"""
        if not super().parse_request():
            return False
        problem = None
        if not self.path.startswith("/"):
            problem = (400, "invalid_request_target")
        elif len(self.path) > MAX_URL_LENGTH:
            problem = (414, "url_too_long")
        elif len(self.headers) > MAX_HEADER_COUNT:
            problem = (431, "too_many_headers")
        else:
            total = sum(len(name) + len(value) + 4 for name, value in self.headers.items())
            longest = max((len(name) + len(value) for name, value in self.headers.items()),
                          default=0)
            if total > MAX_HEADER_BYTES:
                problem = (431, "headers_too_large")
            elif longest > MAX_HEADER_LINE:
                problem = (431, "header_line_too_long")
        if problem:
            self._reject_input(problem[0], problem[1],
                               f"path_len={len(self.path)} headers={len(self.headers)}")
            return False
        return True

    def handle_one_request(self):
        """Time one request and emit exactly one structured log line."""
        self._started = time.perf_counter()
        self._status = None
        self._sent_bytes = 0
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            # 客户端半路断开（含慢速攻击与主动 RST）：不当异常刷栈，只留一行日志。
            self.close_connection = True
            print(json.dumps({"event": "client_reset",
                              "path": redact_path(getattr(self, "path", "-") or "-")},
                             ensure_ascii=False), flush=True)
        finally:
            if self._status is not None:
                self._log_request()

    def _log_request(self):
        print(json.dumps({
            "event": "request",
            "method": getattr(self, "command", None) or "-",
            "path": redact_path(getattr(self, "path", "-")),
            "status": self._status,
            "duration_ms": round((time.perf_counter() - self._started) * 1000, 1),
            "bytes": self._sent_bytes,
        }, ensure_ascii=False), flush=True)

    def log_request(self, code="-", size="-"):
        # 只记录状态码；真正的输出在 handle_one_request 结束后统一发出。
        try:
            self._status = int(code)
        except (TypeError, ValueError):
            self._status = None

    def log_message(self, format, *args):
        # 兜底：框架自身的错误日志也可能带请求行，统一做路径脱敏。
        try:
            message = format % args
        except (TypeError, ValueError):
            message = str(format)
        print(f"HTTP {redact_path(message)[:300]}", file=sys.stderr, flush=True)

    def reply(self, status):
        self._sent_bytes = 0
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status != 204:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def reply_json(self, status, payload, headers=None):
        """回一个 JSON 响应；返回 body 是否成功写出，供提醒提交判断。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._sent_bytes = len(body)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            self.close_connection = True
            return False
        return True

    def limit(self, device, bucket):
        """按设备令牌桶限流：超限回 429 + Retry-After，并断开连接（请求体未读）。"""
        limiter = getattr(self.server, "limiter", None)
        if limiter is None:
            return True
        allowed, retry = limiter.take(device, bucket)
        if allowed:
            return True
        self.reply_json(429, {"error": "rate limited", "bucket": bucket, "retry_after": retry},
                        headers={"Retry-After": str(retry)})
        self.close_connection = True
        return False

    def authorized(self, device=None):
        """凭据校验：默认共享密钥；ECHOCUE_AUTH_MODE=device 时按设备密钥。

        测试替身（__new__ 构造）没有 credentials，保持升级前的共享密钥行为。
        """
        credentials = getattr(self.server, "credentials", None)
        key = self.headers.get("X-Device-Key", "")
        if credentials is None:
            if not KEY.fullmatch(key) or not compare_digest(key, self.server.key):
                self.reply(403)
                return False
            return True
        if not credentials.verify_key(device, key):
            self.reply(403)
            return False
        return True

    def authorized_shared(self):
        """事件接口固定用共享密钥（面向 Agent Team，不随设备模式变化）。"""
        key = self.headers.get("X-Device-Key", "")
        if not KEY.fullmatch(key) or not compare_digest(key, self.server.key):
            self.reply(403)
            return False
        return True

    def verify_request_signature(self, device, method, path, body):
        """可选签名校验；开启后失败回 401 + 明确错误码。"""
        credentials = getattr(self.server, "credentials", None)
        if credentials is None or not credentials.require_signature:
            return True
        ok, code = credentials.verify_signature(
            device, method, path, body,
            self.headers.get("X-Device-Timestamp", ""),
            self.headers.get("X-Device-Signature", ""))
        if ok:
            return True
        self.reply_json(401, {"error": "signature verification failed", "code": code})
        return False

    def read_body(self):
        """读动作请求体原始字节：限长 MAX_ACTION_BYTES，不接受 chunked。"""
        length = (self.headers.get("Content-Length") or "").strip()
        if self.headers.get("Transfer-Encoding") is not None:
            raise ValueError("chunked body is not supported")
        if not length.isdigit() or not 0 < int(length) <= MAX_ACTION_BYTES:
            raise ValueError(f"Content-Length must be 1..{MAX_ACTION_BYTES}")
        raw = self.rfile.read(int(length))
        if len(raw) != int(length):
            raise ValueError("truncated request body")
        return raw

    def handle_action(self, device, path):
        try:
            raw = self.read_body()
        except ValueError as error:
            self.close_connection = True  # 请求体没读完整，直接断开，避免连接错位
            return 400, {"error": str(error)}
        if not self.verify_request_signature(device, "POST", path, raw):
            return None, None  # 401 已在上面回复
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError as error:
            return 400, {"error": f"invalid JSON body: {error}"}
        try:
            return self.server.act(device, body)
        except OSError as error:
            self.log_error("storage error: %s", error)
            return 500, {"error": "storage error"}

    def read_slice(self):
        if (self.headers.get("Transfer-Encoding", "").lower() != "chunked"
                or self.headers.get("Content-Length") is not None):
            raise ValueError("expected chunked data")
        body = bytearray()
        chunks = 0
        deadline = time.monotonic() + slice_timeout()
        while time.monotonic() < deadline:
            chunks += 1
            if chunks > MAX_CHUNKS_PER_SLICE:
                raise ValueError("too many chunks")
            raw_size = self.rfile.readline(16)
            if not re.fullmatch(rb"[0-9a-fA-F]{1,6}\r\n", raw_size):
                raise ValueError("invalid chunk header")
            size = int(raw_size, 16)
            if not size:
                if self.rfile.read(2) != b"\r\n" or not body or len(body) % FRAME_BYTES:
                    raise ValueError("invalid audio frame count")
                return bytes(body)
            if len(body) + size > SLICE_BYTES:
                raise ValueError("slice too large")
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("truncated chunk")
            body.extend(chunk)
        raise ValueError("slice timed out")

    def do_GET(self):
        parts = urlsplit(self.path)
        if parts.path == "/healthz":
            self.reply_json(200, self.server.health())
            return
        if parts.path == EVENTS_PATH:
            if not self.authorized_shared():
                return
            status, payload = self.handle_events(parts.query)
            self.reply_json(status, payload)
            return
        route = DEVICE_ROUTE.fullmatch(parts.path)
        if not route or route.group(2) != "poll":
            if not self.authorized():
                return
            self.reply(404)
            return
        device = route.group(1)
        if not self.authorized(device):
            return
        if not self.verify_request_signature(device, "GET", parts.path, b""):
            return
        if not self.limit(device, "poll"):
            return
        try:
            self.server.deliver_poll(
                device, lambda payload: self.reply_json(200, payload))
        except OSError as error:
            self.log_error("storage error: %s", error)
            self.reply_json(500, {"error": "storage error"})

    def handle_events(self, query):
        """只读事件拉取：cursor 为已消费条数，limit 为单页上限。"""
        import events
        params = parse_qs(query, keep_blank_values=True)
        try:
            cursor = _int_param(params, "cursor", 0)
            limit = _int_param(params, "limit", events.DEFAULT_LIMIT)
        except ValueError as error:
            return 400, {"error": str(error)}
        if cursor < 0:
            return 400, {"error": "cursor must be >= 0"}
        if not 1 <= limit <= events.MAX_LIMIT:
            return 400, {"error": f"limit must be 1..{events.MAX_LIMIT}"}
        return 200, events.read(self.server.output, cursor=cursor, limit=limit)

    def do_POST(self):
        path = urlsplit(self.path).path
        route = DEVICE_ROUTE.fullmatch(path)
        if route:
            device = route.group(1)
            if not self.authorized(device):
                return
            if route.group(2) != "action":
                self.reply(404)
                return
            status, payload = self.handle_action(device, path)
            if status is not None:
                self.reply_json(status, payload)
            return
        match = PREFIX.fullmatch(path)
        if not match:
            if not self.authorized():
                return
            if path.startswith("/v1/audio/"):
                # 形状不合法的音频路由（穿越、绝对路径、超长 id）统一 400 并留日志
                self._reject_input(400, "invalid_audio_path")
                return
            self.reply(404)
            return
        device, session_id, seq, count, frames = match.groups()
        if not self.authorized(device):
            return
        try:
            session = session_path(self.server.output, device, session_id)
            if seq is not None:
                if not 0 <= int(seq) < MAX_SLICES:
                    raise ValueError(f"slice seq out of range: {seq}")
                if not self.limit(device, "slice"):
                    return
                body = self.read_slice()
                if not self.verify_request_signature(device, "POST", path, body):
                    return
                self.reply(self.server.save_slice(session, int(seq), body))
            elif self.headers.get("Content-Length") != "0" or self.headers.get("Transfer-Encoding") is not None:
                self.reply(400)
            else:
                if not self.limit(device, "finish"):
                    return
                if not self.verify_request_signature(device, "POST", path, b""):
                    return
                status, payload = self.server.finish(session, int(count), int(frames))
                if payload is None:
                    self.reply(status)
                else:
                    self.reply_json(status, payload)
        except (ValueError, TimeoutError) as error:
            self._reject_input(400, "invalid_request", error)
        except wave.Error as error:
            self.log_error("wav error: %s", error)
            self.reply(500)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OSError as error:
            self.log_error("storage error: %s", error)
            self.reply(500)


def local_key(output, create=False):
    output = Path(output)
    file = output / "receiver.key"
    if create:
        output.mkdir(parents=True, exist_ok=True)
        try:
            with file.open("x", encoding="ascii") as handle:
                handle.write(secrets.token_hex(32) + "\n")
        except FileExistsError:
            pass
    key = file.read_text(encoding="ascii").strip()
    if not KEY.fullmatch(key):
        raise ValueError(f"Invalid receiver key in {file}")
    return key


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--output", type=Path, default=Path("data"))
    parser.add_argument("--report-orphans", action="store_true",
                        help="list session dirs with files but no job.json/wav, then exit")
    parser.add_argument("--cleanup-orphans-hours", type=float, default=None, metavar="HOURS",
                        help="delete reported orphan sessions older than HOURS "
                             "(default: off, never deletes)")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    if args.cleanup_orphans_hours is not None and args.cleanup_orphans_hours <= 0:
        parser.error("--cleanup-orphans-hours must be positive")
    if args.report_orphans or args.cleanup_orphans_hours is not None:
        report_orphans(args.output, cleanup_hours=args.cleanup_orphans_hours)
        return 0
    try:
        with AudioServer((args.bind, args.port), args.output, local_key(args.output, create=True)) as server:
            server.recover_pending()
            print(f"Listening on {args.bind}:{server.server_port}; saving under {args.output}", flush=True)
            # 启动时只统计用量并打日志，不在这里删除任何东西（清理走 retention.py）。
            from retention import log_usage
            log_usage(args.output)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
