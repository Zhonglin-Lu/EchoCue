"""备份与恢复的单元测试：快照内容、半行处理、校验、恢复后事件游标连续。"""

import json
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import backup
import events
import store

DEVICE = "0123456789ab"
OTHER = "abcdef012345"
SESSION = "a" * 24
KEY = "a" * 64


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def memory(memory_id, status="pending"):
    return {"id": memory_id, "type": "todo", "content": f"任务 {memory_id}",
            "due": None, "due_at": None, "due_version": 0, "people": [], "owner": "self",
            "source": {"session": SESSION, "quote": "q", "start": 0.0, "end": 1.0},
            "confidence": 0.8, "status": status, "created": time.time()}


class BackupCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "data"
        self.root.mkdir()
        self.snapshot = Path(self.temp.name) / "snapshot"

    def seed(self):
        store.append(self.root, DEVICE, [memory("t_one"), memory("t_two")])
        store.update_status(self.root, DEVICE, "t_one", "confirmed")
        store.append(self.root, OTHER, [memory("t_three")])
        session = self.root / DEVICE / SESSION
        write_json(session / "job.json", {"device": DEVICE, "session": SESSION,
                                          "wav": f"{SESSION}.wav", "status": "done",
                                          "frames": 500, "finished": time.time()})
        write_json(session / "transcript.json", {"device": DEVICE, "session": SESSION,
                                                 "text": "我周三交初稿", "segments": []})
        write_json(session / "extracted.json", {"at": time.time(), "added": 1})
        with wave.open(str(self.root / DEVICE / f"{SESSION}.wav"), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0" * 640)
        (session / "000.pcm").write_bytes(b"\0" * 640)
        (self.root / "receiver.key").write_text(KEY + "\n", encoding="ascii")
        return session


class TestCreate(BackupCase):
    def test_snapshot_excludes_audio_and_key_by_default(self):
        self.seed()
        manifest = backup.create(self.root, self.snapshot)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn(f"memories/{DEVICE}.json", paths)
        self.assertIn("events.jsonl", paths)
        self.assertIn(f"{DEVICE}/{SESSION}/job.json", paths)
        self.assertIn(f"{DEVICE}/{SESSION}/extracted.json", paths)
        self.assertNotIn(f"{DEVICE}/{SESSION}.wav", paths)
        self.assertNotIn("receiver.key", paths)
        self.assertEqual(manifest["counts"]["memories"], 3)
        self.assertEqual(manifest["counts"]["events"], 4)
        self.assertEqual(manifest["counts"]["sessions"], 1)
        self.assertEqual(manifest["counts"]["audio_files"], 0)
        self.assertFalse(manifest["events_truncated_tail"])

    def test_include_audio_copies_wav_and_slices(self):
        self.seed()
        manifest = backup.create(self.root, self.snapshot, include_audio=True)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn(f"{DEVICE}/{SESSION}.wav", paths)
        self.assertIn(f"{DEVICE}/{SESSION}/000.pcm", paths)
        self.assertEqual(manifest["counts"]["audio_files"], 2)

    def test_partial_tail_is_dropped_and_flagged(self):
        self.seed()
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write('{"event_id": "e_broken"')
        manifest = backup.create(self.root, self.snapshot)
        self.assertTrue(manifest["events_truncated_tail"])
        self.assertEqual(manifest["events_total"], len(events.load(self.root)))
        restored = Path(self.temp.name) / "restored"
        backup.restore(self.snapshot, restored)
        self.assertEqual(len(events.load(restored)), manifest["events_total"])

    def test_destination_must_be_empty(self):
        self.seed()
        self.snapshot.mkdir()
        (self.snapshot / "junk").write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            backup.create(self.root, self.snapshot)


class TestRestore(BackupCase):
    def test_roundtrip_restores_memories_jobs_and_cursor(self):
        self.seed()
        manifest = backup.create(self.root, self.snapshot)
        restored = Path(self.temp.name) / "restored"
        info = backup.restore(self.snapshot, restored)
        self.assertTrue(info["matches"])
        self.assertEqual({item["id"] for item in store.load(restored, DEVICE)["memories"]},
                         {"t_one", "t_two"})
        self.assertEqual(store.get(restored, DEVICE, "t_one")["status"], "confirmed")
        self.assertTrue((restored / DEVICE / SESSION / "job.json").is_file())
        # 事件游标连续：总条数、最后一条 id 与快照一致，且能继续按游标推进
        self.assertEqual(len(events.load(restored)), manifest["events_total"])
        page = events.read(restored, cursor=manifest["events_total"] - 1)
        self.assertEqual([item["event_id"] for item in page["events"]],
                         [manifest["last_event_id"]])
        self.assertEqual(page["next_cursor"], manifest["events_total"])

    def test_restore_refuses_non_empty_destination(self):
        self.seed()
        backup.create(self.root, self.snapshot)
        occupied = Path(self.temp.name) / "occupied"
        occupied.mkdir()
        (occupied / "keep.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            backup.restore(self.snapshot, occupied)
        info = backup.restore(self.snapshot, occupied, force=True)
        self.assertTrue(info["matches"])

    def test_tampered_snapshot_fails_verification(self):
        self.seed()
        backup.create(self.root, self.snapshot)
        target = self.snapshot / "events.jsonl"
        target.write_bytes(target.read_bytes() + b"{}\n")
        with self.assertRaises(ValueError):
            backup.verify(self.snapshot)
        with self.assertRaises(ValueError):
            backup.restore(self.snapshot, Path(self.temp.name) / "restored")

    def test_check_reports_parse_failures(self):
        self.seed()
        info = backup.check(self.root)
        self.assertEqual(info["memories"], 3)
        self.assertEqual(info["events"], 4)
        self.assertEqual(info["jobs"], 1)
        self.assertEqual(info["transcripts"], 1)
        self.assertEqual(info["wav_ok"], 1)


if __name__ == "__main__":
    unittest.main()
