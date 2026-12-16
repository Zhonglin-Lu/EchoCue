"""运行时可观测性与磁盘水位的单测。

覆盖：/healthz 无需鉴权且不泄露设备 id/密钥/路径、低水位只拦新会话、
请求日志结构化并脱敏设备 id 与密钥、水位环境变量解析。
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import receiver
import store
from receiver import AudioHandler, AudioServer, SLICE_BYTES
from datetime import datetime, timedelta


class Transport:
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


class OpsCase(unittest.TestCase):
    device = "0123456789ab"
    session_id = "0123456789abcdef01234567"
    key = "a" * 64

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.root
        self.server.lock = threading.Lock()
        self.server.key = self.key
        self.server.assembly_cv = threading.Condition()
        self.server.assemblies = set()
        self.server.sealing = set()
        self.server.min_free_bytes = 500
        self.server._started_at = time.monotonic() - 5
        self.server._disk_state = None

    def set_free(self, free):
        patcher = mock.patch.object(self.server, "disk_free", return_value=free)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, path, key=None):
        request = f"GET {path} HTTP/1.1\r\nHost: localhost\r\n"
        if key is not None:
            request += f"X-Device-Key: {key}\r\n"
        transport = Transport((request + "\r\n").encode())
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        head, _, body = bytes(transport.response).partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), body

    def post(self, suffix, chunks=None, session_id=None):
        session_id = session_id or self.session_id
        path = f"/v1/audio/{self.device}/{session_id}/{suffix}"
        request = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
                   f"X-Device-Key: {self.key}\r\n")
        if chunks is None:
            raw = request.encode() + b"Content-Length: 0\r\n\r\n"
        else:
            raw = request.encode() + b"Transfer-Encoding: chunked\r\n\r\n"
            raw += b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                            for chunk in chunks)
            raw += b"0\r\n\r\n"
        transport = Transport(raw)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        head, _, body = bytes(transport.response).partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), body

    def each_slice(self, seq):
        return iter([bytes([seq & 0xFF]) * SLICE_BYTES])

    @staticmethod
    def log_lines(text):
        return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


class HealthTest(OpsCase):
    def test_healthz_is_public_and_returns_counts(self):
        (self.root / self.device / self.session_id).mkdir(parents=True)
        self.set_free(123456789)
        status, body = self.get("/healthz")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["data_free_bytes"], 123456789)
        self.assertEqual(payload["min_free_bytes"], 500)
        self.assertFalse(payload["disk_low"])
        self.assertEqual(payload["sessions_on_disk"], 1)
        self.assertEqual(payload["active_sessions"], 0)
        self.assertGreaterEqual(payload["uptime_seconds"], 0)

    def test_healthz_accepts_missing_or_bad_key(self):
        self.set_free(10**12)
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertEqual(self.get("/healthz", key="b" * 64)[0], 200)

    def test_healthz_does_not_leak_ids_keys_or_paths(self):
        (self.root / self.device / self.session_id).mkdir(parents=True)
        self.set_free(10**12)
        status, body = self.get("/healthz", key=self.key)
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertNotIn(self.device, text)
        self.assertNotIn(self.session_id, text)
        self.assertNotIn(self.key, text)
        self.assertNotIn(str(self.root), text)

    def test_healthz_reports_degraded_when_disk_low(self):
        self.set_free(100)
        status, body = self.get("/healthz")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "degraded")
        self.assertTrue(payload["disk_low"])
        self.assertEqual(payload["data_free_bytes"], 100)


class DiskWatermarkTest(OpsCase):
    def test_low_disk_rejects_new_session_slice(self):
        self.set_free(100)
        status, _ = self.post("slice/0", self.each_slice(0))
        self.assertEqual(status, 503)
        self.assertFalse((self.root / self.device / self.session_id).exists())

    def test_low_disk_allows_existing_session_slice(self):
        self.set_free(10**12)
        self.assertEqual(self.post("slice/0", self.each_slice(0))[0], 204)
        self.set_free(100)
        self.assertEqual(self.post("slice/1", self.each_slice(1))[0], 204)

    def test_low_disk_rejects_new_session_finish(self):
        self.set_free(100)
        status, body = self.post("finish/1/500")
        self.assertEqual(status, 503)
        self.assertIn("disk", json.loads(body)["error"])

    def test_low_disk_allows_existing_session_finish(self):
        self.set_free(10**12)
        self.assertEqual(self.post("slice/0", self.each_slice(0))[0], 204)
        self.set_free(100)
        self.assertEqual(self.post("finish/1/500")[0], 204)
        self.assertTrue((self.root / self.device / self.session_id / "job.json").exists())

    def test_min_free_bytes_env_override(self):
        with mock.patch.dict(os.environ, {receiver.MIN_FREE_ENV: "1024"}):
            self.assertEqual(receiver.min_free_bytes_from_env(), 1024)
        with mock.patch.dict(os.environ, {receiver.MIN_FREE_ENV: "0"}):
            self.assertEqual(receiver.min_free_bytes_from_env(), 0)
        with mock.patch.dict(os.environ, {receiver.MIN_FREE_ENV: "not-a-number"}):
            self.assertEqual(receiver.min_free_bytes_from_env(), receiver.MIN_FREE_BYTES)
        with mock.patch.dict(os.environ, {receiver.MIN_FREE_ENV: "-1"}):
            self.assertEqual(receiver.min_free_bytes_from_env(), receiver.MIN_FREE_BYTES)

    def test_server_reads_env_at_startup(self):
        with mock.patch.dict(os.environ, {receiver.MIN_FREE_ENV: "1024"}):
            server = AudioServer(("127.0.0.1", 0), self.root, self.key)
        try:
            self.assertEqual(server.min_free_bytes, 1024)
        finally:
            server.server_close()


class PollCapTest(OpsCase):
    def setUp(self):
        super().setUp()
        self.server.poll_seen = {}

    def poll(self):
        status, body = self.get(f"/v1/device/{self.device}/poll", key=self.key)
        self.assertEqual(status, 200)
        self.assertLessEqual(len(body), receiver.POLL_MAX_BYTES)
        return json.loads(body)

    def add_pending(self, count, content=None, reminder_state="none", start=0):
        base = datetime(2026, 12, 17, 8, 0, 0)
        items = []
        for index in range(count):
            number = start + index
            items.append({
                "id": f"t_cap{number:04d}", "type": "todo",
                "content": content or f"任务 {number:02d}",
                "due": f"12-17 {number % 24:02d}:00",
                "due_at": (base + timedelta(minutes=number)).isoformat(),
                "due_version": 1, "status": "pending", "owner": "self",
                "reminder": {"state": reminder_state, "version": 1, "fired_at": None},
            })
        store.append(self.root, self.device, items)

    def test_forty_pending_paged_without_loss_or_duplicates(self):
        self.add_pending(40)
        collected = []
        for _ in range(20):
            payload = self.poll()
            ids = [item["task_id"] for item in payload["confirm"]]
            self.assertFalse(set(ids) & set(collected))
            collected.extend(ids)
            if len(collected) == 40:
                break
        self.assertEqual(len(collected), 40)
        self.assertEqual(len(set(collected)), 40)

    def test_single_oversized_item_is_truncated_to_device_sizes(self):
        self.add_pending(1, content="超" * 5000)
        payload = self.poll()
        self.assertEqual(len(payload["confirm"]), 1)
        view = payload["confirm"][0]
        self.assertLessEqual(len(view["content"].encode("utf-8")),
                             receiver.DEVICE_TEXT_LIMITS["content"])
        self.assertTrue(view["content"])
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                             receiver.POLL_MAX_BYTES)

    def test_reminders_are_prioritized_over_confirm(self):
        self.add_pending(50, content="提醒内容" * 15, reminder_state="armed")
        self.add_pending(5, start=50)  # 这些 pending 没有 due 提醒，排在提醒之后
        now = datetime.now().replace(microsecond=0)
        data = store.load(self.root, self.device)
        for index, memory in enumerate(data["memories"]):
            if index < 50:
                memory["due_at"] = (now - timedelta(minutes=60 - index)).isoformat()
                memory["reminder"] = {"state": "armed", "version": 1, "fired_at": None}
        store.save(self.root, self.device, data)
        payload = self.poll()
        self.assertTrue(payload["reminders"])
        self.assertEqual(payload["confirm"], [])
        due = [item["due_at"] for item in payload["reminders"]]
        self.assertEqual(due, sorted(due))

    def test_requests_are_prioritized_over_confirm(self):
        self.add_pending(20)
        data = store.load(self.root, self.device)
        data["requests"] = [{
            "id": f"r_cap{index:02d}", "state": "needs_choice", "kind": "reschedule",
            "referent": "长" * 200, "new_due": "12-18 09:00",
            "new_due_at": f"2026-12-18T09:{index:02d}:00", "time_unrecognized": False,
            "candidates": [{"task_id": f"t_cap{index:04d}", "content": "候" * 200,
                            "due": "12-18", "due_at": "2026-12-18T09:00:00", "score": 1.0}
                           for _ in range(4)],
        } for index in range(30)]
        store.save(self.root, self.device, data)
        payload = self.poll()
        self.assertTrue(payload["requests"])
        self.assertEqual(payload["confirm"], [])


class RequestLogTest(OpsCase):
    def test_request_log_is_structured_and_masks_device(self):
        self.set_free(10**12)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, body = self.get(f"/v1/device/{self.device}/poll", key=self.key)
        lines = self.log_lines(out.getvalue())
        self.assertEqual(status, 200)
        self.assertTrue(lines)
        record = lines[-1]
        self.assertEqual(record["event"], "request")
        self.assertEqual(record["method"], "GET")
        self.assertEqual(record["path"], "/v1/device/012345******/poll")
        self.assertEqual(record["status"], 200)
        self.assertEqual(record["bytes"], len(body))
        self.assertGreaterEqual(record["duration_ms"], 0)
        self.assertNotIn(self.device, out.getvalue())
        self.assertNotIn(self.key, out.getvalue())

    def test_request_log_redacts_key_in_path(self):
        self.set_free(10**12)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status, _ = self.get(f"/v1/device/{'f' * 64}/poll", key=self.key)
        self.assertEqual(status, 404)
        self.assertIn("<redacted-key>", out.getvalue())
        self.assertNotIn("f" * 64, out.getvalue())

    def test_logs_never_contain_device_key(self):
        self.set_free(10**12)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(self.get(f"/v1/device/{self.device}/poll", key="b" * 64)[0], 403)
            self.assertEqual(self.post("slice/0", self.each_slice(0))[0], 204)
        combined = out.getvalue() + err.getvalue()
        self.assertNotIn(self.key, combined)
        self.assertNotIn("b" * 64, combined)


class OrphanTest(OpsCase):
    device = "98c377f835d4"
    other_device = "abcdef012345"
    other_session = "abcdefabcdefabcdefabcdef"

    def make_session(self, device, session, files=0, job=False, wav=False):
        path = self.root / device / session
        path.mkdir(parents=True, exist_ok=True)
        for index in range(files):
            (path / f"{index:03d}.pcm").write_bytes(b"x" * 640)
        if wav:
            (self.root / device / f"{session}.wav").write_bytes(b"RIFF")
        if job:
            (path / "job.json").write_text("{}", encoding="utf-8")
        return path

    def test_report_orphans_is_read_only(self):
        orphan = self.make_session(self.device, self.session_id, files=2)
        self.make_session(self.other_device, self.other_session, files=1, job=True, wav=True)
        self.make_session(self.other_device, "1" * 24, files=1, job=True)  # dangling job
        self.make_session(self.other_device, "2" * 24)                     # empty dir
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = receiver.report_orphans(self.root)
        self.assertEqual((result["count"], result["files"], result["bytes"]), (1, 2, 1280))
        self.assertEqual(result["deleted"], 0)
        self.assertTrue(orphan.exists())
        text = out.getvalue()
        self.assertIn("ORPHAN_SUMMARY count=1", text)
        self.assertIn(f"{self.device[:6]}******", text)
        self.assertNotIn(self.device, text)

    def test_cleanup_requires_explicit_hours(self):
        orphan = self.make_session(self.device, self.session_id, files=1)
        with contextlib.redirect_stdout(io.StringIO()):
            result = receiver.report_orphans(self.root)
        self.assertEqual(result["deleted"], 0)
        self.assertTrue(orphan.exists())

        with contextlib.redirect_stdout(io.StringIO()):
            result = receiver.report_orphans(self.root, cleanup_hours=24,
                                             now=time.time() + 3600)
        self.assertEqual(result["deleted"], 0)
        self.assertTrue(orphan.exists())

        with contextlib.redirect_stdout(io.StringIO()):
            result = receiver.report_orphans(self.root, cleanup_hours=24,
                                             now=time.time() + 25 * 3600)
        self.assertEqual(result["deleted"], 1)
        self.assertFalse(orphan.exists())

    def test_health_counts_orphans(self):
        self.make_session(self.device, self.session_id, files=1)
        self.make_session(self.other_device, self.other_session, files=1, job=True, wav=True)
        self.make_session(self.other_device, "3" * 24)
        self.set_free(10**12)
        status, body = self.get("/healthz")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["orphan_sessions"], 1)
        self.assertEqual(payload["sessions_on_disk"], 3)

    def test_report_orphans_cli_is_read_only(self):
        orphan = self.make_session(self.device, self.session_id, files=1)
        argv = ["receiver.py", "--output", str(self.root), "--report-orphans"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(receiver.main(), 0)
        self.assertTrue(orphan.exists())
        self.assertFalse((self.root / "receiver.key").exists())

    def test_cleanup_defaults_off_and_rejects_non_positive(self):
        args = receiver.build_parser().parse_args(["--output", str(self.root)])
        self.assertIsNone(args.cleanup_orphans_hours)
        self.assertFalse(args.report_orphans)
        args = receiver.build_parser().parse_args(
            ["--output", str(self.root), "--report-orphans", "--cleanup-orphans-hours", "24"])
        self.assertEqual(args.cleanup_orphans_hours, 24)
        with mock.patch.object(sys, "argv",
                               ["receiver.py", "--cleanup-orphans-hours", "0"]):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    receiver.main()
        self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
