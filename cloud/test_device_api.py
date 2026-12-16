"""设备轮询与动作接口的单元测试：GET /v1/device/<device>/poll 与 POST .../action。

覆盖：轮询返回待确认任务与待点选请求、到点提醒只投递一次、四种动作的落库效果、
鉴权 403、参数非法 400、任务或请求不存在 404，以及 due_version 相关的状态冲突 409。
"""

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import store
import tasks
import timeparse
from receiver import AudioHandler, AudioServer


class TestTransport:
    def __init__(self, request):
        self.request = io.BytesIO(request)
        self.response = bytearray()

    def makefile(self, mode, *_):
        assert mode == 'rb'
        return self.request

    def sendall(self, data):
        self.response.extend(data)

    def settimeout(self, _):
        pass


def ago(hours=2):
    """已经过去的 ISO 时间：用来造「到点」任务。"""
    return timeparse.to_iso(datetime.now() - timedelta(hours=hours))


def ahead(days=7):
    """还没到的 ISO 时间：用来造「未到点」任务。"""
    return timeparse.to_iso(datetime.now() + timedelta(days=days))


UNSET = object()  # 区分「没传 new_due_at」与「显式传 None（新时间解析不出绝对时间）」


class DeviceApiTestCase(unittest.TestCase):
    device = "0123456789ab"
    key = "a" * 64

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.root
        self.server.lock = threading.Lock()
        self.server.key = self.key
        self.server.min_free_bytes = 0  # 设备接口用例不走音频落盘

    # ---------- 造数据 ----------

    def add_task(self, content, due, due_at, **changes):
        """直接落一条待办（不经过抽取，避免依赖关键词规则）。"""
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
            "owner": "self",
            "source": {"session": "a" * 24, "quote": content, "start": 0.0, "end": 1.0},
            "confidence": 0.8,
            "status": "pending",
            "created": time.time(),
        }
        task.update(changes)
        store.append(self.root, self.device, [task])
        return task

    def add_request(self, referent="初稿", new_due="下周一", new_due_at=UNSET):
        """造一条待点选的改期请求：两条都含「初稿」的任务谁都不唯一命中。"""
        outcome = tasks.handle_intent(self.root, self.device, {
            "kind": "reschedule", "referent": referent, "new_due": new_due,
            "new_due_at": ahead(14) if new_due_at is UNSET else new_due_at,
            "quote": f"{referent}改到{new_due}", "session": "b" * 24})
        self.assertEqual(outcome["state"], "needs_choice")
        return outcome["request"]

    # ---------- 发请求 ----------

    def call(self, method, suffix, body=None, key=None, raw=None):
        path = f"/v1/device/{self.device}/{suffix}"
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        if key is not False:
            head += f"X-Device-Key: {key or self.key}\r\n"
        if raw is not None:
            request = head.encode() + b"Content-Type: application/json\r\n" \
                + f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw
        elif body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request = head.encode() + b"Content-Type: application/json\r\n" \
                + f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
        else:
            request = head.encode() + b"\r\n"
        transport = TestTransport(request)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        headers, _, payload = bytes(transport.response).partition(b"\r\n\r\n")
        status = int(headers.split(b" ", 2)[1])
        return status, (json.loads(payload.decode("utf-8")) if payload else None)

    def poll(self, **kwargs):
        status, payload = self.call("GET", "poll", **kwargs)
        self.assertEqual(status, 200, payload)
        return payload

    def action(self, body, **kwargs):
        return self.call("POST", "action", body=body, **kwargs)

    def stored(self, task_id):
        return store.get(self.root, self.device, task_id)


class TestPoll(DeviceApiTestCase):
    def test_poll_returns_pending_tasks_and_choice_requests(self):
        first = self.add_task("我周三交初稿", "周三", ahead(7))
        second = self.add_task("我周五交初稿", "周五", ahead(9), owner="李明")
        request = self.add_request()

        payload = self.poll()

        self.assertIsInstance(payload["now"], int)
        self.assertLess(abs(payload["now"] - time.time()), 60)
        self.assertEqual([item["task_id"] for item in payload["confirm"]],
                         [first["id"], second["id"]])
        self.assertEqual(payload["confirm"][0], {
            "task_id": first["id"], "content": "我周三交初稿", "due": "周三",
            "due_at": first["due_at"], "due_version": 1, "owner": "self"})
        self.assertEqual(payload["confirm"][1]["owner"], "李明")
        self.assertEqual(len(payload["requests"]), 1)
        viewed = payload["requests"][0]
        self.assertEqual(viewed["request_id"], request["id"])
        self.assertEqual(viewed["kind"], "reschedule")
        self.assertEqual(viewed["referent"], "初稿")
        self.assertEqual(viewed["new_due"], "下周一")
        self.assertEqual(viewed["new_due_at"], request["new_due_at"])
        self.assertFalse(viewed["time_unrecognized"])
        self.assertEqual({item["task_id"] for item in viewed["candidates"]},
                         {first["id"], second["id"]})
        self.assertEqual(set(viewed["candidates"][0]),
                         {"task_id", "content", "due", "due_at", "score"})
        self.assertEqual(payload["reminders"], [])

    def test_unrecognized_new_time_is_flagged(self):
        self.add_task("我周三交初稿", "周三", ahead(7))
        self.add_task("我周五交初稿", "周五", ahead(9))
        self.add_request(new_due="改天", new_due_at=None)

        viewed = self.poll()["requests"][0]

        self.assertIsNone(viewed["new_due_at"])
        self.assertTrue(viewed["time_unrecognized"])

    def test_due_task_is_delivered_only_once(self):
        task = self.add_task("我周三交初稿", "周三", ago(2))

        first = self.poll()
        self.assertEqual(len(first["reminders"]), 1)
        reminder = first["reminders"][0]
        self.assertEqual(reminder["task_id"], task["id"])
        self.assertEqual(reminder["content"], "我周三交初稿")
        self.assertEqual(reminder["due"], "周三")
        self.assertEqual(reminder["due_at"], task["due_at"])
        self.assertEqual(reminder["due_version"], 1)
        self.assertGreaterEqual(reminder["fired_at"], first["now"] - 1)

        # 放进响应即视为已投递：服务端当场落盘为 fired，重复轮询不再返回
        self.assertEqual(self.stored(task["id"])["reminder"]["state"], "fired")
        self.assertEqual(self.poll()["reminders"], [])
        self.assertEqual(self.poll()["reminders"], [])

    def test_poll_without_any_data_returns_empty_lists(self):
        payload = self.poll()
        self.assertEqual((payload["confirm"], payload["requests"], payload["reminders"]),
                         ([], [], []))
        self.assertFalse((self.root / "memories" / f"{self.device}.json").exists())


class TestActions(DeviceApiTestCase):
    def test_confirm_moves_task_out_of_pending(self):
        task = self.add_task("我周三交初稿", "周三", ahead(7))
        self.assertEqual([item["task_id"] for item in self.poll()["confirm"]], [task["id"]])

        status, payload = self.action({"action": "confirm", "task_id": task["id"],
                                       "due_version": 1})

        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {"action": "confirm", "state": "confirmed",
                                   "task_id": task["id"], "due_version": 1})
        self.assertEqual(self.stored(task["id"])["status"], "confirmed")
        self.assertEqual(self.poll()["confirm"], [])
        # 重发同一条（响应丢了重试）按幂等成功处理
        status, payload = self.action({"action": "confirm", "task_id": task["id"],
                                       "due_version": 1})
        self.assertEqual((status, payload["state"]), (200, "already_confirmed"))

    def test_choose_applies_reschedule_to_the_picked_task(self):
        first = self.add_task("我周三交初稿", "周三", ahead(7))
        second = self.add_task("我周五交初稿", "周五", ahead(9))
        request = self.add_request()

        status, payload = self.action({"action": "choose", "request_id": request["id"],
                                       "task_id": second["id"]})

        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"], "applied")
        self.assertEqual(payload["task_id"], second["id"])
        self.assertEqual(payload["due"], "下周一")
        self.assertEqual(payload["due_at"], request["new_due_at"])
        self.assertEqual(payload["due_version"], 2)
        picked = self.stored(second["id"])
        self.assertEqual((picked["due"], picked["due_at"], picked["due_version"]),
                         ("下周一", request["new_due_at"], 2))
        untouched = self.stored(first["id"])
        self.assertEqual((untouched["due"], untouched["due_version"]), ("周三", 1))
        self.assertEqual(self.poll()["requests"], [])

    def test_dismiss_request_removes_it_from_poll(self):
        self.add_task("我周三交初稿", "周三", ahead(7))
        self.add_task("我周五交初稿", "周五", ahead(9))
        request = self.add_request()
        self.assertEqual(len(self.poll()["requests"]), 1)

        status, payload = self.action({"action": "dismiss_request",
                                       "request_id": request["id"]})

        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"], "dismissed")
        self.assertEqual(self.poll()["requests"], [])
        self.assertEqual(tasks.list_requests(self.root, self.device, "needs_choice"), [])
        status, payload = self.action({"action": "dismiss_request",
                                       "request_id": request["id"]})
        self.assertEqual((status, payload["state"]), (200, "already_dismissed"))

    def test_ack_reminder_records_the_ring(self):
        task = self.add_task("我周三交初稿", "周三", ago(2))
        # 还没投递就确认响铃：服务端没有对应的已投递提醒
        status, payload = self.action({"action": "ack_reminder", "task_id": task["id"],
                                       "due_version": 1})
        self.assertEqual(status, 409, payload)

        self.assertEqual(len(self.poll()["reminders"]), 1)
        status, payload = self.action({"action": "ack_reminder", "task_id": task["id"],
                                       "due_version": 1})

        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["state"], "acked")
        self.assertEqual(payload["due_version"], 1)
        reminder = self.stored(task["id"])["reminder"]
        self.assertEqual(reminder["state"], "fired")
        self.assertGreaterEqual(reminder["acked_at"], payload["acked_at"] - 1)
        # 提醒已投递过，重复确认不再产生新提醒
        self.assertEqual(self.poll()["reminders"], [])


class TestErrors(DeviceApiTestCase):
    def test_bad_key_is_403(self):
        task = self.add_task("我周三交初稿", "周三", ahead(7))
        body = {"action": "confirm", "task_id": task["id"], "due_version": 1}
        self.assertEqual(self.call("GET", "poll", key="b" * 64)[0], 403)
        self.assertEqual(self.action(body, key="b" * 64)[0], 403)
        self.assertEqual(self.call("GET", "poll", key=False)[0], 403)
        self.assertEqual(self.action(body, key=False)[0], 403)
        self.assertEqual(self.call("GET", "poll", key="not-hex")[0], 403)
        # 鉴权失败不产生任何副作用
        self.assertEqual(self.stored(task["id"])["status"], "pending")

    def test_invalid_parameters_are_400(self):
        task = self.add_task("我周三交初稿", "周三", ahead(7))
        self.add_task("我周五交初稿", "周五", ahead(9))
        other = self.add_task("我周五交读书笔记", "周五", ahead(9))  # 不在候选列表里
        request = self.add_request()

        cases = [
            ({"action": "confirm", "task_id": task["id"]}, "缺 due_version"),
            ({"action": "confirm", "task_id": task["id"], "due_version": "1"}, "due_version 不是整数"),
            ({"action": "confirm", "due_version": 1}, "缺 task_id"),
            ({"action": "confirm", "task_id": "", "due_version": 1}, "task_id 为空"),
            ({"action": "choose", "request_id": request["id"]}, "缺 task_id"),
            ({"action": "choose", "task_id": other["id"]}, "缺 request_id"),
            ({"action": "dismiss_request"}, "缺 request_id"),
            ({"action": "ack_reminder", "task_id": task["id"]}, "缺 due_version"),
            ({"action": "explode", "task_id": task["id"]}, "未知动作"),
            ({"task_id": task["id"]}, "缺 action"),
            ([], "请求体不是对象"),
        ]
        for body, reason in cases:
            status, payload = self.action(body)
            self.assertEqual(status, 400, f"{reason}: {payload}")
            self.assertIn("error", payload)

        self.assertEqual(self.action({"action": "choose", "request_id": request["id"],
                                      "task_id": other["id"]})[0], 400)  # 不在候选列表里
        self.assertEqual(self.call("POST", "action", raw=b"{not json")[0], 400)
        self.assertEqual(self.call("POST", "action", raw=b"")[0], 400)
        self.assertEqual(self.call("POST", "action", raw=b"x" * 5000)[0], 400)
        # 参数非法同样没有副作用
        self.assertEqual(self.stored(task["id"])["status"], "pending")
        self.assertEqual(len(tasks.list_requests(self.root, self.device, "needs_choice")), 1)

    def test_unknown_task_or_request_is_404(self):
        task = self.add_task("我周三交初稿", "周三", ahead(7))
        self.add_task("我周五交初稿", "周五", ahead(9))
        request = self.add_request()
        missing = "t_deadbeefcafe"

        self.assertEqual(self.action({"action": "confirm", "task_id": missing,
                                      "due_version": 1})[0], 404)
        self.assertEqual(self.action({"action": "ack_reminder", "task_id": missing,
                                      "due_version": 1})[0], 404)
        self.assertEqual(self.action({"action": "choose", "request_id": request["id"],
                                      "task_id": missing})[0], 404)
        self.assertEqual(self.action({"action": "choose", "request_id": "r_deadbeefcafe",
                                      "task_id": task["id"]})[0], 404)
        self.assertEqual(self.action({"action": "dismiss_request",
                                      "request_id": "r_deadbeefcafe"})[0], 404)
        # 404 也不改任何东西
        self.assertEqual(self.stored(task["id"])["status"], "pending")
        self.assertEqual(len(tasks.list_requests(self.root, self.device, "needs_choice")), 1)

    def test_stale_due_version_is_409(self):
        task = self.add_task("我周三交初稿", "周三", ahead(7))
        self.assertEqual(self.action({"action": "confirm", "task_id": task["id"],
                                      "due_version": 2})[0], 409)
        self.assertEqual(self.stored(task["id"])["status"], "pending")

        # 改期后 due_version 变成 2，设备拿旧版本号来确认会被拒绝
        tasks.apply_reschedule(self.root, self.device, task["id"], "下周一", ahead(14))
        status, payload = self.action({"action": "confirm", "task_id": task["id"],
                                       "due_version": 1})
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["due_version"], 2)
        self.assertEqual(self.stored(task["id"])["status"], "pending")
        self.assertEqual(self.action({"action": "confirm", "task_id": task["id"],
                                      "due_version": 2})[0], 200)

    def test_wrong_method_or_path_is_404(self):
        self.assertEqual(self.call("GET", "action")[0], 404)
        self.assertEqual(self.call("POST", "poll", body={})[0], 404)
        self.assertEqual(self.call("GET", "poll/extra")[0], 404)


if __name__ == "__main__":
    unittest.main()
