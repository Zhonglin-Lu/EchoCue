"""常开轮转链路端到端：同一设备 12 个 5 分钟会话，stub ASR + 规则抽取 + 跨会话判重。

背景：固件常开时每 5 分钟换一个会话，云端会连续看到同一设备的短会话。这个脚本用
真实 receiver / asr_worker 进程跑完整链路：

  1. 按 32 KB/s 的内容量生成 60 分钟音频，拆成 12 个 5 分钟会话（每会话 30 片），
     依次上传并 finish；
  2. 上传期间持续 poll，记录失败次数；
  3. 用 asr_worker stub 把 12 个 job 全部转写为 done；
  4. 按 CLI 同一套函数跑规则抽取入库：其中两个会话含同一句话，验证跨会话只落一条；
  5. 断言 job 全 done、无孤儿、PCM 清空、WAV 12 个、事件数与变更一致、磁盘≈音频总量。

说明：
  * 音频“按 32 KB/s 实时”指内容量（16 kHz 单声道 PCM16）；上传用 --slice-delay 控制
    节奏（默认 0.55 秒/片，约 2 片/秒，低于默认限流 2 片/秒），完整实时上传可用
    --realtime（10 秒/片，约 60 分钟）。
  * 抽取直接调用 extract/stored/tasks 的同一套函数，不走 extract.py 的命令行入口，
    因为该入口成功后会自动删除 WAV（上一批的保留策略），而本脚本要断言 WAV 与磁盘占用。
  * 所有数据在 tempfile.mkdtemp() 下，不读写仓库 data/。

用法：
    python3 -m tools.rotation_e2e [--slice-delay 0.55] [--realtime] [--keep]
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "cloud"
sys.path.insert(0, str(CLOUD))
sys.path.insert(0, str(ROOT))

import events  # noqa: E402
import extract  # noqa: E402
import receiver  # noqa: E402
import retention  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402
from tools.badge_sim import protocol  # noqa: E402
from tools.badge_sim.badge import Badge  # noqa: E402
from tools.fault_injection import Receiver, free_port  # noqa: E402

SESSION_SECONDS = 300          # 5 分钟一个会话
SESSION_COUNT = 12             # 共 60 分钟
FRAMES_PER_SLICE = protocol.FRAMES_PER_SLICE        # 500 帧 = 10 秒
BYTES_PER_SECOND = 32000       # 16 kHz × 16 bit 单声道
FRAMES = protocol.frame_count(SESSION_SECONDS)      # 15000
SLICES = FRAMES // FRAMES_PER_SLICE                 # 30
WAV_BYTES = FRAMES * protocol.FRAME_BYTES + 44      # 一个会话的 WAV 大小

DUPLICATE_TEXT = "同学们注意一下，期末必考动态规划。"


def session_texts():
    """12 个会话的转写内容：0 与 3 重复，其余各一条唯一信息。"""
    texts = {
        0: DUPLICATE_TEXT,
        1: "我有个想法，可以试试用缓存。",
        2: "我答应帮你带书。",
        3: DUPLICATE_TEXT,
    }
    for index in range(4, SESSION_COUNT):
        texts[index] = f"第{index}讲重点是第{index}章考点。"
    return texts


class Poller(threading.Thread):
    """后台上传期间持续轮询，记录失败次数与总次数。"""

    def __init__(self, receiver, device):
        super().__init__(daemon=True)
        self.badge = Badge(receiver.host, receiver.port, receiver.key, device=device)
        self.stop_event = threading.Event()
        self.total = 0
        self.failures = []

    def run(self):
        while not self.stop_event.is_set():
            self.total += 1
            try:
                response = self.badge.poll(timeout=10)
                if response.status != 200:
                    self.failures.append(f"HTTP {response.status} at poll {self.total}")
            except Exception as error:
                self.failures.append(f"{type(error).__name__}: {error} at poll {self.total}")
            self.stop_event.wait(1.0)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=15)


def run_asr(output):
    """用真实的 asr_worker 进程（stub 后端）把 12 个 job 跑成 done。"""
    return subprocess.run(
        [sys.executable, str(CLOUD / "asr_worker.py"), "--data", str(output),
         "--backend", "stub", "--once"],
        capture_output=True, text=True, cwd=str(ROOT))


def write_transcript(session_dir, device, session_id, text):
    payload = {"device": device, "session": session_id, "text": text,
               "segments": [{"start": 0.0, "end": float(SESSION_SECONDS), "text": text}],
               "backend": "stub", "wav": f"{session_id}.wav"}
    path = session_dir / "transcript.json"
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    pending.replace(path)


def extract_session(output, device, session_id):
    """按 extract.py 命令行同一套函数做抽取入库，返回新增条目。"""
    transcript = json.loads(
        (Path(output) / device / session_id / "transcript.json").read_text(encoding="utf-8"))
    result = extract.BACKENDS["stub"](transcript)
    added = store.append(output, device, result["items"])
    for intent in result["intents"]:
        tasks.handle_intent(output, device, intent)
    return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slice-delay", type=float, default=0.55,
                        help="每片之间的间隔秒数，默认 0.55（约 2 片/秒）")
    parser.add_argument("--realtime", action="store_true",
                        help="按 32 KB/s 实时上传（10 秒/片，约 60 分钟）")
    parser.add_argument("--keep", action="store_true", help="保留临时数据目录")
    args = parser.parse_args()
    delay = 10.0 if args.realtime else max(0.0, args.slice_delay)

    work = Path(tempfile.mkdtemp(prefix="echocue-rotation-"))
    output = work / "data"
    output.mkdir()
    checks = []
    sessions = []
    started = time.monotonic()
    receiver_proc = None
    poller = None
    try:
        receiver_proc = Receiver(output)
        receiver_proc.start()
        badge = Badge(receiver_proc.host, receiver_proc.port, receiver_proc.key)
        device = badge.device
        poller = Poller(receiver_proc, device)
        poller.start()

        texts = session_texts()
        for index in range(SESSION_COUNT):
            badge.rotate_session()
            session_id = badge.session
            upload_started = time.monotonic()
            for seq in range(SLICES):
                badge.upload_slice(seq, FRAMES_PER_SLICE)
                if delay:
                    time.sleep(delay)
            finish = badge.finish(SLICES, FRAMES)
            sessions.append({
                "index": index, "session": session_id,
                "finish": finish.status,
                "seconds": round(time.monotonic() - upload_started, 1),
            })

        poller.stop()

        checks.append(_check("12 个 finish 全部 204",
                             all(item["finish"] == 204 for item in sessions),
                             [item["finish"] for item in sessions]))
        checks.append(_check("上传期间 poll 无失败",
                             not poller.failures, poller.failures[:3]))

        asr = run_asr(output)
        checks.append(_check("asr_worker stub 退出码 0", asr.returncode == 0,
                             (asr.stderr or asr.stdout or "")[-160:]))

        job_states, transcripts = [], []
        for item in sessions:
            session_dir = output / device / item["session"]
            job = json.loads((session_dir / "job.json").read_text(encoding="utf-8"))
            item["job"] = job.get("status")
            job_states.append(job.get("status"))
            if (session_dir / "transcript.json").is_file():
                transcripts.append(item["index"])
                write_transcript(session_dir, device, item["session"], texts[item["index"]])
        checks.append(_check("12 个 job 最终 done", job_states == ["done"] * SESSION_COUNT,
                             job_states))
        checks.append(_check("12 个 transcript 存在", len(transcripts) == SESSION_COUNT,
                             len(transcripts)))

        added_total, per_session = 0, []
        for item in sessions:
            added = extract_session(output, device, item["session"])
            item["added"] = len(added)
            per_session.append(len(added))
            added_total += len(added)
        memories = store.load(output, device)["memories"]
        checks.append(_check("抽取新增 11 条（重复句只落一条）",
                             added_total == SESSION_COUNT - 1, added_total))
        checks.append(_check("库里恰好 11 条记忆", len(memories) == SESSION_COUNT - 1,
                             len(memories)))
        duplicates = [memory for memory in memories
                      if memory["content"] == DUPLICATE_TEXT]
        checks.append(_check("重复内容只保留 1 条", len(duplicates) == 1, len(duplicates)))

        # 再跑一次含重复句的会话：判重后不新增、不产生新事件
        events_before = len(events.load(output))
        repeat = extract_session(output, device, sessions[3]["session"])
        events_after = len(events.load(output))
        checks.append(_check("重复会话重跑不新增", repeat == [], len(repeat)))
        checks.append(_check("重复会话重跑不产生新事件", events_after == events_before,
                             f"{events_before}→{events_after}"))

        stored_events = events.load(output)
        added_events = [event for event in stored_events
                        if event["type"] == events.TYPE_ADDED]
        checks.append(_check("事件数与新增记忆数一致",
                             len(added_events) == added_total == len(memories),
                             f"events={len(added_events)} added={added_total} "
                             f"memories={len(memories)}"))
        checks.append(_check("每个事件对应唯一 memory_id",
                             len({event["memory_id"] for event in added_events})
                             == len(added_events), len(added_events)))

        pcm = list(output.glob("*/*/*.pcm"))
        wavs = list(output.glob("*/*.wav"))
        valid_seconds = []
        for wav in wavs:
            with wave.open(str(wav), "rb") as audio:
                valid_seconds.append(round(audio.getnframes() / audio.getframerate(), 3))
        checks.append(_check("PCM 全部清理", not pcm, len(pcm)))
        checks.append(_check("WAV 12 个且时长正确",
                             len(wavs) == SESSION_COUNT
                             and valid_seconds == [float(SESSION_SECONDS)] * SESSION_COUNT,
                             f"{len(wavs)} 个，时长 {sorted(set(valid_seconds))} s"))
        orphan_reports = receiver.find_orphans(output)
        checks.append(_check("没有孤儿会话", not orphan_reports, len(orphan_reports)))

        usage = retention.usage(output)
        expected_wav = WAV_BYTES * SESSION_COUNT
        checks.append(_check("WAV 字节 = 12 × 9.6 MB",
                             usage["wav_bytes"] == expected_wav,
                             f"{usage['wav_bytes']} / {expected_wav}"))
        overhead = usage["total_bytes"] - usage["wav_bytes"]
        checks.append(_check("磁盘总量≈音频总量（非音频 < 1 MB）",
                             overhead < 1024 * 1024, f"overhead={overhead} B"))
        checks.append(_check("data 里 12 个会话目录", usage["sessions"] == SESSION_COUNT,
                             usage["sessions"]))
    finally:
        if poller is not None:
            poller.stop()
        if receiver_proc is not None:
            receiver_proc.stop()

    elapsed = time.monotonic() - started
    print("\n会话明细")
    print("-" * 88)
    print(f"{'会话':<4}{'session':<26}{'上传秒':>8}{'finish':>8}{'job':>7}"
          f"{'抽取新增':>8}")
    for item in sessions:
        print(f"{item['index']:<5}{item['session']:<27}{item.get('seconds', 0):>7}"
              f"{item.get('finish', '-'):>8}{item.get('job', '-'):>7}"
              f"{item.get('added', '-'):>8}")

    print("\n结果表")
    print("=" * 100)
    print(f"{'检查项':<36}{'结果':<6}{'实际'}")
    print("-" * 100)
    failed = 0
    for check in checks:
        if not check["ok"]:
            failed += 1
        print(f"{check['name']:<34}{'PASS' if check['ok'] else 'FAIL':<7}{check['actual']}")
    audio_bytes = protocol.FRAME_BYTES * FRAMES * SESSION_COUNT
    print("-" * 100)
    print(f"总耗时 {elapsed:.1f}s；音频内容 {audio_bytes / 1024 / 1024:.1f} MB"
          f"（{(audio_bytes / BYTES_PER_SECOND) / 60:.0f} 分钟 @ 32 KB/s）；"
          f"poll {poller.total if poller else 0} 次")
    if args.keep:
        print(f"保留临时目录：{work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if failed == 0 else 1


def _check(name, ok, actual):
    return {"name": name, "ok": bool(ok), "actual": actual}


if __name__ == "__main__":
    raise SystemExit(main())
