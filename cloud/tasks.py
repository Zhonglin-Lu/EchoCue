"""任务模型：稳定 ID、改期匹配、改期语义与到点提醒。

改期目标只由确定性规则选出：关键词重合度为主、时间接近度为辅，
分数达阈值且唯一命中才自动改期，否则生成「待点选」记录交给工牌三键点选。
模型只提供指代对象与新时间，不参与判定目标。
"""

import secrets
import time

import events
import store
import timeparse
from store import ACTIVE_STATUSES, normalize

TASK_TYPE = "todo"
THRESHOLD = 0.6          # 自动改期的最低分
KEYWORD_WEIGHT = 0.8     # 关键词重合度权重（主）
PROXIMITY_WEIGHT = 0.2   # 时间接近度权重（辅）
PROXIMITY_WINDOW_DAYS = 7


def new_task_id():
    """待办的稳定 ID：创建时生成，之后改期、改内容都不再变化。"""
    return "t_" + secrets.token_hex(6)


def reminder_record(version, state="armed"):
    """提醒状态：armed 待提醒 / fired 已提醒 / none 无提醒；version 对应 due_version。"""
    return {"state": state, "version": version, "fired_at": None}


def keywords(text):
    """归一化后的二元组集合；只有一个字时退化成单字集合。"""
    folded = normalize(text)
    if len(folded) < 2:
        return set(folded)
    return {folded[index:index + 2] for index in range(len(folded) - 1)}


def overlap(referent, content):
    """指代对象的关键词被任务内容覆盖的比例，0~1。"""
    wanted, have = keywords(referent), keywords(content)
    if not wanted or not have:
        return 0.0
    return len(wanted & have) / len(wanted)


def proximity(old_due_at, new_due_at):
    """新旧截止时间的接近度，0~1；缺时间或解析不了时为 0。"""
    if not old_due_at or not new_due_at:
        return 0.0
    try:
        old, new = timeparse.from_iso(old_due_at), timeparse.from_iso(new_due_at)
    except ValueError:
        return 0.0
    days = abs((new - old).total_seconds()) / 86400
    return max(0.0, 1.0 - days / PROXIMITY_WINDOW_DAYS)


def score(referent, task, new_due_at=None):
    """改期匹配打分：关键词重合度为主，时间接近度为辅。"""
    return round(KEYWORD_WEIGHT * overlap(referent, task.get("content"))
                 + PROXIMITY_WEIGHT * proximity(task.get("due_at"), new_due_at), 4)


def match(referent, new_due_at, candidates):
    """在候选任务里选改期目标。

    返回 {"state": "auto"|"needs_choice", "task": 任务或 None, "candidates": [...]}。
    只有唯一一条达到阈值才自动命中；多条达阈值或一条都没有都算「待点选」。
    """
    scored = [(score(referent, task, new_due_at), task) for task in candidates]
    hit = sorted((pair for pair in scored if pair[0] >= THRESHOLD),
                 key=lambda pair: (-pair[0], pair[1].get("id") or ""))
    listed = [{"task_id": task["id"], "content": task.get("content"), "due": task.get("due"),
               "due_at": task.get("due_at"), "score": value} for value, task in hit]
    if len(hit) == 1:
        return {"state": "auto", "task": hit[0][1], "candidates": listed}
    return {"state": "needs_choice", "task": None, "candidates": listed}


def _todos_in(data, statuses=ACTIVE_STATUSES):
    """从已载入的设备数据里挑出指定状态的待办（默认只取未完成的）。"""
    return [memory for memory in data["memories"]
            if memory.get("type") == TASK_TYPE and memory.get("status") in statuses]


def list_tasks(root, device, statuses=ACTIVE_STATUSES):
    """未完成的待办（默认只取 pending / confirmed）。"""
    return _todos_in(store.load(root, device), statuses)


def apply_reschedule(root, device, task_id, new_due, new_due_at):
    """改期：更新同一任务的 due，作废基于旧 due 的提醒，due_version 加一。

    due 完全没变时什么都不做，提醒不会重新武装（只有 due 再次变化才允许再提醒）。
    新时间解析不出绝对时间（new_due_at 为空）时直接拒绝：应用后提醒会被静默关掉，
    任务在用户毫不知情的情况下失去提醒。这里是最后一道防线，
    handle_intent 与 resolve_choice 本来就不会传空值。
    """
    if not new_due_at:
        raise ValueError(f"Reschedule time not recognized: {new_due!r}")
    data = store.load(root, device)
    for memory in data["memories"]:
        if memory["id"] != task_id:
            continue
        if memory.get("due") == new_due and memory.get("due_at") == new_due_at:
            return memory
        version = memory.get("due_version", 0) + 1
        memory["due"] = new_due
        memory["due_at"] = new_due_at
        memory["due_version"] = version
        memory["reminder"] = reminder_record(version, "armed")
        store.save(root, device, data)
        # 改期是「同一条记忆的新一版」：revision 用 due_version，重复改到同一时间不会重复发事件。
        events.record(root, device,
                      [(events.TYPE_RESCHEDULED, memory, events.due_revision(version))])
        return memory
    return None


def due_reminders(root, device, now=None, mark=True):
    """到点提醒轮询：返回到点且尚未提醒的待办。

    mark=True（默认）在返回前记为已提醒，保持原有 at-most-once 语义；
    poll 封顶时需要先看候选、只对真正放进响应的条目调用 mark_reminders_fired，
    因此用 mark=False 只读取、不落盘。
    """
    moment = timeparse.as_datetime(now)
    data = store.load(root, device)
    delivered = []
    for memory in data["memories"]:
        if memory.get("type") != TASK_TYPE or memory.get("status") not in ACTIVE_STATUSES:
            continue
        due_at = memory.get("due_at")
        reminder = memory.get("reminder") or {}
        if not due_at or reminder.get("state") != "armed":
            continue
        if reminder.get("version") != memory.get("due_version"):
            continue  # 旧 due 的提醒已失效
        if timeparse.from_iso(due_at) > moment:
            continue
        if mark:
            reminder["state"] = "fired"
            reminder["fired_at"] = moment.timestamp()
        delivered.append(memory)
    if delivered and mark:
        store.save(root, device, data)
    return delivered


def mark_reminders_fired(root, device, task_ids, now=None):
    """把本次真正下发出去的提醒标记为 fired；未下发的保持 armed。"""
    wanted = set(task_ids)
    if not wanted:
        return 0
    moment = timeparse.as_datetime(now)
    data = store.load(root, device)
    changed = 0
    for memory in data["memories"]:
        if memory.get("id") not in wanted:
            continue
        if memory.get("type") != TASK_TYPE or memory.get("status") not in ACTIVE_STATUSES:
            continue
        due_at = memory.get("due_at")
        reminder = memory.get("reminder") or {}
        if not due_at or reminder.get("state") != "armed":
            continue
        if reminder.get("version") != memory.get("due_version"):
            continue
        if timeparse.from_iso(due_at) > moment:
            continue
        reminder["state"] = "fired"
        reminder["fired_at"] = moment.timestamp()
        memory["reminder"] = reminder
        changed += 1
    if changed:
        store.save(root, device, data)
    return changed


def handle_intent(root, device, intent):
    """处理一条改期意图：唯一命中就改期，否则生成待点选记录。

    新时间解析不出绝对时间（new_due_at 为空）时一律不自动改期：即使唯一命中也只生成
    待点选记录并标记 time_unrecognized，原任务的 due / due_at / 提醒状态保持不变，
    避免任务在用户毫不知情的情况下悄悄失去提醒。
    """
    new_due_at = intent.get("new_due_at")
    outcome = match(intent.get("referent"), new_due_at, list_tasks(root, device))
    if not new_due_at:
        outcome = {"state": "needs_choice", "task": None, "candidates": outcome["candidates"]}
    if outcome["state"] == "auto":
        task = apply_reschedule(root, device, outcome["task"]["id"],
                                intent.get("new_due"), new_due_at)
        if task is not None:
            return {"state": "applied", "task": task,
                    "request": _add_request(root, device, intent, outcome, "applied")}
    return {"state": "needs_choice", "task": None,
            "request": _add_request(root, device, intent, outcome, "needs_choice")}


def _live_candidates(request, active):
    """按当前未完成任务重算一条请求的候选列表：打分与排序规则不变，只换数据源。"""
    return match(request.get("referent"), request.get("new_due_at"), active)["candidates"]


def _with_live_candidates(request, active):
    """给待点选请求换上一份按当前任务重算的候选列表（派生数据，不落盘）。

    请求落盘时带的 candidates 只是创建那一刻的快照：之后任务可能已完成、被放弃、
    新建或改期，快照就过期了。候选因此改为派生数据，每次读取都按当前未完成任务重算，
    工牌上才不会列出已经做完的任务。
    非待点选（applied / dismissed）的请求保持原样：那是已经落定的记录，不再改写。
    """
    if request.get("state") != "needs_choice":
        return request
    live = dict(request)
    live["candidates"] = _live_candidates(request, active)
    return live


def list_requests(root, device, state=None):
    """改期请求列表；state 为空时全部返回。

    待点选请求的候选是派生数据：这里按当前未完成任务重算，而不是返回创建时的快照，
    因此请求创建之后已完成或已放弃的任务不会再出现在工牌上。
    """
    data = store.load(root, device)
    active = _todos_in(data)
    return [_with_live_candidates(item, active) for item in data.get("requests", [])
            if state is None or item.get("state") == state]


def resolve_choice(root, device, request_id, task_id):
    """工牌三键点选：把待点选的改期应用到选中的候选任务上。

    候选是派生数据，所以点选时也要按当前状态校验：任务必须此刻仍然存在、
    仍处于未完成状态（pending / confirmed）且仍命中候选，否则拒绝这次点选，
    改期不会落到一条已经做完或已放弃的任务上。
    """
    data = store.load(root, device)
    request = next((item for item in data.get("requests", []) if item["id"] == request_id), None)
    if request is None:
        raise ValueError(f"Unknown reschedule request: {request_id}")
    if request["state"] != "needs_choice":
        raise ValueError(f"Reschedule request already {request['state']}")
    if request.get("time_unrecognized"):
        # 新时间没有绝对值，应用后提醒会被静默关掉，所以拒绝点选，等用户重新说一个时间
        raise ValueError(f"Reschedule time not recognized: {request.get('new_due')!r}")
    current = next((memory for memory in data["memories"] if memory["id"] == task_id), None)
    if current is None:
        raise ValueError(f"Unknown task: {task_id}")
    if current.get("type") != TASK_TYPE or current.get("status") not in ACTIVE_STATUSES:
        raise ValueError(f"Task is not unfinished: {task_id}")
    active = _todos_in(data)
    if task_id not in {item["task_id"] for item in _live_candidates(request, active)}:
        raise ValueError(f"Task not in candidates: {task_id}")
    task = apply_reschedule(root, device, task_id, request.get("new_due"), request.get("new_due_at"))
    if task is None:
        raise ValueError(f"Unknown task: {task_id}")
    data = store.load(root, device)  # 重新读取，避免覆盖刚才写入的改期
    for item in data.get("requests", []):
        if item["id"] == request_id:
            item["state"] = "applied"
            item["resolved_task_id"] = task_id
            request = item
    store.save(root, device, data)
    return {"state": "applied", "task": task, "request": request}


def _add_request(root, device, intent, outcome, state):
    """登记一条改期请求。

    同一设备下内容相同的待点选请求不重复堆积：referent 与 new_due 归一化后相同、
    且仍处于 needs_choice 状态的请求直接复用，用户反复说同一句改期工牌上也只有一条候选。
    已经 applied 的请求不参与判重（它已经落定，不能拿来顶替新的待点选请求）。

    候选是派生数据：落盘时仍记一份创建时刻的候选留作记录，但返回给调用方的是按
    当前未完成任务重算的结果，复用旧请求时候选也会跟着当前任务变化。
    """
    data = store.load(root, device)
    requests = data.setdefault("requests", [])
    if state == "needs_choice":
        wanted = (normalize(intent.get("referent")), normalize(intent.get("new_due")))
        for existing in requests:
            if existing.get("state") != "needs_choice":
                continue
            if (normalize(existing.get("referent")), normalize(existing.get("new_due"))) == wanted:
                return _with_live_candidates(existing, _todos_in(data))
    request = {
        "id": "r_" + secrets.token_hex(6),
        "kind": "reschedule",
        "referent": intent.get("referent"),
        "new_due": intent.get("new_due"),
        "new_due_at": intent.get("new_due_at"),
        "quote": intent.get("quote"),
        "session": intent.get("session"),
        "state": state,
        "candidates": outcome["candidates"],
        # 新时间解析不出绝对时间：工牌据此提示用户「没听懂这个时间」，任务本身不会被改
        "time_unrecognized": not intent.get("new_due_at"),
        "resolved_task_id": outcome["task"]["id"] if outcome.get("task") else None,
        "created": time.time(),
    }
    requests.append(request)
    store.save(root, device, data)
    return _with_live_candidates(request, _todos_in(data))
