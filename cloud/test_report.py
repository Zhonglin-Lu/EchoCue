"""验收摘要工具单测：正常数据、缺 job、帧数不符、未来时间戳、孤儿会话。"""

import json
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import extract  # noqa: E402
import store  # noqa: E402
from tools import report  # noqa: E402

DEVICE = "0123456789ab"
SESSION = "a" * 24
FRAMES = 1500          # 30 秒 @ 50 fps
SECONDS = 30.0


def write_wav(path, frames=FRAMES):
    """按 receiver 的落盘格式写 WAV：16 kHz、单声道、16 bit，1 设备帧 = 320 采样。"""
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * frames * 320)


class ReportTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.session_dir = self.data / DEVICE / SESSION
        self.session_dir.mkdir(parents=True)
        write_wav(self.data / DEVICE / f"{SESSION}.wav")
        self.job = {"device": DEVICE, "session": SESSION, "wav": f"{SESSION}.wav",
                    "frames": FRAMES, "seconds": SECONDS, "slices": 3,
                    "status": "done", "created": time.time()}
        self.write_job()
        (self.session_dir / "transcript.json").write_text(
            json.dumps({"device": DEVICE, "session": SESSION, "text": "测试",
                        "segments": [{"start": 0.0, "end": 1.0, "text": "测试"}]},
                       ensure_ascii=False), encoding="utf-8")
        self.add_memory()

    def write_job(self):
        (self.session_dir / "job.json").write_text(
            json.dumps(self.job, ensure_ascii=False), encoding="utf-8")

    def add_memory(self, **overrides):
        item = extract.build_item(SESSION, "key_point", "期末必考动态规划", None, [],
                                  "期末必考动态规划", 0.0, 1.0, 0.8)
        item.update(overrides)
        store.append(self.data, DEVICE, [item])
        return item

    def report(self, **kwargs):
        return report.build_report(self.data, **kwargs)

    @staticmethod
    def check(result, ident):
        return next(item for item in result["checks"] if item["id"] == ident)


class TestHealthyData(ReportTestCase):
    def test_healthy_data_passes(self):
        result = self.report()
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["devices"], 1)
        self.assertEqual(result["summary"]["sessions"], 1)
        self.assertEqual(result["summary"]["job_status"], {"done": 1})
        self.assertEqual(result["summary"]["wav_total_seconds"], SECONDS)
        self.assertEqual(result["summary"]["transcripts"], 1)
        self.assertEqual(result["summary"]["memories"]["key_point"], 1)
        self.assertEqual(result["summary"]["event_total"], 1)
        self.assertEqual(self.check(result, "wav.has_job")["status"], "PASS")
        self.assertEqual(self.check(result, "job.frames_match")["status"], "PASS")
        self.assertEqual(self.check(result, "events.aligned_with_memories")["status"], "PASS")

    def test_device_filter_excludes_other_devices(self):
        result = self.report(device_filter="ffffffffffff")
        self.assertEqual(result["summary"]["sessions"], 0)
        self.assertTrue(result["ok"])
        self.assertEqual(self.report(device_filter=DEVICE)["summary"]["sessions"], 1)

    def test_since_hours_excludes_old_sessions(self):
        old = time.time() - 48 * 3600
        for path in [self.data / DEVICE / f"{SESSION}.wav", self.session_dir / "job.json",
                     self.session_dir / "transcript.json"]:
            import os
            os.utime(path, (old, old))
        self.assertEqual(self.report(since_hours=1)["summary"]["sessions"], 0)
        self.assertEqual(self.report(since_hours=72)["summary"]["sessions"], 1)


class TestBrokenData(ReportTestCase):
    def test_missing_job_fails(self):
        (self.session_dir / "job.json").unlink()
        result = self.report()
        self.assertFalse(result["ok"])
        check = self.check(result, "wav.has_job")
        self.assertEqual(check["status"], "FAIL")
        self.assertIn("1 个 WAV 缺 job.json", check["detail"])

    def test_frame_mismatch_fails(self):
        self.job["frames"] = FRAMES - 500
        self.write_job()
        result = self.report()
        self.assertFalse(result["ok"])
        check = self.check(result, "job.frames_match")
        self.assertEqual(check["status"], "FAIL")

    def test_done_job_without_wav_fails(self):
        (self.data / DEVICE / f"{SESSION}.wav").unlink()
        result = self.report()
        self.assertFalse(result["ok"])
        self.assertEqual(self.check(result, "job.done_has_wav")["status"], "FAIL")
        # WAV 缺失时帧数检查无从比较，不应误报
        self.assertEqual(self.check(result, "job.frames_match")["status"], "PASS")

    def test_missing_events_fails_alignment(self):
        (self.data / "events.jsonl").unlink()
        result = self.report()
        self.assertFalse(result["ok"])
        self.assertEqual(self.check(result, "events.aligned_with_memories")["status"], "FAIL")

    def test_pcm_leftover_after_done_fails(self):
        (self.session_dir / "000.pcm").write_bytes(b"\x00" * 640)
        result = self.report()
        self.assertFalse(result["ok"])
        self.assertEqual(self.check(result, "pcm.cleared")["status"], "FAIL")

    def test_tmp_file_warns(self):
        (self.session_dir / "job.json.tmp").write_text("{}", encoding="utf-8")
        result = self.report()
        self.assertEqual(self.check(result, "temp.clean")["status"], "WARN")
        self.assertTrue(result["ok"])       # 临时文件只告警


class TestTimestamps(ReportTestCase):
    def test_future_timestamp_warns(self):
        path = self.data / "memories" / f"{DEVICE}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["memories"][0]["created"] = time.time() + 3600
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        result = self.report()
        check = self.check(result, "timestamps.future")
        self.assertEqual(check["status"], "WARN")
        self.assertIn("记忆", check["detail"])
        self.assertTrue(result["ok"])       # 未来时间戳只告警，不判定验收失败

    def test_future_event_warns(self):
        path = self.data / "events.jsonl"
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        lines[0]["at"] = time.time() + 7200
        path.write_text("\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
                        encoding="utf-8")
        result = self.report()
        self.assertEqual(self.check(result, "timestamps.future")["status"], "WARN")


class TestOrphans(ReportTestCase):
    def test_orphan_session_warns(self):
        orphan = self.data / DEVICE / ("b" * 24)
        orphan.mkdir()
        (orphan / "000.pcm").write_bytes(b"\x00" * 640)
        result = self.report()
        self.assertEqual(result["summary"]["orphans"], 1)
        self.assertEqual(self.check(result, "sessions.orphans")["status"], "WARN")
        self.assertTrue(result["ok"])

    def test_orphan_deleted_by_cleanup_disappears(self):
        orphan = self.data / DEVICE / ("c" * 24)
        orphan.mkdir()
        (orphan / "000.pcm").write_bytes(b"\x00" * 640)
        self.assertEqual(self.report()["summary"]["orphans"], 1)
        (self.data / DEVICE / f"{SESSION}.wav").unlink()   # 保证 find_orphans 只看目录
        import shutil
        shutil.rmtree(orphan)
        self.assertEqual(self.report()["summary"]["orphans"], 0)


class TestCli(unittest.TestCase):
    def test_missing_data_directory_is_graceful(self):
        import contextlib
        import io
        result = report.build_report(Path(tempfile.mkdtemp()) / "nope")
        self.assertFalse(result["ok"])
        self.assertIn("不存在", result["error"])
        with contextlib.redirect_stdout(io.StringIO()):
            code = report.main(["--data", str(Path(tempfile.mkdtemp()) / "nope")])
        self.assertEqual(code, 1)

    def test_json_output_is_serializable(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name)
        (data / DEVICE).mkdir()
        result = report.build_report(data)
        json.dumps(result, ensure_ascii=False)
        self.assertEqual(result["summary"]["sessions"], 0)


if __name__ == "__main__":
    unittest.main()
