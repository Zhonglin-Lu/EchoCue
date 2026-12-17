"""输入安全单测：路径白名单、越界防护、URL/头部上限、畸形 chunked 与非法参数。"""

import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import receiver
from receiver import (AudioHandler, AudioServer, DEVICE_DIR, FRAME_BYTES, MAX_CHUNKS_PER_SLICE,
                      MAX_HEADER_COUNT, MAX_URL_LENGTH)

DEVICE = "0123456789ab"
SESSION = "0123456789abcdef01234567"
KEY = "a" * 64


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


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir()
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = self.data
        self.server.lock = threading.Lock()
        self.server.key = KEY
        self.server.assembly_cv = threading.Condition()
        self.server.assemblies = set()
        self.server.sealing = set()
        self.server.min_free_bytes = 0
        self.server.limiter = None
        self.server.credentials = None

    def send(self, request):
        transport = Transport(request)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        line = bytes(transport.response).split(b"\r\n", 1)[0]
        parts = line.split(b" ")
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    def request(self, method, path, headers=None, body=b"", chunked=None):
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nX-Device-Key: {KEY}\r\n"
        for name, value in (headers or {}).items():
            if isinstance(value, list):
                head += "".join(f"{name}: {item}\r\n" for item in value)
            else:
                head += f"{name}: {value}\r\n"
        if chunked is not None:
            head += "Transfer-Encoding: chunked\r\n\r\n"
            return (head.encode() + chunked)
        head += f"Content-Length: {len(body)}\r\n\r\n"
        return head.encode() + body

    def outside_files(self):
        return {path for path in Path(self.temp.name).rglob("*") if path.is_file()
                and self.data not in path.parents and path != self.data}

    def slice_path(self, seq=0):
        return f"/v1/audio/{DEVICE}/{SESSION}/slice/{seq}"


class TestIdentifierWhitelist(unittest.TestCase):
    def test_valid_ids_pass(self):
        receiver.validate_ids(DEVICE, SESSION)
        receiver.validate_ids(DEVICE)

    def test_traversal_and_shapes_rejected(self):
        bad_devices = ["../" + "a" * 9, "/etc/passwd", "", "0123456789AB", "0123456789abc",
                       "../../../../tmp", "%2e%2e%2f", "0123456789aé", " 0123456789ab"]
        for device in bad_devices:
            with self.subTest(device=device):
                with self.assertRaises(ValueError):
                    receiver.validate_ids(device, SESSION)
        bad_sessions = ["..", "a" * 23, "a" * 25, "../" + "a" * 21, "A" * 24, "x/../../" + "a" * 16]
        for session in bad_sessions:
            with self.subTest(session=session):
                with self.assertRaises(ValueError):
                    receiver.validate_ids(DEVICE, session)

    def test_session_path_stays_inside_root(self):
        with tempfile.TemporaryDirectory() as root:
            path = receiver.session_path(root, DEVICE, SESSION)
            self.assertEqual(path, Path(root).resolve() / DEVICE / SESSION)
            for device, session in (("..", SESSION), (DEVICE, ".."),
                                    ("/tmp", SESSION), (DEVICE, "../../etc")):
                with self.subTest(device=device, session=session):
                    with self.assertRaises(ValueError):
                        receiver.session_path(root, device, session)

    def test_symlinked_device_dir_is_rejected(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            (Path(root) / DEVICE).symlink_to(outside)
            with self.assertRaises(ValueError):
                receiver.session_path(root, DEVICE, SESSION)


class TestPathTraversalOverHttp(Case):
    def test_dotdot_device_rejected_without_writing(self):
        for path in ("/v1/audio/../../../tmp/aaaaaaaaaaaa/" + SESSION + "/slice/0",
                     "/v1/audio/" + DEVICE + "/../../../../tmp/slice/0",
                     "/v1/audio/" + DEVICE + "/" + ("a" * 23) + "/slice/0"):
            with self.subTest(path=path):
                self.assertEqual(self.send(self.request("POST", path,
                                                        chunked=b"0\r\n\r\n")), 400)
        self.assertEqual(self.outside_files(), set())
        self.assertEqual(list(self.data.rglob("*.pcm")), [])

    def test_percent_encoded_traversal_rejected(self):
        path = f"/v1/audio/%2e%2e%2f{DEVICE}/{SESSION}/slice/0"
        self.assertEqual(self.send(self.request("POST", path, chunked=b"0\r\n\r\n")), 400)
        self.assertEqual(self.outside_files(), set())

    def test_absolute_target_rejected(self):
        request = (f"GET http://evil.example/v1/device/{DEVICE}/poll HTTP/1.1\r\n"
                   f"Host: evil.example\r\nX-Device-Key: {KEY}\r\n\r\n").encode()
        self.assertEqual(self.send(request), 400)

    def test_slice_seq_out_of_range(self):
        for seq in (180, 999):
            with self.subTest(seq=seq):
                self.assertEqual(self.send(self.request("POST", self.slice_path(seq),
                                                        chunked=b"0\r\n\r\n")), 400)


class TestRequestLimits(Case):
    def test_long_url_rejected_with_414(self):
        path = "/v1/audio/" + "a" * (MAX_URL_LENGTH + 100)
        self.assertEqual(self.send(self.request("GET", path)), 414)

    def test_too_many_headers_rejected_with_431(self):
        headers = {"X-Pad%d" % index: "1" for index in range(MAX_HEADER_COUNT + 5)}
        self.assertEqual(self.send(self.request("GET", "/healthz", headers=headers)), 431)

    def test_oversized_header_line_rejected_with_431(self):
        headers = {"X-Big": "b" * (receiver.MAX_HEADER_LINE + 100)}
        self.assertEqual(self.send(self.request("GET", "/healthz", headers=headers)), 431)

    def test_oversized_header_total_rejected_with_431(self):
        headers = {"X-Pad%d" % index: "c" * 900 for index in range(10)}  # 约 9 KB
        self.assertEqual(self.send(self.request("GET", "/healthz", headers=headers)), 431)

    def test_legitimate_request_still_works(self):
        path = f"/v1/device/{DEVICE}/poll"
        self.assertEqual(self.send(self.request("GET", path)), 200)


class TestMalformedChunked(Case):
    def test_invalid_chunk_header(self):
        chunked = b"zz\r\n" + b"\x00" * FRAME_BYTES + b"\r\n0\r\n\r\n"
        self.assertEqual(self.send(self.request("POST", self.slice_path(), chunked=chunked)), 400)

    def test_chunk_larger_than_slice(self):
        chunked = b"ffffff\r\n" + b"\x00" * 64
        self.assertEqual(self.send(self.request("POST", self.slice_path(), chunked=chunked)), 400)

    def test_truncated_chunk(self):
        chunked = b"2\r\n" + b"\x00"  # 声明 2 字节只给 1 字节
        self.assertEqual(self.send(self.request("POST", self.slice_path(), chunked=chunked)), 400)

    def test_odd_frame_count_rejected(self):
        chunked = b"1\r\n" + b"\x00" + b"\r\n0\r\n\r\n"   # 1 字节不是 640 的整数倍
        self.assertEqual(self.send(self.request("POST", self.slice_path(), chunked=chunked)), 400)

    def test_chunk_flood_rejected(self):
        chunks = b"1\r\n\x00\r\n" * (MAX_CHUNKS_PER_SLICE + 1)
        self.assertEqual(self.send(self.request("POST", self.slice_path(),
                                                chunked=chunks + b"0\r\n\r\n")), 400)

    def test_chunked_not_allowed_on_action(self):
        path = f"/v1/device/{DEVICE}/action"
        request = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\nX-Device-Key: {KEY}\r\n"
                   f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode()
        self.assertEqual(self.send(request), 400)


class TestBadJsonAndParams(Case):
    def test_invalid_json_action(self):
        path = f"/v1/device/{DEVICE}/action"
        self.assertEqual(self.send(self.request("POST", path, body=b"{not json")), 400)
        self.assertEqual(self.send(self.request("POST", path, body=b"")), 400)

    def test_oversized_action_body(self):
        path = f"/v1/device/{DEVICE}/action"
        self.assertEqual(self.send(self.request("POST", path,
                                                body=b"x" * (receiver.MAX_ACTION_BYTES + 1))), 400)

    def test_events_limits_and_cursor(self):
        cases = [("?limit=0", 400), ("?limit=501", 400), ("?limit=-1", 400),
                 ("?cursor=-1", 400), ("?cursor=abc", 400), ("?limit=999999999999", 400),
                 ("?cursor=0&limit=100", 200)]
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(self.send(self.request("GET", "/v1/events" + query)), expected)


class TestRejectLogging(Case):
    def test_out_of_range_slice_logs_reject_line(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = self.send(self.request("POST", self.slice_path(180), chunked=b"0\r\n\r\n"))
        self.assertEqual(status, 400)
        events = [json.loads(line) for line in buffer.getvalue().splitlines()
                  if line.startswith("{")]
        rejects = [event for event in events if event.get("event") == "reject"]
        self.assertTrue(rejects)
        self.assertEqual(rejects[-1]["code"], "invalid_request")
        self.assertEqual(rejects[-1]["status"], 400)
        self.assertIn("slice seq", rejects[-1]["detail"])

    def test_oversized_url_logs_reject_line(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = self.send(self.request("GET", "/v1/audio/" + "a" * MAX_URL_LENGTH))
        self.assertEqual(status, 414)
        events = [json.loads(line) for line in buffer.getvalue().splitlines()
                  if line.startswith("{")]
        rejects = [event for event in events if event.get("event") == "reject"]
        self.assertTrue(rejects)
        self.assertEqual(rejects[-1]["code"], "url_too_long")


class TestNoFilesOutsideRoot(Case):
    def test_valid_slice_writes_only_inside_data(self):
        body = b"\x01" * FRAME_BYTES
        chunked = b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
        self.assertEqual(self.send(self.request("POST", self.slice_path(), chunked=chunked)), 204)
        self.assertEqual(self.outside_files(), set())
        written = {path.relative_to(self.data).as_posix() for path in self.data.rglob("*")
                   if path.is_file()}
        self.assertEqual(written, {f"{DEVICE}/{SESSION}/000.pcm"})
        self.assertTrue(DEVICE_DIR.fullmatch(DEVICE))


if __name__ == "__main__":
    unittest.main()
