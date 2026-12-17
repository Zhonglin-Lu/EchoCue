"""事件 outbox 与游标拉取的单元测试：幂等事件、游标推进、无变更无事件、只读接口。"""

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import events
import store
import tasks
from receiver import AudioHandler, AudioServer

DEVICE = "0123456789ab"
KEY = "a" * 64


def todo(content="我周三交初稿", due="周三", due_at="2026-12-09T09:00:00"):
    version = 1 if due_at else 0
    return {
        "id": tasks.new_task_id(), "type": "todo", "content": content, "due": due,
        "due_at": due_at, "due_version": version,
        "reminder": tasks.reminder_record(version, "armed" if due_at else "none"),
        "people": [], "owner": "self",
        "source": {"session": "a" * 24, "quote": content, "start": 0.0, "end": 1.0},
        "confidence": 0.8, "status": "pending", "created": time.time(),
    }


class EventTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def add(self, **changes):
        task = todo(**changes)
        self.assertEqual(len(store.append(self.root, DEVICE, [task])), 1)
        return task

    def types(self):
        return [event["type"] for event in events.load(self.root)]


class TestEventOutbox(EventTestCase):
    def test_new_memory_writes_one_added_event(self):
        task = self.add()
        stored = events.load(self.root)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["type"], events.TYPE_ADDED)
        self.assertEqual(stored[0]["event_id"],
                         events.event_id(DEVICE, task["id"], events.added_revision()))
        self.assertEqual(stored[0]["memory_id"], task["id"])
        self.assertEqual(stored[0]["memory"]["content"], task["content"])

    def test_duplicate_add_writes_no_second_event(self):
        task = self.add()
        self.assertEqual(store.append(self.root, DEVICE, [task]), [])
        self.assertEqual(self.types(), [events.TYPE_ADDED])

    def test_confirm_and_complete_write_status_events_once(self):
        task = self.add()
        store.update_status(self.root, DEVICE, task["id"], "confirmed")
        store.update_status(self.root, DEVICE, task["id"], "confirmed")  # 重复提交
        store.update_status(self.root, DEVICE, task["id"], "done")
        self.assertEqual(self.types(), [events.TYPE_ADDED, events.TYPE_CONFIRMED,
                                        events.TYPE_COMPLETED])

    def test_unchanged_status_writes_no_event(self):
        task = self.add()
        store.update_status(self.root, DEVICE, task["id"], "pending")  # 本来就是 pending
        self.assertEqual(self.types(), [events.TYPE_ADDED])

    def test_reschedule_writes_one_event_per_new_due_version(self):
        task = self.add()
        tasks.apply_reschedule(self.root, DEVICE, task["id"], "周五晚八点",
                              "2026-12-11T20:00:00")
        stored = events.load(self.root)
        self.assertEqual(self.types(), [events.TYPE_ADDED, events.TYPE_RESCHEDULED])
        self.assertEqual(stored[-1]["revision"], events.due_revision(2))
        self.assertEqual(stored[-1]["memory"]["due_at"], "2026-12-11T20:00:00")
        # 改到同一时间：不落盘、不产生新事件
        tasks.apply_reschedule(self.root, DEVICE, task["id"], "周五晚八点",
                               "2026-12-11T20:00:00")
        self.assertEqual(self.types(), [events.TYPE_ADDED, events.TYPE_RESCHEDULED])

    def test_repeating_the_same_change_is_idempotent(self):
        task = self.add()
        change = (events.TYPE_CONFIRMED, dict(task, status="confirmed"),
                  events.status_revision("confirmed"))
        first = events.record(self.root, DEVICE, [change])
        second = events.record(self.root, DEVICE, [change])
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(len(events.load(self.root)), 2)

    def test_no_change_writes_no_event_file(self):
        self.assertEqual(store.append(self.root, DEVICE, []), [])
        self.assertFalse(events.path(self.root).exists())
        self.assertEqual(events.load(self.root), [])

    def test_cursor_pagination_does_not_repeat(self):
        task = self.add()
        store.update_status(self.root, DEVICE, task["id"], "confirmed")
        store.update_status(self.root, DEVICE, task["id"], "done")

        first = events.read(self.root, cursor=0, limit=2)
        self.assertEqual([item["type"] for item in first["events"]],
                         [events.TYPE_ADDED, events.TYPE_CONFIRMED])
        self.assertEqual(first["next_cursor"], 2)
        self.assertTrue(first["has_more"])

        second = events.read(self.root, cursor=first["next_cursor"], limit=2)
        self.assertEqual([item["type"] for item in second["events"]],
                         [events.TYPE_COMPLETED])
        self.assertEqual(second["next_cursor"], 3)
        self.assertFalse(second["has_more"])

        third = events.read(self.root, cursor=second["next_cursor"])
        self.assertEqual(third["events"], [])
        self.assertEqual(third["next_cursor"], 3)

    def test_corrupt_half_line_is_isolated(self):
        task = self.add()
        # 模拟崩溃留下的半行：没有换行，且不是合法 JSON
        with events.path(self.root).open("a", encoding="utf-8") as handle:
            handle.write('{"event_id": "e_broken", "type": "memory.added"')
        store.update_status(self.root, DEVICE, task["id"], "confirmed")
        stored = events.load(self.root)
        self.assertEqual([item["type"] for item in stored],
                         [events.TYPE_ADDED, events.TYPE_CONFIRMED])
        self.assertEqual([item["event_id"] for item in events.read(self.root)["events"]],
                         [item["event_id"] for item in stored])

    def test_cursor_beyond_end_returns_empty_page(self):
        self.add()
        page = events.read(self.root, cursor=99)
        self.assertEqual(page["events"], [])
        self.assertEqual(page["next_cursor"], 1)
        self.assertFalse(page["has_more"])


class TestTransport:
    """直接驱动 AudioHandler 的最小连接替身（与设备接口测试同一做法）。"""

    def __init__(self, request):
        self.request = io.BytesIO(request)
        self.response = bytearray()

    def makefile(self, mode, *_):
        assert mode == "rb"
        return self.request

    def sendall(self, data):
        self.response.extend(data)

    def settimeout(self, _):
        pass


class TestEventsEndpoint(EventTestCase):
    def setUp(self):
        super().setUp()
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.root
        self.server.lock = threading.Lock()
        self.server.key = KEY
        self.server.min_free_bytes = 0

    def get(self, path, key=KEY):
        head = "GET {0} HTTP/1.1\r\nHost: localhost\r\n".format(path)
        if key is not False:
            head += f"X-Device-Key: {key}\r\n"
        transport = TestTransport((head + "\r\n").encode())
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        headers, _, payload = bytes(transport.response).partition(b"\r\n\r\n")
        status = int(headers.split(b" ", 2)[1])
        return status, (json.loads(payload.decode("utf-8")) if payload else None)

    def seed(self):
        task = self.add()
        store.update_status(self.root, DEVICE, task["id"], "confirmed")
        store.update_status(self.root, DEVICE, task["id"], "done")
        return task

    def test_endpoint_pages_by_cursor(self):
        self.seed()
        status, body = self.get("/v1/events?cursor=0&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["type"] for item in body["events"]],
                         [events.TYPE_ADDED, events.TYPE_CONFIRMED])
        self.assertEqual(body["next_cursor"], 2)
        status, body = self.get("/v1/events?cursor=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["type"] for item in body["events"]],
                         [events.TYPE_COMPLETED])
        self.assertFalse(body["has_more"])

    def test_endpoint_is_read_only_for_same_cursor(self):
        self.seed()
        first = self.get("/v1/events?cursor=0&limit=10")[1]
        second = self.get("/v1/events?cursor=0&limit=10")[1]
        self.assertEqual(first, second)

    def test_endpoint_requires_shared_key(self):
        self.seed()
        status, _ = self.get("/v1/events", key=False)
        self.assertEqual(status, 403)
        status, _ = self.get("/v1/events", key="b" * 64)
        self.assertEqual(status, 403)

    def test_endpoint_rejects_bad_params(self):
        for query in ("cursor=abc", "cursor=-1", "limit=0", "limit=501"):
            with self.subTest(query=query):
                status, body = self.get(f"/v1/events?{query}")
                self.assertEqual(status, 400)
                self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
