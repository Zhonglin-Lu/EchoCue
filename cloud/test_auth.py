"""设备凭据的单元测试：两种模式共存、签名校验、时间窗、重放与缓存上限。

默认配置必须与升级前完全一致：共享密钥、不校验签名。
"""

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

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth
import store
from receiver import AudioHandler, AudioServer

DEVICE = "0123456789ab"
OTHER = "abcdef012345"
SESSION = "a" * 24
SHARED = "a" * 64


class AuthCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.devices_path = self.root / "devices.json"
        self.device_key = auth.add_device(self.devices_path, DEVICE)
        self.other_key = auth.add_device(self.devices_path, OTHER)


class TestModes(AuthCase):
    def test_default_is_shared_key(self):
        credentials = auth.Credentials(SHARED, self.devices_path)
        self.assertEqual(credentials.mode, "shared")
        self.assertFalse(credentials.require_signature)
        self.assertTrue(credentials.verify_key(DEVICE, SHARED))
        self.assertTrue(credentials.verify_key(None, SHARED))
        self.assertFalse(credentials.verify_key(DEVICE, self.device_key))
        self.assertFalse(credentials.verify_key(DEVICE, "b" * 64))

    def test_device_mode_uses_per_device_keys(self):
        credentials = auth.Credentials(SHARED, self.devices_path, mode="device")
        self.assertTrue(credentials.verify_key(DEVICE, self.device_key))
        self.assertTrue(credentials.verify_key(OTHER, self.other_key))
        self.assertFalse(credentials.verify_key(DEVICE, self.other_key))
        self.assertFalse(credentials.verify_key(DEVICE, SHARED))
        self.assertFalse(credentials.verify_key("ffffffffffff", SHARED))

    def test_disabled_device_is_rejected(self):
        devices = auth.load_devices(self.devices_path)
        devices[DEVICE]["enabled"] = False
        auth.save_devices(self.devices_path, devices)
        credentials = auth.Credentials(SHARED, self.devices_path, mode="device")
        self.assertFalse(credentials.verify_key(DEVICE, self.device_key))

    def test_device_table_reloads_on_change(self):
        credentials = auth.Credentials(SHARED, self.devices_path, mode="device")
        new_device, new_key = "111111111111", "c" * 64
        self.assertFalse(credentials.verify_key(new_device, new_key))
        auth.add_device(self.devices_path, new_device, key=new_key)
        os.utime(self.devices_path, (time.time() + 2, time.time() + 2))
        self.assertTrue(credentials.verify_key(new_device, new_key))

    def test_missing_devices_file_fails_closed_in_device_mode(self):
        credentials = auth.Credentials(SHARED, self.root / "missing.json", mode="device")
        self.assertFalse(credentials.verify_key(DEVICE, self.device_key))
        shared = auth.Credentials(SHARED, self.root / "missing.json")
        self.assertTrue(shared.verify_key(DEVICE, SHARED))

    def test_add_device_validates_and_protects_file(self):
        with self.assertRaises(ValueError):
            auth.add_device(self.devices_path, "not-a-device")
        with self.assertRaises(ValueError):
            auth.add_device(self.devices_path, DEVICE)  # 已登记
        secret = auth.add_device(self.devices_path, DEVICE, key="d" * 64, force=True)
        self.assertEqual(secret, "d" * 64)
        self.assertEqual(oct(self.devices_path.stat().st_mode & 0o777), "0o600")


class TestSignature(AuthCase):
    def credentials(self, **kwargs):
        options = {"mode": "device", "require_signature": True,
                   "window_seconds": 300, "now": lambda: 1000.0}
        options.update(kwargs)
        return auth.Credentials(SHARED, self.devices_path, **options)

    def test_disabled_signature_accepts_anything(self):
        credentials = auth.Credentials(SHARED, self.devices_path)
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "", "")
        self.assertTrue(ok)
        self.assertEqual(code, "")

    def test_valid_signature_accepted(self):
        credentials = self.credentials()
        body = b'{"action":"confirm"}'
        signature = auth.sign(self.device_key, "POST", "/v1/device/x/action", body, 1000)
        ok, code = credentials.verify_signature(DEVICE, "POST", "/v1/device/x/action",
                                                body, "1000", signature)
        self.assertTrue(ok, code)

    def test_wrong_signature_rejected(self):
        credentials = self.credentials()
        signature = auth.sign(self.other_key, "GET", "/v1/device/x/poll", b"", 1000)
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "1000", signature)
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_BAD_SIGNATURE)

    def test_body_change_breaks_signature(self):
        credentials = self.credentials()
        signature = auth.sign(self.device_key, "POST", "/v1/device/x/action", b"{}", 1000)
        ok, code = credentials.verify_signature(DEVICE, "POST", "/v1/device/x/action",
                                                b'{"a":1}', "1000", signature)
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_BAD_SIGNATURE)

    def test_missing_headers_rejected(self):
        credentials = self.credentials()
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "", "")
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_REQUIRED)

    def test_malformed_signature_rejected(self):
        credentials = self.credentials()
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "1000", "not-hex-签名")
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_BAD_SIGNATURE)

    def test_bad_timestamp_rejected(self):
        credentials = self.credentials()
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "now", "0" * 64)
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_BAD_TIMESTAMP)

    def test_stale_and_future_timestamps_rejected(self):
        credentials = self.credentials()
        for stamp in (1000 - 301, 1000 + 301):
            signature = auth.sign(self.device_key, "GET", "/v1/device/x/poll", b"", stamp)
            ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                    b"", str(stamp), signature)
            self.assertFalse(ok)
            self.assertEqual(code, auth.CODE_STALE)
        # 边界内仍然接受
        signature = auth.sign(self.device_key, "GET", "/v1/device/x/poll", b"", 700)
        ok, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "700", signature)
        self.assertTrue(ok, code)

    def test_replay_rejected(self):
        credentials = self.credentials()
        signature = auth.sign(self.device_key, "GET", "/v1/device/x/poll", b"", 1000)
        first, _ = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                b"", "1000", signature)
        second, code = credentials.verify_signature(DEVICE, "GET", "/v1/device/x/poll",
                                                    b"", "1000", signature)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(code, auth.CODE_REPLAY)

    def test_replay_cache_is_per_device(self):
        credentials = self.credentials(mode="shared")
        signature_a = auth.sign(SHARED, "GET", "/v1/device/a/poll", b"", 1000)
        signature_b = auth.sign(SHARED, "GET", "/v1/device/b/poll", b"", 1000)
        self.assertTrue(credentials.verify_signature(DEVICE, "GET", "/v1/device/a/poll",
                                                     b"", "1000", signature_a)[0])
        self.assertTrue(credentials.verify_signature(OTHER, "GET", "/v1/device/b/poll",
                                                     b"", "1000", signature_b)[0])
        self.assertEqual(credentials.replays.size(DEVICE), 1)
        self.assertEqual(credentials.replays.size(OTHER), 1)

    def test_replay_cache_has_upper_bound(self):
        credentials = self.credentials(replay_capacity=2)
        for index in range(4):
            signature = auth.sign(self.device_key, "GET", f"/p{index}", b"", 1000)
            self.assertTrue(credentials.verify_signature(DEVICE, "GET", f"/p{index}",
                                                         b"", "1000", signature)[0])
        self.assertLessEqual(credentials.replays.size(DEVICE), 2)
        newest = auth.sign(self.device_key, "GET", "/p3", b"", 1000)
        ok, code = credentials.verify_signature(DEVICE, "GET", "/p3", b"", "1000", newest)
        self.assertFalse(ok)
        self.assertEqual(code, auth.CODE_REPLAY)


class TestTransport:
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


class TestHttp(AuthCase):
    def setUp(self):
        super().setUp()
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.root / "data"
        self.server.output.mkdir()
        self.server.lock = threading.Lock()
        self.server.key = SHARED
        self.server.min_free_bytes = 0
        self.server.poll_seen = {}

    def call(self, method, path, key=None, body=b"", headers=None):
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        if key is not None:
            head += f"X-Device-Key: {key}\r\n"
        for name, value in (headers or {}).items():
            head += f"{name}: {value}\r\n"
        if body:
            head += f"Content-Length: {len(body)}\r\n"
        else:
            head += "Content-Length: 0\r\n"
        transport = TestTransport(head.encode() + b"\r\n" + body)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        raw = bytes(transport.response)
        header_block, _, payload = raw.partition(b"\r\n\r\n")
        status = int(header_block.split(b" ", 2)[1])
        return status, json.loads(payload) if payload else None

    def poll_path(self, device=DEVICE):
        return f"/v1/device/{device}/poll"

    def test_default_double_keeps_legacy_shared_key_behavior(self):
        self.assertEqual(self.call("GET", self.poll_path())[0], 403)
        self.assertEqual(self.call("GET", self.poll_path(), key=SHARED)[0], 200)
        # 老路径下即使带了乱七八糟的签名头也不受影响
        headers = {"X-Device-Timestamp": "1", "X-Device-Signature": "junk"}
        self.assertEqual(self.call("GET", self.poll_path(), key=SHARED, headers=headers)[0], 200)

    def test_signature_required_returns_401_with_code(self):
        self.server.credentials = auth.Credentials(
            SHARED, self.devices_path, mode="device", require_signature=True,
            now=lambda: 1000.0)
        status, body = self.call("GET", self.poll_path(), key=self.device_key)
        self.assertEqual(status, 401)
        self.assertEqual(body["code"], auth.CODE_REQUIRED)

    def test_device_mode_accepts_device_key_and_rejects_shared(self):
        self.server.credentials = auth.Credentials(SHARED, self.devices_path, mode="device")
        self.assertEqual(self.call("GET", self.poll_path(), key=self.device_key)[0], 200)
        self.assertEqual(self.call("GET", self.poll_path(), key=SHARED)[0], 403)
        self.assertEqual(self.call("GET", self.poll_path(OTHER), key=self.device_key)[0], 403)

    def test_signed_poll_and_action(self):
        self.server.credentials = auth.Credentials(
            SHARED, self.devices_path, mode="device", require_signature=True,
            now=lambda: 1000.0)
        path = self.poll_path()
        signature = auth.sign(self.device_key, "GET", path, b"", 1000)
        headers = {"X-Device-Timestamp": "1000", "X-Device-Signature": signature}
        self.assertEqual(self.call("GET", path, key=self.device_key, headers=headers)[0], 200)

        item = {"id": "t_auth00000001", "type": "todo", "content": "签名验证", "due": None,
                "due_at": None, "due_version": 0,
                "reminder": {"state": "none", "version": 0, "fired_at": None},
                "people": [], "owner": "self",
                "source": {"session": SESSION, "quote": "签名验证", "start": 0.0, "end": 1.0},
                "confidence": 0.8, "status": "pending", "created": time.time()}
        store.append(self.server.output, DEVICE, [item])
        action = {"action": "confirm", "task_id": item["id"], "due_version": 0}
        body = json.dumps(action, ensure_ascii=False).encode("utf-8")
        path = f"/v1/device/{DEVICE}/action"
        signature = auth.sign(self.device_key, "POST", path, body, 1000)
        status, payload = self.call(
            "POST", path, key=self.device_key, body=body,
            headers={"X-Device-Timestamp": "1000", "X-Device-Signature": signature})
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "confirmed")

        wrong = auth.sign(self.device_key, "POST", path, b"{}", 1000)
        status, payload = self.call(
            "POST", path, key=self.device_key, body=body,
            headers={"X-Device-Timestamp": "1000", "X-Device-Signature": wrong})
        self.assertEqual(status, 401)
        self.assertEqual(payload["code"], auth.CODE_BAD_SIGNATURE)

    def test_events_endpoint_stays_on_shared_key_in_device_mode(self):
        self.server.credentials = auth.Credentials(
            SHARED, self.devices_path, mode="device", require_signature=True,
            now=lambda: 1000.0)
        self.assertEqual(self.call("GET", "/v1/events", key=SHARED)[0], 200)
        self.assertEqual(self.call("GET", "/v1/events", key=self.device_key)[0], 403)

    def test_unknown_post_path_in_device_mode_fails_closed(self):
        self.server.credentials = auth.Credentials(SHARED, self.devices_path, mode="device")
        self.assertEqual(self.call("POST", "/v1/nope", key=self.device_key)[0], 403)


class TestEnv(AuthCase):
    def test_defaults_from_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(auth.MODE_ENV, None)
            os.environ.pop(auth.SIGNATURE_ENV, None)
            credentials = auth.credentials_from_env(SHARED, self.root)
        self.assertEqual(credentials.mode, "shared")
        self.assertFalse(credentials.require_signature)
        self.assertEqual(credentials.window_seconds, auth.DEFAULT_WINDOW_SECONDS)

    def test_env_enables_device_mode_and_signature(self):
        with mock.patch.dict(os.environ, {auth.MODE_ENV: "device",
                                          auth.SIGNATURE_ENV: "1",
                                          auth.WINDOW_ENV: "60",
                                          auth.CACHE_ENV: "8"}):
            credentials = auth.credentials_from_env(SHARED, self.root)
        self.assertEqual(credentials.mode, "device")
        self.assertTrue(credentials.require_signature)
        self.assertEqual(credentials.window_seconds, 60)
        self.assertEqual(credentials.replays.capacity, 8)
        self.assertEqual(credentials.devices.path, self.root / "devices.json")

    def test_invalid_mode_falls_back_to_shared(self):
        with mock.patch.dict(os.environ, {auth.MODE_ENV: "bogus",
                                          auth.WINDOW_ENV: "0"}):
            credentials = auth.credentials_from_env(SHARED, self.root)
        self.assertEqual(credentials.mode, "shared")
        self.assertEqual(credentials.window_seconds, auth.DEFAULT_WINDOW_SECONDS)


if __name__ == "__main__":
    unittest.main()
