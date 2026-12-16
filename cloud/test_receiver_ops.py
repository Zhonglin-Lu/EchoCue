"""运行时可观测性与磁盘水位的单测。

覆盖：/healthz 无需鉴权且不泄露设备 id/密钥/路径、低水位只拦新会话、
请求日志结构化并脱敏设备 id 与密钥、水位环境变量解析。
"""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import receiver
from receiver import AudioHandler, AudioServer, SLICE_BYTES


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


if __name__ == "__main__":
    unittest.main()
