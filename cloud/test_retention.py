"""保留与清理的单元测试：WAV 释放、失败保留、dry-run、幂等、记忆归档、事件轮转。"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import events
import extract
import retention
import store

DEVICE = "0123456789ab"
SESSION = "a" * 24
OTHER_SESSION = "b" * 24
DAY = retention.DAY_SECONDS


def write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def age(path, days):
    stamp = time.time() - days * DAY
    os.utime(path, (stamp, stamp))


class RetentionCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_session(self, session=SESSION, wav=True, job=None, transcript=False,
                     extracted=False, device=DEVICE):
        session_dir = self.root / device / session
        session_dir.mkdir(parents=True, exist_ok=True)
        if job is not None:
            write_json(session_dir / "job.json", job)
        if transcript:
            write_json(session_dir / "transcript.json",
                       {"device": device, "session": session, "text": "我周三交初稿",
                        "segments": []})
        if extracted:
            write_json(session_dir / "extracted.json", {"at": time.time(), "added": 1})
        wav_path = self.root / device / f"{session}.wav"
        if wav:
            wav_path.write_bytes(b"RIFF" + b"\0" * 64)
        return wav_path, session_dir

    def cleanup(self, **kwargs):
        kwargs.setdefault("config", retention.settings())
        return retention.cleanup(self.root, **kwargs)


class TestWavRetention(RetentionCase):
    def test_success_path_deletes_only_the_extracted_wav(self):
        done_wav, _ = self.make_session(extracted=True, transcript=True)
        kept_wav, _ = self.make_session(session=OTHER_SESSION, transcript=True)
        result = self.cleanup()
        self.assertEqual(result["wav_deleted"], 1)
        self.assertFalse(done_wav.exists())
        self.assertTrue(kept_wav.exists())  # 没有抽取标记且未过期：保留

    def test_failure_within_grace_is_kept(self):
        wav, _ = self.make_session(job={"status": "failed", "last_failed_at": time.time()})
        result = self.cleanup()
        self.assertEqual(result["wav_deleted"], 0)
        self.assertTrue(wav.exists())

    def test_failure_after_grace_is_deleted(self):
        wav, _ = self.make_session(job={"status": "failed",
                                        "last_failed_at": time.time() - 8 * DAY})
        result = self.cleanup()
        self.assertEqual(result["wav_deleted"], 1)
        self.assertFalse(wav.exists())

    def test_old_upload_without_job_is_deleted(self):
        wav, _ = self.make_session()
        age(wav, 8)
        self.assertEqual(self.cleanup()["wav_deleted"], 1)
        self.assertFalse(wav.exists())

    def test_dry_run_reports_but_keeps_files(self):
        wav, _ = self.make_session(extracted=True)
        failed_wav, _ = self.make_session(session=OTHER_SESSION)
        age(failed_wav, 8)
        result = self.cleanup(dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["wav_deleted"], 2)
        self.assertTrue(wav.exists())
        self.assertTrue(failed_wav.exists())

    def test_repeated_cleanup_is_idempotent(self):
        self.make_session(extracted=True)
        first = self.cleanup()
        second = self.cleanup()
        self.assertEqual(first["wav_deleted"], 1)
        self.assertEqual(second["wav_deleted"], 0)
        self.assertEqual(second["transcript_deleted"], 0)


class TestTranscriptRetention(RetentionCase):
    def test_old_transcript_is_deleted_and_recent_kept(self):
        _, old_dir = self.make_session(wav=False, transcript=True)
        _, new_dir = self.make_session(session=OTHER_SESSION, wav=False, transcript=True)
        age(old_dir / "transcript.json", retention.TRANSCRIPT_KEEP_DAYS + 1)
        result = self.cleanup()
        self.assertEqual(result["transcript_deleted"], 1)
        self.assertFalse((old_dir / "transcript.json").exists())
        self.assertTrue((new_dir / "transcript.json").exists())


class TestMemoryArchive(RetentionCase):
    def memory(self, memory_id, status, created):
        return {"id": memory_id, "type": "todo", "content": memory_id,
                "due": None, "due_at": None, "due_version": 0,
                "people": [], "owner": "self",
                "source": {"session": SESSION, "quote": memory_id, "start": 0.0, "end": 1.0},
                "confidence": 0.8, "status": status, "created": created}

    def test_only_old_finished_memories_are_archived(self):
        old = time.time() - (retention.MEMORY_ARCHIVE_DAYS + 1) * DAY
        store.save(self.root, DEVICE, {"device": DEVICE, "memories": [
            self.memory("t_done", "done", old),
            self.memory("t_recent", "done", time.time()),
            self.memory("t_pending", "pending", old),
        ]})
        result = self.cleanup()
        self.assertEqual(result["memory_archived"], 1)
        active = {item["id"] for item in store.load(self.root, DEVICE)["memories"]}
        self.assertEqual(active, {"t_recent", "t_pending"})
        archive = json.loads((self.root / "memories" / "archive" / f"{DEVICE}.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in archive], ["t_done"])
        self.assertEqual(self.cleanup()["memory_archived"], 0)  # 幂等

    def test_archive_can_be_disabled(self):
        old = time.time() - (retention.MEMORY_ARCHIVE_DAYS + 1) * DAY
        store.save(self.root, DEVICE, {"device": DEVICE, "memories": [
            self.memory("t_done", "done", old)]})
        config = dict(retention.settings(), memory_archive_seconds=0)
        self.assertEqual(retention.cleanup(self.root, config=config)["memory_archived"], 0)
        self.assertEqual(len(store.load(self.root, DEVICE)["memories"]), 1)


class TestEventRotation(RetentionCase):
    def seed_events(self, count=20, start=0):
        items = []
        for index in range(start, start + count):
            items.append({"id": f"t_event{index:03d}", "type": "todo",
                          "content": f"任务 {index}", "due": None, "due_at": None,
                          "due_version": 0, "people": [], "owner": "self",
                          "source": {"session": SESSION, "quote": f"任务 {index}",
                                     "start": 0.0, "end": 1.0},
                          "confidence": 0.8, "status": "pending", "created": time.time()})
        store.append(self.root, DEVICE, items)

    def test_rotation_keeps_cursor_advancing(self):
        self.seed_events()
        before = [item["event_id"] for item in events.load(self.root)]
        self.assertEqual(len(before), 20)
        config = dict(retention.settings(), events_max_bytes=500)
        result = retention.cleanup(self.root, config=config)
        self.assertGreater(result["events_rotated"], 0)
        self.assertTrue(events.archive_dir(self.root).is_dir())
        # 归档后读到的仍是同一串事件、同一顺序，游标不用重算
        after = [item["event_id"] for item in events.read(self.root, cursor=0)["events"]]
        self.assertEqual(after, before)
        page = events.read(self.root, cursor=len(before) - 1)
        self.assertEqual([item["event_id"] for item in page["events"]], [before[-1]])
        self.assertEqual(page["next_cursor"], len(before))

    def test_dry_run_does_not_rotate(self):
        self.seed_events()
        config = dict(retention.settings(), events_max_bytes=500)
        result = retention.cleanup(self.root, dry_run=True, config=config)
        self.assertGreater(result["events_rotated"], 0)
        self.assertFalse(events.archive_dir(self.root).exists())
        self.assertEqual(len(events.load(self.root)), 20)

    def test_new_events_after_rotation_still_append(self):
        self.seed_events()
        config = dict(retention.settings(), events_max_bytes=500)
        retention.cleanup(self.root, config=config)
        self.seed_events(count=1, start=100)
        self.assertEqual(len(events.load(self.root)), 21)


class TestExtractRelease(RetentionCase):
    def test_extract_cli_releases_wav_and_writes_marker(self):
        wav, session_dir = self.make_session()
        transcript = {"device": DEVICE, "session": SESSION, "wav": f"{SESSION}.wav",
                      "text": "我周三交初稿",
                      "segments": [{"start": 0.0, "end": 3.0, "text": "我周三交初稿"}]}
        transcript_path = session_dir / "transcript.json"
        write_json(transcript_path, transcript)
        argv = ["extract.py", "--transcript", str(transcript_path),
                "--data", str(self.root), "--backend", "stub"]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            extract.main()
        self.assertFalse(wav.exists())
        marker = json.loads((session_dir / "extracted.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["added"], 1)
        self.assertEqual(marker["backend"], "stub")
        # 再跑一次：判重后不再新增，删除动作幂等
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            extract.main()
        self.assertFalse(wav.exists())


class TestUsage(RetentionCase):
    def test_usage_counts_files_and_bytes(self):
        wav, session_dir = self.make_session(transcript=True)
        write_json(session_dir / "job.json", {"status": "pending"})
        info = retention.usage(self.root)
        self.assertEqual(info["wav_files"], 1)
        self.assertEqual(info["wav_bytes"], wav.stat().st_size)
        self.assertEqual(info["transcript_files"], 1)
        self.assertEqual(info["sessions"], 1)
        self.assertGreaterEqual(info["total_bytes"], info["wav_bytes"])

    def test_log_usage_prints_one_line(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            retention.log_usage(self.root)
        line = stream.getvalue().strip()
        self.assertTrue(line.startswith("DATA_USAGE "))
        self.assertIn("total_bytes=", line)


if __name__ == "__main__":
    unittest.main()
