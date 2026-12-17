"""事件 outbox：记忆变更的只追加日志，供 Agent Team 按游标只读拉取。

设计要点：
  * 一个全局事件日志 data/events.jsonl，只追加、不改写；每行一个事件；
  * event_id 由「变更身份」决定（设备 + 记忆 id + 变更类型 + 版本），
    同一变更重复提交只留一条，重复写入是幂等的；
  * 游标是「已消费的事件条数」，从 0 开始。读取本身不改变日志，
    消费端处理成功后自行推进游标，重复拉取同一段只会重复收到同样的事件（at-least-once）；
  * 只有记忆真的发生变化才写事件：重复提交、状态未变、改期到同一时间都不产生事件。

已知取舍：
  * 事件在记忆落盘之后写。若进程在两次写之间崩溃，这次变更没有事件（需要事务性 outbox
    才能严格保证，当前无数据库，先接受这个窗口）；
  * 追加用 O_APPEND 单次写入整行；同一进程内由调用方串行（receiver 在全局锁内），
    跨进程并发追加未加锁；
  * 写入去重会完整读一遍日志，量级与现有「每次改记忆都重写整份 JSON」相当，
    事件量真正变大后再补索引。
"""

import hashlib
import json
import time
from pathlib import Path

FILE_NAME = "events.jsonl"
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

TYPE_ADDED = "memory.added"
TYPE_RESCHEDULED = "memory.rescheduled"
TYPE_CONFIRMED = "memory.confirmed"
TYPE_COMPLETED = "memory.completed"
TYPE_DISMISSED = "memory.dismissed"

# 只对真正有意义的状态变更发事件；pending 是初始状态，不单独发。
STATUS_TYPES = {
    "confirmed": TYPE_CONFIRMED,
    "done": TYPE_COMPLETED,
    "dismissed": TYPE_DISMISSED,
}


def path(root):
    return Path(root) / FILE_NAME


def event_id(device, memory_id, revision):
    """确定性的幂等键：同一设备、同一记忆、同一版变更永远是同一个 id。"""
    raw = f"{device}|{memory_id}|{revision}".encode("utf-8")
    return "e_" + hashlib.sha1(raw).hexdigest()[:16]


def added_revision():
    return "added"


def due_revision(due_version):
    return f"due:{due_version}"


def status_revision(status):
    return f"status:{status}"


def _build(device, kind, memory, revision, now):
    return {
        "event_id": event_id(device, memory["id"], revision),
        "type": kind,
        "device": device,
        "memory_id": memory["id"],
        "memory_type": memory.get("type"),
        "revision": revision,
        "at": time.time() if now is None else float(now),
        "memory": memory,
    }


def load(root):
    """按写入顺序读出全部事件，并按 event_id 去重（保留第一次出现）。"""
    file = path(root)
    if not file.exists():
        return []
    try:
        lines = file.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    events, seen = [], set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # 崩溃留下的半行忽略，后面的事件照常可读
        identity = event.get("event_id")
        if not identity or identity in seen:
            continue
        seen.add(identity)
        events.append(event)
    return events


def record(root, device, changes, now=None):
    """写入一批变更事件，返回真正新写入的事件列表。

    changes 是 [(event_type, memory, revision), ...]；已存在的 event_id 直接跳过，
    因此同一变更重复提交只产生一个事件。
    """
    changes = list(changes)
    if not changes:
        return []
    seen = {event["event_id"] for event in load(root)}
    fresh = []
    for kind, memory, revision in changes:
        event = _build(device, kind, memory, revision, now)
        if event["event_id"] in seen:
            continue
        seen.add(event["event_id"])
        fresh.append(event)
    if not fresh:
        return []
    file = path(root)
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("a", encoding="utf-8") as handle:
        for event in fresh:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
    return fresh


def read(root, cursor=0, limit=DEFAULT_LIMIT):
    """按游标读一页事件；cursor 是被消费的事件条数，不修改日志本身。"""
    events = load(root)
    total = len(events)
    start = min(max(int(cursor), 0), total)
    size = min(max(int(limit), 1), MAX_LIMIT)
    page = events[start:start + size]
    next_cursor = start + len(page)
    return {"events": page, "next_cursor": next_cursor,
            "has_more": next_cursor < total, "total": total}
