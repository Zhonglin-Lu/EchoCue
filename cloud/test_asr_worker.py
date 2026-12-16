"""ASR worker 的成本与可靠性回归：模型常驻、转写幂等、重试元数据。"""

import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import asr_worker

DEVICE = "0123456789ab"
SESSION = "0123456789abcdef01234567"


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = self.root / DEVICE / SESSION
        self.session.mkdir(parents=True)
        self.wav = self.root / DEVICE / f"{SESSION}.wav"
        self.write_wav(b"\x00" * 3200)
        self.job = self.session / "job.json"
        self.job.write_text(json.dumps({
            "device": DEVICE,
            "session": SESSION,
            "wav": self.wav.name,
            "frames": 5,
            "seconds": 0.1,
            "slices": 1,
            "status": "pending",
            "attempts": 0,
            "created": 0,
        }), encoding="utf-8")
        asr_worker._MODELS.clear()
        self.addCleanup(asr_worker._MODELS.clear)

    def write_wav(self, payload):
        with wave.open(str(self.wav), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(payload)

    def payload(self):
        return json.loads(self.job.read_text(encoding="utf-8"))

    def reset_job(self):
        payload = self.payload()
        payload["status"] = "pending"
        self.job.write_text(json.dumps(payload), encoding="utf-8")


class ModelCacheTest(WorkerCase):
    def test_model_is_constructed_once_per_process(self):
        sentinel = object()
        with mock.patch.object(asr_worker, "_construct_model", return_value=sentinel) as build:
            first = asr_worker.load_model(model_size="small", device="cpu", compute_type="int8")
            second = asr_worker.load_model(model_size="small", device="cpu", compute_type="int8")
        self.assertIs(first, sentinel)
        self.assertIs(second, sentinel)
        self.assertEqual(build.call_count, 1)

    def test_model_load_failure_is_not_cached(self):
        with mock.patch.object(asr_worker, "_construct_model", side_effect=OSError("no model")):
            with self.assertRaises(asr_worker.ModelLoadError) as caught:
                asr_worker.load_model(model_size="small", device="cpu")
        self.assertIn("no model", str(caught.exception))
        self.assertEqual(asr_worker._MODELS, {})

    def test_main_returns_nonzero_and_leaves_job_pending_when_load_fails(self):
        argv = ["asr_worker.py", "--data", str(self.root), "--backend", "whisper",
                "--model-size", "small", "--once"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asr_worker, "_construct_model", side_effect=OSError("no model")):
            self.assertEqual(asr_worker.main(), 1)
        self.assertEqual(self.payload()["status"], "pending")

    def test_handle_restores_pending_when_model_load_fails(self):
        with mock.patch.object(asr_worker, "_construct_model", side_effect=OSError("no model")):
            with self.assertRaises(asr_worker.ModelLoadError):
                asr_worker.handle(self.job, self.payload(), "whisper", {})
        payload = self.payload()
        self.assertEqual(payload["status"], "pending")
        self.assertNotIn("started", payload)

    def test_stub_backend_never_loads_the_model(self):
        argv = ["asr_worker.py", "--data", str(self.root), "--backend", "stub", "--once"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(asr_worker, "_construct_model") as build:
            self.assertEqual(asr_worker.main(), 0)
        self.assertEqual(build.call_count, 0)
        self.assertEqual(self.payload()["status"], "done")


class IdempotencyTest(WorkerCase):
    @staticmethod
    def fake_backend(calls):
        def run(wav, **_):
            calls.append(str(wav))
            return {"text": "hello",
                    "segments": [{"start": 0.0, "end": 0.1, "text": "hello"}],
                    "model": "fake"}
        return run

    def test_same_audio_hash_skips_second_decode(self):
        calls = []
        with mock.patch.dict(asr_worker.BACKENDS, {"fake": self.fake_backend(calls)}):
            self.assertTrue(asr_worker.handle(self.job, self.payload(), "fake", {}))
            digest = self.payload()["audio_sha256"]
            self.assertEqual(len(digest), 64)
            transcript = json.loads((self.session / "transcript.json").read_text(encoding="utf-8"))
            self.assertEqual(transcript["audio_sha256"], digest)

            self.reset_job()
            self.assertTrue(asr_worker.handle(self.job, self.payload(), "fake", {}))

        self.assertEqual(len(calls), 1)
        payload = self.payload()
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["skipped"], "duplicate_audio")
        self.assertEqual(payload["audio_sha256"], digest)

    def test_different_audio_hash_decodes_again(self):
        calls = []
        with mock.patch.dict(asr_worker.BACKENDS, {"fake": self.fake_backend(calls)}):
            self.assertTrue(asr_worker.handle(self.job, self.payload(), "fake", {}))
            first = self.payload()["audio_sha256"]
            self.write_wav(b"\x01" * 3200)
            self.reset_job()
            self.assertTrue(asr_worker.handle(self.job, self.payload(), "fake", {}))

        self.assertEqual(len(calls), 2)
        self.assertNotEqual(self.payload()["audio_sha256"], first)
        transcript = json.loads((self.session / "transcript.json").read_text(encoding="utf-8"))
        self.assertEqual(transcript["audio_sha256"], self.payload()["audio_sha256"])


class RetryMetadataTest(WorkerCase):
    def test_three_attempts_record_retries_and_last_error(self):
        def boom(wav, **_):
            raise ValueError("decode failed")

        with mock.patch.dict(asr_worker.BACKENDS, {"boom": boom}):
            payload = self.payload()
            self.assertFalse(asr_worker.handle(self.job, payload, "boom", {}))
            first = self.payload()
            self.assertEqual((first["attempts"], first["retries"], first["status"]),
                             (1, 0, "pending"))
            self.assertIn("decode failed", first["error"])
            self.assertIn("decode failed", first["last_error"])
            self.assertIn("last_failed_at", first)

            self.assertFalse(asr_worker.handle(self.job, payload, "boom", {}))
            second = self.payload()
            self.assertEqual((second["attempts"], second["retries"]), (2, 1))

            self.assertFalse(asr_worker.handle(self.job, payload, "boom", {}))
            third = self.payload()
            self.assertEqual((third["attempts"], third["retries"], third["status"]),
                             (3, 2, "failed"))
            self.assertIn("decode failed", third["last_error"])
            self.assertIn("error", third)
            self.assertIn("last_failed_at", third)

        self.assertEqual(list(asr_worker.find_jobs(self.root, 600)), [])

    def test_success_after_failure_keeps_retry_history(self):
        calls = {"count": 0}

        def flaky(wav, **_):
            calls["count"] += 1
            if calls["count"] == 1:
                raise ValueError("transient")
            return {"text": "ok", "segments": [], "model": "fake"}

        with mock.patch.dict(asr_worker.BACKENDS, {"flaky": flaky}):
            payload = self.payload()
            self.assertFalse(asr_worker.handle(self.job, payload, "flaky", {}))
            self.assertTrue(asr_worker.handle(self.job, payload, "flaky", {}))

        done = self.payload()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["retries"], 1)
        self.assertNotIn("error", done)
        self.assertEqual(done["last_error"], "ValueError: transient")


class SettingsTest(unittest.TestCase):
    def test_word_timestamps_not_in_settings(self):
        # 调用处显式传 False；settings 里不再携带这个没人消费的选项。
        self.assertNotIn("word_timestamps", asr_worker.transcribe_settings())

    def test_vad_filter_defaults_off(self):
        # 2026-12-16 实测：低电平远场录音在 VAD 开启时整段被吞、输出空文本。
        self.assertFalse(asr_worker.transcribe_settings()["vad_filter"])

    def test_vad_filter_explicit_value_is_recorded(self):
        self.assertTrue(asr_worker.transcribe_settings(True)["vad_filter"])
        self.assertFalse(asr_worker.transcribe_settings(False)["vad_filter"])

    def test_vad_filter_flags(self):
        parser = asr_worker.build_parser()
        self.assertFalse(parser.parse_args(["--data", "."]).vad_filter)
        self.assertTrue(parser.parse_args(["--data", ".", "--vad-filter"]).vad_filter)
        self.assertFalse(parser.parse_args(["--data", ".", "--no-vad-filter"]).vad_filter)


if __name__ == "__main__":
    unittest.main()
