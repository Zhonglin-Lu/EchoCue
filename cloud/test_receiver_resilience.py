"""P4/P5/P6/P8 的回归用例：锁范围、分片超时、缺失分片响应与原子发布。"""

import io
import json
import sys
import tempfile
import threading
import time
import unittest
import wave
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import asr_worker
import receiver
import store
from receiver import AudioHandler, AudioServer, FRAME_BYTES, RATE, SLICE_BYTES

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.badge_sim.badge import Badge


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


class ReceiverCase(unittest.TestCase):
    device = "0123456789ab"
    other = "abcdef012345"
    session_id = "0123456789abcdef01234567"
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
        self.session = Path(self.temp.name) / self.device / self.session_id

    def post(self, suffix, chunks=None, key=None, session_id=None, device=None):
        session_id = session_id or self.session_id
        device = device or self.device
        path = f"/v1/audio/{device}/{session_id}/{suffix}"
        start = (f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
                 f"X-Device-Key: {key or self.key}\r\n")
        if chunks is None:
            request = start.encode() + b"Content-Length: 0\r\n\r\n"
        else:
            request = start.encode() + b"Transfer-Encoding: chunked\r\n\r\n"
            request += b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                                for chunk in chunks)
            request += b"0\r\n\r\n"
        transport = Transport(request)
        AudioHandler(transport, ("127.0.0.1", 0), self.server)
        head, _, body = bytes(transport.response).partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), body

    def put_slice(self, seq, size=SLICE_BYTES, session_id=None, device=None):
        return self.post(f"slice/{seq}", iter([bytes([seq & 0xFF]) * size]),
                         session_id=session_id, device=device)[0]

    @staticmethod
    def make_wav(path, frames):
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(RATE)
            audio.writeframes(b"\x00" * (frames * FRAME_BYTES))


class ReminderReliabilityTest(ReceiverCase):
    def setUp(self):
        super().setUp()
        self.server.poll_seen = {}
        self.due = (datetime.now() - timedelta(minutes=5)).replace(microsecond=0).isoformat()
        store.save(self.server.output, self.device, {
            "device": self.device, "memories": [{
                "id": "t_reminder", "type": "todo", "content": "吃药",
                "due": "今天 08:00", "due_at": self.due, "due_version": 1,
                "status": "pending", "owner": "self",
                "reminder": {"state": "armed", "version": 1, "fired_at": None},
            }], "requests": []})

    def reminder(self):
        return store.load(self.server.output, self.device)["memories"][0]["reminder"]

    def test_failed_response_keeps_reminder_armed_and_redelivers(self):
        delivered = self.server.deliver_poll(self.device, lambda payload: False)
        self.assertFalse(delivered)
        self.assertEqual(self.reminder()["state"], "armed")
        payload, ids, _ = self.server.poll(self.device)
        self.assertEqual([item["task_id"] for item in payload["reminders"]], ["t_reminder"])
        self.assertEqual(ids, ["t_reminder"])

    def test_successful_response_marks_fired_and_does_not_redeliver(self):
        delivered = self.server.deliver_poll(self.device, lambda payload: True)
        self.assertTrue(delivered)
        self.assertEqual(self.reminder()["state"], "fired")
        payload, _, _ = self.server.poll(self.device)
        self.assertEqual(payload["reminders"], [])

    def test_device_suppresses_duplicate_same_due_version(self):
        class Response:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        payload = {"now": 1, "confirm": [], "requests": [], "reminders": [
            {"task_id": "t_reminder", "content": "吃药", "due": "今天 08:00",
             "due_at": self.due, "due_version": 1, "fired_at": 1}]}
        actions = []
        badge = Badge.__new__(Badge)
        badge.versions = {}
        badge.fired = set()
        badge.poll = lambda timeout=10: Response(payload)
        badge._act = lambda body: (actions.append(body) or (200, {"state": "acked"}))
        first, _ = badge.poll_round()
        second, _ = badge.poll_round()
        self.assertEqual(first["reminders"][0]["action"], "ack_reminder")
        self.assertEqual(second["reminders"][0]["action"], "duplicate_suppressed")
        self.assertEqual(len(actions), 1)  # 同一 due_version 只响一次


class SliceTimeoutTest(ReceiverCase):
    def test_timeout_scales_with_slice_size(self):
        self.assertGreaterEqual(receiver.slice_timeout(), 40.0)
        self.assertLess(receiver.slice_timeout(), receiver.SLICE_TIMEOUT_MAX)
        self.assertEqual(receiver.slice_timeout(FRAME_BYTES), receiver.SLICE_TIMEOUT_MIN)
        self.assertEqual(receiver.slice_timeout(SLICE_BYTES * 1000), receiver.SLICE_TIMEOUT_MAX)

    def test_slice_slower_than_old_deadline_is_accepted(self):
        # 21 s 时旧实现已经超时；按大小换算后的 deadline 仍应接收。
        with mock.patch.object(receiver.time, "monotonic",
                               side_effect=iter([0.0, 0.0, 21.0])):
            status, _ = self.post("slice/0", iter([bytes(FRAME_BYTES)]))
        self.assertEqual(status, 204)

    def test_slice_past_scaled_deadline_is_rejected(self):
        with mock.patch.object(receiver.time, "monotonic",
                               side_effect=iter([0.0, 0.0, receiver.slice_timeout() + 1])):
            status, _ = self.post("slice/0", iter([bytes(FRAME_BYTES)]))
        self.assertEqual(status, 400)


class FinishMismatchTest(ReceiverCase):
    def test_missing_slices_are_listed(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(2), 204)
        status, body = self.post("finish/3/1500")
        self.assertEqual(status, 409)
        payload = json.loads(body)
        self.assertEqual(payload["missing"], [1])
        self.assertEqual(payload["invalid"], [])
        self.assertEqual(payload["expected"], 3)

    def test_finish_without_any_slice_lists_all_missing(self):
        status, body = self.post("finish/2/1000")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["missing"], [0, 1])

    def test_invalid_slice_size_is_listed(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1, size=FRAME_BYTES), 204)
        status, body = self.post("finish/2/1000")
        self.assertEqual(status, 409)
        payload = json.loads(body)
        self.assertEqual(payload["missing"], [])
        self.assertEqual(payload["invalid"], [1])

    def test_unexpected_slice_is_listed(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1), 204)
        status, body = self.post("finish/1/500")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["unexpected"], ["001.pcm"])

    def test_invalid_count_returns_json_and_success_stays_empty(self):
        status, body = self.post("finish/0/0")
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))
        self.assertEqual(self.put_slice(0), 204)
        status, body = self.post("finish/1/500")
        self.assertEqual((status, body), (204, b""))


class TailSliceTest(ReceiverCase):
    def read_frames(self):
        with wave.open(str(self.session.with_suffix(".wav")), "rb") as audio:
            samples = audio.getnframes()
            return samples * audio.getnchannels() * audio.getsampwidth() // FRAME_BYTES

    def test_short_last_slice_is_accepted(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1, size=FRAME_BYTES), 204)
        status, body = self.post("finish/2/501")
        self.assertEqual((status, body), (204, b""))
        self.assertEqual(self.read_frames(), 501)
        self.assertTrue((self.session / "job.json").exists())

    def test_short_middle_slice_is_rejected(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1, size=FRAME_BYTES), 204)
        self.assertEqual(self.put_slice(2), 204)
        status, body = self.post("finish/3/1001")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["invalid"], [1])
        self.assertFalse(self.session.with_suffix(".wav").exists())

    def test_frame_count_mismatch_is_rejected(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1), 204)
        status, body = self.post("finish/2/999")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["invalid"], [1])
        self.assertFalse(self.session.with_suffix(".wav").exists())

    def test_full_slices_still_publish(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1), 204)
        status, body = self.post("finish/2/1000")
        self.assertEqual((status, body), (204, b""))
        self.assertEqual(self.read_frames(), 1000)


class SessionLockTest(ReceiverCase):
    def test_same_session_shares_lock_and_sessions_differ(self):
        other = Path(self.temp.name) / self.other / "abcdefabcdefabcdefabcdef"
        first = self.server._session_lock(self.session)
        self.assertIs(first, self.server._session_lock(self.session))
        self.assertIsNot(first, self.server._session_lock(other))

    def test_slice_write_does_not_hold_global_lock(self):
        observed = []
        original = Path.write_bytes

        def wrapper(path, data):
            acquired = self.server.lock.acquire(blocking=False)
            if acquired:
                self.server.lock.release()
            observed.append(acquired)
            return original(path, data)

        with mock.patch.object(Path, "write_bytes", wrapper):
            self.assertEqual(self.server.save_slice(self.session, 0, bytes(FRAME_BYTES)), 204)
        self.assertEqual(observed, [True])


class LockScopeTest(ReceiverCase):
    def test_poll_and_other_device_upload_are_not_blocked_by_assembly(self):
        self.assertEqual(self.put_slice(0), 204)
        self.server.poll(self.device)  # 预热 store/tasks 的延迟导入
        started, release = threading.Event(), threading.Event()
        original = AudioServer._assemble_wav

        def slow(session, parts):
            started.set()
            self.assertTrue(release.wait(5), "assembly was never released")
            return original(self.server, session, parts)

        self.server._assemble_wav = slow
        finished = {}

        def do_finish():
            finished["result"] = self.server.finish(self.session, 1, 500)

        finisher = threading.Thread(target=do_finish)
        finisher.start()
        self.assertTrue(started.wait(5))

        latency = {}

        def do_poll():
            begin = time.monotonic()
            self.server.poll(self.device)
            latency["seconds"] = time.monotonic() - begin

        poller = threading.Thread(target=do_poll)
        poller.start()
        poller.join(1.0)
        blocked = poller.is_alive()
        upload = self.server.save_slice(
            Path(self.temp.name) / self.other / ("f" * 24), 0, bytes(FRAME_BYTES))
        release.set()
        finisher.join(5)
        poller.join(1)

        self.assertFalse(blocked, "poll was blocked while another session was assembling")
        self.assertEqual(upload, 204)
        self.assertIn("seconds", latency)
        self.assertLess(latency["seconds"], 0.1868)
        self.assertEqual(finished["result"][0], 204)

    def test_concurrent_finish_assembles_once(self):
        self.assertEqual(self.put_slice(0), 204)
        calls = []
        gate = threading.Event()
        original = AudioServer._assemble_wav

        def slow(session, parts):
            calls.append(session)
            gate.wait(2)
            return original(self.server, session, parts)

        self.server._assemble_wav = slow
        barrier = threading.Barrier(2)
        results = []

        def run():
            barrier.wait()
            results.append(self.server.finish(self.session, 1, 500))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        time.sleep(0.05)
        gate.set()
        for thread in threads:
            thread.join(5)

        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(result[0] for result in results), [204, 204])


class PcmCleanupTest(ReceiverCase):
    def read_frames(self):
        with wave.open(str(self.session.with_suffix(".wav")), "rb") as audio:
            return audio.getnframes() * audio.getnchannels() * audio.getsampwidth() // FRAME_BYTES

    def test_finish_removes_pcm_and_keeps_wav_and_job(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1), 204)
        self.assertEqual(self.post("finish/2/1000"), (204, b""))
        self.assertEqual(list(self.session.glob("*.pcm")), [])
        self.assertTrue(self.session.with_suffix(".wav").exists())
        self.assertEqual(self.read_frames(), 1000)
        job = json.loads((self.session / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(job["status"], "pending")

    def test_pcm_cleanup_happens_after_wav_fsync_before_job(self):
        self.assertEqual(self.put_slice(0), 204)
        wav = self.session.with_suffix(".wav")
        job = self.session / "job.json"
        events = []
        original_fsync, original_cleanup, original_publish = (
            self.server._fsync, self.server._cleanup_pcm, self.server._publish)

        def fsync(path):
            events.append(("fsync", Path(path)))
            return original_fsync(path)

        def cleanup(session):
            events.append(("cleanup", session))
            return original_cleanup(session)

        def publish(source, target):
            events.append(("publish", target))
            return original_publish(source, target)

        with mock.patch.object(self.server, "_fsync", fsync), \
                mock.patch.object(self.server, "_cleanup_pcm", cleanup), \
                mock.patch.object(self.server, "_publish", publish):
            self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)

        wav_at = events.index(("fsync", wav))
        cleanup_at = events.index(("cleanup", self.session))
        job_at = events.index(("publish", job))
        self.assertLess(wav_at, cleanup_at)
        self.assertLess(cleanup_at, job_at)
        self.assertEqual(list(self.session.glob("*.pcm")), [])

    def test_pcm_delete_failure_still_204_and_retry_on_startup(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.put_slice(1), 204)
        original_unlink = Path.unlink

        def fail_pcm(path, *args, **kwargs):
            if path.suffix == ".pcm":
                raise OSError("read-only filesystem")
            return original_unlink(path, *args, **kwargs)

        buffer = io.StringIO()
        with mock.patch.object(Path, "unlink", fail_pcm), mock.patch("sys.stdout", buffer):
            status, body = self.post("finish/2/1000")
        self.assertEqual((status, body), (204, b""))
        self.assertTrue(self.session.with_suffix(".wav").exists())
        self.assertTrue((self.session / "job.json").exists())
        self.assertEqual(len(list(self.session.glob("*.pcm"))), 2)
        self.assertIn("PCM_DELETE_FAILED", buffer.getvalue())

        # 模拟下次启动：凭 WAV + job 重试清理，不需要再走一次 finish。
        self.server.recover_pending()
        self.assertEqual(list(self.session.glob("*.pcm")), [])
        self.assertTrue(self.session.with_suffix(".wav").exists())

    def test_repeated_finish_after_pcm_deleted_is_still_204(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)
        self.assertEqual(list(self.session.glob("*.pcm")), [])
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)
        self.assertTrue(self.session.with_suffix(".wav").exists())
        self.assertTrue((self.session / "job.json").exists())

    def test_wav_only_recovery_is_not_orphan(self):
        wav = self.session.with_suffix(".wav")
        self.session.mkdir(parents=True)
        self.make_wav(wav, 500)
        self.assertEqual(receiver.find_orphans(Path(self.temp.name)), [])
        self.server.recover_pending()
        self.assertTrue((self.session / "job.json").exists())
        self.assertEqual(receiver.find_orphans(Path(self.temp.name)), [])

    def test_cleanup_only_removes_own_pcm(self):
        other = Path(self.temp.name) / self.other / "abcdefabcdefabcdefabcdef"
        other.mkdir(parents=True)
        (other / "000.pcm").write_bytes(bytes(FRAME_BYTES))
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)
        self.assertEqual(list(self.session.glob("*.pcm")), [])
        self.assertTrue((other / "000.pcm").exists())


class AtomicPublishTest(ReceiverCase):
    def test_failed_job_publish_keeps_wav_after_pcm_cleanup(self):
        self.assertEqual(self.put_slice(0), 204)
        wav = self.session.with_suffix(".wav")
        with mock.patch.object(self.server, "_publish", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.server.finish(self.session, 1, 500)
        # PCM 已按顺序删除，此时不能回滚 WAV；保留 WAV 供恢复路径补 job。
        self.assertTrue(wav.exists())
        self.assertFalse((self.session / "000.pcm").exists())
        self.assertFalse((self.session / "job.json").exists())
        self.assertFalse((self.session / "job.json.tmp").exists())
        self.assertFalse(wav.with_suffix(".tmp").exists())
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)
        self.assertTrue(wav.exists())
        self.assertTrue((self.session / "job.json").exists())

    def test_failed_job_intent_leaves_no_partial_files(self):
        self.assertEqual(self.put_slice(0), 204)
        wav = self.session.with_suffix(".wav")
        with mock.patch.object(self.server, "_write_job_intent",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.server.finish(self.session, 1, 500)
        self.assertFalse(wav.exists())
        self.assertFalse(wav.with_suffix(".tmp").exists())
        self.assertFalse((self.session / "job.json").exists())
        self.assertFalse((self.session / "job.json.tmp").exists())
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)

    def test_recover_completes_intent_and_temp_wav(self):
        self.assertEqual(self.put_slice(0), 204)
        wav = self.session.with_suffix(".wav")
        wav_tmp = self.server._assemble_wav(self.session, [self.session / "000.pcm"])
        job_tmp = self.server._write_job_intent(self.session, 500, 1)
        self.server.recover_session(self.session)
        self.assertTrue(wav.exists())
        self.assertFalse(wav_tmp.exists())
        self.assertTrue((self.session / "job.json").exists())
        self.assertFalse(job_tmp.exists())
        payload = json.loads((self.session / "job.json").read_text(encoding="utf-8"))
        self.assertEqual((payload["frames"], payload["slices"], payload["status"]),
                         (500, 1, "pending"))

    def test_recover_completes_intent_with_published_wav(self):
        self.assertEqual(self.put_slice(0), 204)
        wav = self.session.with_suffix(".wav")
        self.server._assemble_wav(self.session, [self.session / "000.pcm"]).replace(wav)
        job_tmp = self.server._write_job_intent(self.session, 500, 1)
        self.server.recover_session(self.session)
        self.assertTrue(wav.exists())
        self.assertTrue((self.session / "job.json").exists())
        self.assertFalse(job_tmp.exists())

    def test_recover_adopts_orphan_wav(self):
        self.session.mkdir(parents=True)
        wav = self.session.with_suffix(".wav")
        self.make_wav(wav, 3)
        self.server.recover_session(self.session)
        payload = json.loads((self.session / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["wav"], wav.name)
        self.assertEqual((payload["frames"], payload["slices"]), (3, 1))
        self.assertTrue(payload.get("recovered"))

    def test_recover_discards_intent_without_audio(self):
        self.session.mkdir(parents=True)
        job_tmp = self.server._write_job_intent(self.session, 500, 1)
        self.server.recover_session(self.session)
        self.assertFalse(job_tmp.exists())
        self.assertFalse((self.session / "job.json").exists())

    def test_recover_discards_partial_assembly(self):
        self.assertEqual(self.put_slice(0), 204)
        partial = self.session.with_suffix(".part")
        partial.write_bytes(b"RIFF" + b"\x00" * 100)
        job_tmp = self.server._write_job_intent(self.session, 500, 1)
        self.server.recover_session(self.session)
        self.assertFalse(partial.exists())
        self.assertFalse(job_tmp.exists())
        self.assertFalse(self.session.with_suffix(".wav").exists())
        self.assertFalse((self.session / "job.json").exists())
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)

    def test_recover_drops_job_without_wav(self):
        self.session.mkdir(parents=True)
        job = self.session / "job.json"
        job.write_text(json.dumps(self.server._job_payload(self.session, 500, 1)),
                       encoding="utf-8")
        self.server.recover_session(self.session)
        self.assertFalse(job.exists())

    def test_finish_rebuilds_dangling_job(self):
        self.assertEqual(self.put_slice(0), 204)
        job = self.session / "job.json"
        job.write_text(json.dumps({"device": self.device, "session": self.session_id,
                                   "wav": f"{self.session_id}.wav", "frames": 999,
                                   "slices": 2, "status": "failed", "attempts": 3}),
                       encoding="utf-8")
        status, _ = self.post("finish/1/500")
        self.assertEqual(status, 204)
        payload = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual((payload["frames"], payload["slices"], payload["status"]),
                         (500, 1, "pending"))
        self.assertTrue(self.session.with_suffix(".wav").exists())

    def test_recover_pending_scans_data_dir(self):
        self.session.mkdir(parents=True)
        self.make_wav(self.session.with_suffix(".wav"), 3)
        self.server.recover_pending()
        self.assertTrue((self.session / "job.json").exists())

    def test_consistent_session_is_untouched(self):
        self.assertEqual(self.put_slice(0), 204)
        self.assertEqual(self.server.finish(self.session, 1, 500)[0], 204)
        job = self.session / "job.json"
        wav = self.session.with_suffix(".wav")
        before = (job.read_text(encoding="utf-8"), wav.stat().st_mtime_ns)
        self.server.recover_session(self.session)
        self.assertEqual((job.read_text(encoding="utf-8"), wav.stat().st_mtime_ns), before)


class FailedJobRetryTest(ReceiverCase):
    def test_failed_jobs_retry_once_when_requested(self):
        self.session.mkdir(parents=True)
        job = self.session / "job.json"
        job.write_text(json.dumps({"device": self.device, "session": self.session_id,
                                   "wav": "x.wav", "status": "failed", "attempts": 3}),
                       encoding="utf-8")
        self.assertEqual(list(asr_worker.find_jobs(self.temp.name, 600)), [])
        retried = set()
        first = [path for path, _ in asr_worker.find_jobs(
            self.temp.name, 600, retry_failed=True, retried=retried)]
        second = [path for path, _ in asr_worker.find_jobs(
            self.temp.name, 600, retry_failed=True, retried=retried)]
        self.assertEqual(first, [job])
        self.assertEqual(second, [])


if __name__ == "__main__":
    unittest.main()
