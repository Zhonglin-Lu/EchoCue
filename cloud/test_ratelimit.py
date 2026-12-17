"""每设备限流的单元测试：令牌桶、正常节奏、突发 429、恢复与设备隔离。"""

import io
import json
import sys
import tempfile
import threading
import unittest
import weakref
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratelimit
from receiver import AudioHandler, AudioServer

DEVICE = "0123456789ab"
OTHER = "abcdef012345"
SESSION = "a" * 24
KEY = "a" * 64


class TokenBucketTest(unittest.TestCase):
    def test_burst_then_refill(self):
        bucket = ratelimit.TokenBucket(rate=2.0, burst=3, now=0.0)
        self.assertEqual([bucket.take(now=0.0)[0] for _ in range(3)], [True, True, True])
        allowed, retry = bucket.take(now=0.0)
        self.assertFalse(allowed)
        self.assertEqual(retry, 1)
        self.assertTrue(bucket.take(now=0.5)[0])  # 2 个/秒 → 0.5 秒补一个

    def test_retry_after_is_seconds_until_next_token(self):
        bucket = ratelimit.TokenBucket(rate=0.5, burst=1, now=0.0)
        bucket.take(now=0.0)
        allowed, retry = bucket.take(now=0.0)
        self.assertFalse(allowed)
        self.assertEqual(retry, 2)  # 0.5 个/秒 → 等 2 秒
        self.assertTrue(bucket.take(now=2.0)[0])

    def test_tokens_never_exceed_burst(self):
        bucket = ratelimit.TokenBucket(rate=1.0, burst=2, now=0.0)
        bucket.take(now=100.0)
        self.assertEqual(bucket.tokens, 1.0)


class LimiterTest(unittest.TestCase):
    def test_normal_realtime_upload_never_limited(self):
        # 32 KB/s 实时 = 10 秒一片；30 分钟会话 180 片，全程不应触发限流
        limiter = ratelimit.Limiter()
        now = 0.0
        for _ in range(180):
            self.assertTrue(limiter.take(DEVICE, "slice", now=now)[0])
            now += 10.0
            self.assertTrue(limiter.take(DEVICE, "poll", now=now)[0])

    def test_burst_over_limit_is_blocked(self):
        limiter = ratelimit.Limiter({"slice": (1.0, 2), "finish": (1.0, 1), "poll": (1.0, 1)})
        self.assertEqual([limiter.take(DEVICE, "slice", now=0.0)[0] for _ in range(3)],
                         [True, True, False])

    def test_recovers_after_retry_after(self):
        limiter = ratelimit.Limiter({"slice": (1.0, 1), "finish": (1.0, 1), "poll": (1.0, 1)})
        self.assertTrue(limiter.take(DEVICE, "slice", now=0.0)[0])
        allowed, retry = limiter.take(DEVICE, "slice", now=0.0)
        self.assertFalse(allowed)
        self.assertTrue(limiter.take(DEVICE, "slice", now=retry)[0])

    def test_devices_do_not_affect_each_other(self):
        limiter = ratelimit.Limiter({"slice": (1.0, 1), "finish": (1.0, 1), "poll": (1.0, 1)})
        self.assertTrue(limiter.take(DEVICE, "slice", now=0.0)[0])
        self.assertFalse(limiter.take(DEVICE, "slice", now=0.0)[0])
        self.assertTrue(limiter.take(OTHER, "slice", now=0.0)[0])

    def test_buckets_do_not_affect_each_other(self):
        limiter = ratelimit.Limiter({"slice": (1.0, 1), "finish": (1.0, 1), "poll": (1.0, 1)})
        self.assertTrue(limiter.take(DEVICE, "slice", now=0.0)[0])
        self.assertFalse(limiter.take(DEVICE, "slice", now=0.0)[0])
        self.assertTrue(limiter.take(DEVICE, "poll", now=0.0)[0])

    def test_idle_devices_are_pruned(self):
        limiter = ratelimit.Limiter()
        limiter.take(DEVICE, "slice", now=0.0)
        limiter.take(OTHER, "slice", now=ratelimit.IDLE_SECONDS + 1)
        self.assertNotIn(DEVICE, limiter.seen)
        self.assertIn(OTHER, limiter.seen)


class EnvTest(unittest.TestCase):
    def test_env_overrides_defaults(self):
        with mock.patch.dict("os.environ", {"ECHOCUE_RL_SLICE_RATE": "0.5",
                                            "ECHOCUE_RL_SLICE_BURST": "7"}):
            limits = ratelimit.limits_from_env()
        self.assertEqual(limits["slice"], (0.5, 7))
        self.assertEqual(limits["poll"], (ratelimit.POLL_RATE, ratelimit.POLL_BURST))

    def test_invalid_env_falls_back(self):
        with mock.patch.dict("os.environ", {"ECHOCUE_RL_POLL_RATE": "fast",
                                            "ECHOCUE_RL_POLL_BURST": "0"}):
            limits = ratelimit.limits_from_env()
        self.assertEqual(limits["poll"], (ratelimit.POLL_RATE, ratelimit.POLL_BURST))


class TestTransport:
    """直接驱动 AudioHandler 的最小连接替身。"""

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


class RateLimitHttpTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.root
        self.server.lock = threading.Lock()
        self.server.key = KEY
        self.server.min_free_bytes = 0
        self.server.poll_seen = {}
        # finish 路径需要这些结构；用 __new__ 构造的替身不会走 __init__
        self.server.assembly_cv = threading.Condition()
        self.server.assemblies = set()
        self.server.sealing = set()
        self.server.session_locks = weakref.WeakValueDictionary()
        self.server.locks_lock = threading.Lock()
        self.server.limiter = ratelimit.Limiter(
            {"slice": (0.001, 2), "finish": (0.001, 1), "poll": (0.001, 1)})

    def call(self, method, path, key=KEY):
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        if key is not None:
            head += f"X-Device-Key: {key}\r\n"
        head += "Content-Length: 0\r\n\r\n"
        transport = TestTransport(head.encode())
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        raw = bytes(transport.response)
        headers, _, payload = raw.partition(b"\r\n\r\n")
        lines = headers.decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        parsed = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            parsed[name.strip().lower()] = value.strip()
        body = json.loads(payload.decode("utf-8")) if payload else None
        return status, parsed, body

    def slice_path(self, device=DEVICE):
        return f"/v1/audio/{device}/{SESSION}/slice/0"

    def test_slice_burst_returns_429_with_retry_after(self):
        self.assertEqual(self.call("POST", self.slice_path())[0], 400)  # 放行后因 body 非法 400
        self.assertEqual(self.call("POST", self.slice_path())[0], 400)
        status, headers, body = self.call("POST", self.slice_path())
        self.assertEqual(status, 429)
        self.assertEqual(body["bucket"], "slice")
        self.assertGreaterEqual(body["retry_after"], 1)
        self.assertEqual(headers.get("retry-after"), str(body["retry_after"]))

    def test_finish_burst_returns_429(self):
        path = f"/v1/audio/{DEVICE}/{SESSION}/finish/1/500"
        self.assertEqual(self.call("POST", path)[0], 409)  # 没分片：放行后 409
        status, headers, _ = self.call("POST", path)
        self.assertEqual(status, 429)
        self.assertIn("retry-after", headers)

    def test_poll_burst_returns_429(self):
        path = f"/v1/device/{DEVICE}/poll"
        self.assertEqual(self.call("GET", path)[0], 200)
        status, headers, body = self.call("GET", path)
        self.assertEqual(status, 429)
        self.assertEqual(body["bucket"], "poll")
        self.assertIn("retry-after", headers)

    def test_other_device_is_not_limited(self):
        for _ in range(2):
            self.call("POST", self.slice_path())
        self.assertEqual(self.call("POST", self.slice_path())[0], 429)
        self.assertEqual(self.call("POST", self.slice_path(OTHER))[0], 400)

    def test_no_limiter_in_test_doubles_by_default(self):
        server = AudioServer.__new__(AudioServer)
        server.output = self.root
        server.lock = threading.Lock()
        server.key = KEY
        server.min_free_bytes = 0
        self.assertIsNone(getattr(server, "limiter", None))


if __name__ == "__main__":
    unittest.main()
