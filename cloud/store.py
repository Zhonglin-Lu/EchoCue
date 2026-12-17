"""JSON-backed memory store, one file per device."""

import json
import time
import unicodedata
from pathlib import Path

import events

TYPES = ("todo", "key_point", "idea", "commitment")
STATUSES = ("pending", "confirmed", "done", "dismissed")
# 未完成状态：只有这些任务参与判重、才是改期候选、才会到点提醒
ACTIVE_STATUSES = ("pending", "confirmed")
# 跨会话判重时间窗：默认 7 天。这是待产品确认的参数，不属于阶段 0 验收标准；
# 调大/调小只影响“同一句话多久内算重复”，不改变协议字段。
DEDUPE_WINDOW_DAYS = 7
DEDUPE_WINDOW_SECONDS = DEDUPE_WINDOW_DAYS * 24 * 60 * 60


def _path(root, device):
    return Path(root) / "memories" / f"{device}.json"


def normalize(text):
    """归一化文本：NFKC、转小写、去掉空白与标点，只留字母数字与汉字。"""
    folded = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(char for char in folded if char.isalnum())


def dedupe_key(device, item):
    """四类记忆的统一判重键：设备 + 类型 + 归一化内容 + owner（任务类再加 due）。

    非任务类型只按内容 + owner，不因 session 或 id 不同而重复落库；
    todo 额外带截止时间，改期后 due 变化自然成为新键，不会被旧 due 误判。
    """
    kind = item.get("type") or "todo"  # 兼容旧测试/旧数据里没有 type 的调用
    parts = [device, kind, normalize(item.get("content")),
             normalize(item.get("owner") or "self")]
    if kind == "todo":
        parts.append(str(item.get("due_at") or normalize(item.get("due"))))
    return "|".join(parts)


def load(root, device):
    path = _path(root, device)
    if not path.exists():
        return {"device": device, "updated": None, "memories": []}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(root, device, data):
    path = _path(root, device)
    path.parent.mkdir(parents=True, exist_ok=True)
    data["device"] = device
    data["updated"] = time.time()
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(path)


def append(root, device, items, now=None):
    """Add items and return the ones that were not already stored.

    四类记忆统一按 dedupe_key 判重：同一内容 + owner 在时间窗内只保留一条；
    todo 另外看 due，改期后旧 due 不会挡住新 due。todo 仍只在未完成状态之间判重，
    已完成/已放弃的任务不挡新任务；非任务记录在时间窗内按内容 + owner 判重。

    now 仅用于测试时间窗；生产调用省略时取当前时间。
    """
    data = load(root, device)
    moment = time.time() if now is None else float(now)
    window_start = moment - DEDUPE_WINDOW_SECONDS
    known = {memory["id"] for memory in data["memories"]}
    keys = set()
    for memory in data["memories"]:
        kind = memory.get("type")
        if kind not in TYPES:
            continue
        if kind == "todo" and memory.get("status") not in ACTIVE_STATUSES:
            continue
        created = memory.get("created")
        if created is not None and created < window_start:
            continue  # 时间窗外允许重复
        keys.add(dedupe_key(device, memory))
    added = []
    for item in items:
        if item["id"] in known:
            continue
        kind = item.get("type")
        if kind in TYPES:
            key = dedupe_key(device, item)
            if key in keys:
                continue
            keys.add(key)
        data["memories"].append(item)
        known.add(item["id"])
        added.append(item)
    if added:
        save(root, device, data)
        # 只有真正新增的记忆才进事件流；重复提交在这里天然没有事件。
        events.record(root, device,
                      [(events.TYPE_ADDED, item, events.added_revision()) for item in added],
                      now=moment)
    return added


def get(root, device, memory_id):
    """按 id 取一条记录，没有则返回 None。"""
    for memory in load(root, device)["memories"]:
        if memory["id"] == memory_id:
            return memory
    return None


def search(root, device, query):
    """Case-insensitive keyword search over content, source quote and people."""
    needle = query.lower()
    matches = []
    for memory in load(root, device)["memories"]:
        haystack = [memory["content"], memory["source"].get("quote") or ""]
        haystack.extend(memory.get("people", []))
        if any(needle in value.lower() for value in haystack):
            matches.append(memory)
    return matches


def update_status(root, device, memory_id, status):
    """改状态；状态没变时不落盘、不产生事件（重复提交必须幂等）。"""
    if status not in STATUSES:
        raise ValueError(f"Unknown status: {status}")
    data = load(root, device)
    for memory in data["memories"]:
        if memory["id"] == memory_id:
            if memory.get("status") == status:
                return memory
            memory["status"] = status
            save(root, device, data)
            kind = events.STATUS_TYPES.get(status)
            if kind:
                events.record(root, device,
                              [(kind, memory, events.status_revision(status))])
            return memory
    return None


def update_fields(root, device, memory_id, changes):
    """更新一条记录的若干字段（不含 id：id 是稳定标识，不允许改写）。"""
    data = load(root, device)
    for memory in data["memories"]:
        if memory["id"] == memory_id:
            memory.update({key: value for key, value in changes.items() if key != "id"})
            save(root, device, data)
            return memory
    return None


def delete(root, device, memory_id):
    data = load(root, device)
    remaining = [memory for memory in data["memories"] if memory["id"] != memory_id]
    if len(remaining) == len(data["memories"]):
        return False
    data["memories"] = remaining
    save(root, device, data)
    return True
