import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import wave

from receiver import AudioHandler, AudioServer, FRAME_BYTES, SLICE_BYTES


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


class ReceiverTest(unittest.TestCase):
    device = "0123456789ab"
    session = "0123456789abcdef01234567"
    key = "a" * 64

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.server = AudioServer.__new__(AudioServer)
        self.server.output = Path(self.temp.name)
        self.server.lock = threading.Lock()
        self.server.key = self.key
        self.server.assembly_cv = threading.Condition()
        self.server.assemblies = set()
        self.server.sealing = set()
        self.server.min_free_bytes = 0  # 单测不依赖宿主机剩余空间

    def post(self, suffix, chunks=None, key=None):
        path = f"/v1/audio/{self.device}/{self.session}/{suffix}"
        start = f"POST {path} HTTP/1.1\r\nHost: localhost\r\nX-Device-Key: {key or self.key}\r\n"
        if chunks is None:
            request = start.encode() + b"Content-Length: 0\r\n\r\n"
        else:
            request = start.encode() + b"Transfer-Encoding: chunked\r\n\r\n"
            request += b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" for chunk in chunks)
            request += b"0\r\n\r\n"
        transport = TestTransport(request)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        return int(transport.response.split(b" ", 2)[1])

    def job_path(self):
        return Path(self.temp.name) / self.device / self.session / "job.json"

    def test_full_and_tail_with_duplicate(self):
        full = bytes([1]) * SLICE_BYTES
        tail = bytes([2]) * FRAME_BYTES
        self.assertEqual(self.post("slice/0", iter([full[:640], full[640:]])), 204)
        self.assertEqual(self.post("slice/0", iter([full])), 204)
        self.assertEqual(self.post("slice/0", iter([bytes(SLICE_BYTES)])), 409)
        self.assertEqual(self.post("slice/1", iter([tail])), 204)
        self.assertEqual(self.post("finish/2/501"), 204)
        self.assertEqual(self.post("finish/2/501"), 204)
        self.assertEqual(self.post("slice/2", iter([tail])), 409)
        path = Path(self.temp.name) / self.device / f"{self.session}.wav"
        with wave.open(str(path), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 16000))
            self.assertEqual(wav.getnframes(), (SLICE_BYTES + FRAME_BYTES) // 2)
            self.assertEqual(wav.readframes(wav.getnframes()), full + tail)

    def test_credentials_and_missing_or_misaligned_audio(self):
        frame = bytes(FRAME_BYTES)
        self.assertEqual(self.post("slice/0", iter([frame]), key="b" * 64), 403)
        self.assertEqual(self.post("slice/0", iter([frame[:1]])), 400)
        self.assertEqual(self.post("finish/1/1"), 409)
        self.assertEqual(self.post("slice/1", iter([frame])), 204)
        self.assertEqual(self.post("finish/2/501"), 409)
        self.assertEqual(self.post("slice/0", iter([frame])), 204)
        self.assertEqual(self.post("finish/2/501"), 409)
        self.assertFalse(list(Path(self.temp.name).rglob("*.wav")))
        self.assertFalse(self.job_path().exists())

    def test_finish_queues_one_job(self):
        full = bytes([1]) * SLICE_BYTES
        self.assertEqual(self.post("slice/0", iter([full])), 204)
        self.assertEqual(self.post("finish/1/500"), 204)
        payload = json.loads(self.job_path().read_text(encoding="utf-8"))
        self.assertEqual(payload["device"], self.device)
        self.assertEqual(payload["session"], self.session)
        self.assertEqual(payload["wav"], f"{self.session}.wav")
        self.assertEqual(payload["frames"], 500)
        self.assertEqual(payload["seconds"], 10.0)
        self.assertEqual(payload["slices"], 1)
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["attempts"], 0)
        created = payload["created"]
        self.assertEqual(self.post("finish/1/500"), 204)
        self.assertEqual(json.loads(self.job_path().read_text(encoding="utf-8"))["created"], created)


if __name__ == "__main__":
    unittest.main()
