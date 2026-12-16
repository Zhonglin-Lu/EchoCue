"""接口测试固定数据：直接写 memories/<device>.json，用来把 poll/action 契约跑通。

重要：这批数据不经过 ASR，也不是任何真实对话的抽取结果，只用于验证
confirm / choose / dismiss_request / ack_reminder 四条动作路径与提醒版本语义，
**不能**用来评估抽取或转写准确率。
"""

import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

CLOUD = Path(__file__).resolve().parents[2] / "cloud"
if str(CLOUD) not in sys.path:
    sys.path.insert(0, str(CLOUD))

import store          # noqa: E402  cloud/store.py
import tasks          # noqa: E402  cloud/tasks.py
import timeparse      # noqa: E402  cloud/timeparse.py


def add_task(root, device, content, due, due_at, owner="self"):
    version = 1 if due_at else 0
    task = {
        "id": tasks.new_task_id(),
        "type": tasks.TASK_TYPE,
        "content": content,
        "due": due,
        "due_at": due_at,
        "due_version": version,
        "reminder": tasks.reminder_record(version, "armed" if due_at else "none"),
        "people": [],
        "owner": owner,
        "source": {"session": "0" * 24, "quote": content, "start": 0.0, "end": 1.0},
        "confidence": 0.8,
        "status": "pending",
        "created": time.time(),
    }
    store.append(root, device, [task])
    return task


def seed(root, device):
    """造 3 条待办 + 2 条待点选改期请求；全部是构造数据。"""
    now = datetime.now()
    first = add_task(root, device, "周三前提交数据结构实验报告", "周三",
                     timeparse.to_iso(now + timedelta(days=2)))
    second = add_task(root, device, "周五前提交算法实验报告", "周五",
                      timeparse.to_iso(now + timedelta(days=4)))
    overdue = add_task(root, device, "复习线性代数第三章", "今天",
                       timeparse.to_iso(now - timedelta(minutes=2)))
    # 两条任务的「实验报告」关键词重合度相同 → 无法唯一命中 → needs_choice
    main = tasks.handle_intent(root, device, {
        "kind": "reschedule", "referent": "实验报告", "new_due": "下周一晚上八点",
        "new_due_at": timeparse.to_iso(now + timedelta(days=6)),
        "quote": "实验报告改到下周一晚上八点", "session": "1" * 24})
    extra = tasks.handle_intent(root, device, {
        "kind": "reschedule", "referent": "实验报告", "new_due": "下周三下午三点",
        "new_due_at": timeparse.to_iso(now + timedelta(days=8)),
        "quote": "实验报告改到下周三下午三点", "session": "1" * 24})
    leftover = tasks.handle_intent(root, device, {
        "kind": "reschedule", "referent": "实验报告", "new_due": "下周五上午十点",
        "new_due_at": timeparse.to_iso(now + timedelta(days=10)),
        "quote": "实验报告改到下周五上午十点", "session": "1" * 24})
    return {"tasks": [first, second, overdue],
            "requests": [main["request"], extra["request"], leftover["request"]]}


def add_overdue_task(root, device, content="交物理作业"):
    """单条「已到点」任务，用来验证提醒的 at-most-once 投递。"""
    now = datetime.now()
    return add_task(root, device, content, "今天",
                    timeparse.to_iso(now - timedelta(minutes=5)))


def seed_many(root, device, count=12):
    """造 count 条未确认待办，用来观察 poll 响应体大小与设备端容量上限。"""
    now = datetime.now()
    return [add_task(root, device, f"第{index + 1}份作业：周三前提交数据结构实验报告",
                     "周三", timeparse.to_iso(now + timedelta(days=1 + index)))
            for index in range(count)]


def mark_done(root, device, task_id):
    """把任务置为 done。

    设备侧没有「完成」动作（receiver 的 ACTIONS 只有 confirm/choose/dismiss_request/
    ack_reminder），所以这里只能绕过接口直接改存储——模拟器用它把「完成」这条状态路径
    走完，同时把「云端缺少完成入口」作为问题记录。
    """
    return store.update_status(root, device, task_id, "done")


def task_snapshot(root, device):
    data = store.load(root, device)
    return {
        "tasks": [{"id": item["id"], "content": item["content"], "status": item["status"],
                   "due": item.get("due"), "due_at": item.get("due_at"),
                   "due_version": item.get("due_version"),
                   "reminder": item.get("reminder")}
                  for item in data["memories"]],
        "requests": [{"id": item["id"], "state": item["state"],
                      "referent": item.get("referent"), "new_due": item.get("new_due"),
                      "resolved_task_id": item.get("resolved_task_id")}
                     for item in data.get("requests", [])],
    }
