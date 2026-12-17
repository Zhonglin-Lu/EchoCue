"""2 小时单设备长跑：32 KB/s 实时、每秒轮询，每 15 分钟采样资源与延迟趋势。

单会话最多 180 片（30 分钟），长跑必须像固件那样轮转会话：默认每 150 片（25 分钟）
换一个会话并立即 finish，2 小时共 5 个会话。目的：看单进程 receiver 在长时间连续上传
下是否随时间退化（RSS 增长、线程/fd 泄漏、poll/上传延迟抬升、磁盘异常），并在跑完后用
report.py 的不变量和 retention --dry-run 收尾。

用法：
    python3 -m tools.soak_trend                    # 2 小时，15 分钟一采样
    python3 -m tools.soak_trend --seconds 300 --sample-seconds 60   # 冒烟
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "cloud"
sys.path.insert(0, str(CLOUD))
sys.path.insert(0, str(ROOT))

import events  # noqa: E402
import extract  # noqa: E402
import retention  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402
from tools.badge_sim import protocol  # noqa: E402
from tools.badge_sim.badge import Badge  # noqa: E402
from tools.capacity_10dev import percentile, proc_snapshot  # noqa: E402
from tools.fault_injection import Receiver  # noqa: E402
from tools import report  # noqa: E402
from tools.soak_30m import TEXTS, http_events, run_asr, write_transcript  # noqa: E402

SLICE_SECONDS = 10
FRAMES_PER_SLICE = protocol.FRAMES_PER_SLICE
POLL_INTERVAL = 1.0


class Tracker:
    """线程安全的滑动窗口：poll 延迟、上传延迟、失败数。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.polls = []        # (at, latency, ok)
        self.slices = []       # (at, latency, status)
        self.reset_at = time.monotonic()

    def add_poll(self, latency, ok):
        with self.lock:
            self.polls.append((time.monotonic(), latency, ok))

    def add_slice(self, latency, status):
        with self.lock:
            self.slices.append((time.monotonic(), latency, status))

    def window(self, since):
        with self.lock:
            polls = [item for item in self.polls if item[0] >= since]
            slices = [item for item in self.slices if item[0] >= since]
        latencies = [item[1] for item in polls]
        return {
            "polls": len(polls),
            "poll_failures": len([item for item in polls if not item[2]]),
            "poll_p95": percentile(latencies, 0.95),
            "poll_max": max(latencies) if latencies else None,
            "slices": len(slices),
            "slice_failures": len([item for item in slices if item[2] != 204]),
            "slice_p95": percentile([item[1] for item in slices], 0.95),
        }

    def total(self):
        with self.lock:
            return len(self.polls), len(self.slices)


class Poller(threading.Thread):
    def __init__(self, server, tracker, device):
        super().__init__(daemon=True)
        self.badge = Badge(server.host, server.port, server.key, device=device)
        self.tracker = tracker
        self.stop_event = threading.Event()

    def run(self):
        while not self.stop_event.is_set():
            began = time.monotonic()
            ok = False
            try:
                ok = self.badge.poll(timeout=10).status == 200
            except Exception:  # noqa: BLE001 失败计数交给 tracker
                ok = False
            self.tracker.add_poll(time.monotonic() - began, ok)
            self.stop_event.wait(POLL_INTERVAL)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=7200.0)
    parser.add_argument("--sample-seconds", type=float, default=900.0)
    parser.add_argument("--session-slices", type=int, default=150,
                        help="每个会话的分片数（≤180），默认 150 即 25 分钟轮转")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    slices = int(round(args.seconds / SLICE_SECONDS))
    frames = slices * FRAMES_PER_SLICE
    work = Path(tempfile.mkdtemp(prefix="echocue-trend-"))
    output = work / "data"
    output.mkdir()
    server = Receiver(output, env={"ECHOCUE_AUTH_MODE": "shared",
                                   "ECHOCUE_REQUIRE_SIGNATURE": "0"})
    server.start()
    tracker = Tracker()
    poller = None
    samples = []
    failures = []
    started = time.monotonic()
    try:
        badge = Badge(server.host, server.port, server.key)
        device, session = badge.device, badge.session
        poller = Poller(server, tracker, device)
        poller.start()
        baseline = proc_snapshot(server.proc.pid)
        next_sample = started + args.sample_seconds
        upload_started = time.monotonic()
        batch = max(1, min(args.session_slices, 180))
        finishes, sessions = [], []
        for seq in range(slices):
            if seq % batch == 0:
                badge.rotate_session()
                sessions.append(badge.session)
            payload = protocol.slice_payload(device, badge.session, seq % batch, FRAMES_PER_SLICE)
            began = time.monotonic()
            try:
                status = badge.client.upload_chunked(
                    badge.slice_path(seq % batch), payload, timeout=30).status
            except Exception as error:  # noqa: BLE001 单次失败记账后继续
                status = f"{type(error).__name__}"
            tracker.add_slice(time.monotonic() - began, status)
            if (seq + 1) % batch == 0 or seq == slices - 1:
                count = (seq % batch) + 1
                finishes.append(badge.finish(count, count * FRAMES_PER_SLICE).status)
            target = upload_started + (seq + 1) * SLICE_SECONDS
            remaining = target - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            now = time.monotonic()
            if now >= next_sample:
                snap = proc_snapshot(server.proc.pid)
                window = tracker.window(next_sample - args.sample_seconds)
                usage = retention.usage(output)
                sample = {"at": round(now - started, 1),
                          "rss_mib": round((snap["rss_kb"] or 0) / 1024, 1),
                          "threads": snap["threads"], "fds": snap["fds"],
                          "disk_mb": round(usage["total_bytes"] / 1024 / 1024, 1),
                          "events": len(events.load(output)),
                          **window}
                samples.append(sample)
                print(f"SAMPLE t={sample['at']:.0f}s rss={sample['rss_mib']}MiB "
                      f"threads={sample['threads']} fds={sample['fds']} "
                      f"poll_p95={(sample['poll_p95'] or 0) * 1000:.1f}ms "
                      f"slice_p95={(sample['slice_p95'] or 0) * 1000:.1f}ms "
                      f"disk={sample['disk_mb']}MB", flush=True)
                next_sample += args.sample_seconds
        upload_elapsed = time.monotonic() - upload_started
        poller.stop()

        asr = run_asr(output)
        for session_id in sessions:
            write_transcript(output / device / session_id, device, session_id, TEXTS)
        added_total = 0
        for session_id in sessions:
            transcript = json.loads(
                (output / device / session_id / "transcript.json").read_text(encoding="utf-8"))
            result = extract.BACKENDS["stub"](transcript)
            added_total += len(store.append(output, device, result["items"]))
            for intent in result["intents"]:
                tasks.handle_intent(output, device, intent)
        memories = store.load(output, device)["memories"]
        task = next(item for item in memories if item["type"] == "todo")
        store.update_status(output, device, task["id"], "confirmed")
        store.update_status(output, device, task["id"], "done")

        status_events, page = http_events(server.port, server.key, 0)
        stored = events.load(output)
        verification = report.build_report(output)

        dry = subprocess.run([sys.executable, str(CLOUD / "retention.py"),
                              "--data", str(output), "--dry-run"],
                             capture_output=True, text=True, cwd=str(ROOT))
        log_text = ""
        try:
            log_text = (work / "receiver.log").read_text(encoding="utf-8")
        except OSError:
            pass
    finally:
        if poller is not None:
            poller.stop()
        server.stop()

    elapsed = time.monotonic() - started
    first = samples[0] if samples else {}
    last = samples[-1] if samples else {}
    expected_wav = sum((min(batch, slices - index * batch) * FRAMES_PER_SLICE * 640 + 44)
                       for index in range(len(sessions)))
    checks = [
        (f"{slices} 片全部 204",
         tracker.window(0)["slice_failures"] == 0 and tracker.window(0)["slices"] == slices,
         tracker.window(0)),
        (f"{len(sessions)} 个会话 finish 全部 204",
         len(finishes) == len(sessions) and set(finishes) == {204}, finishes),
        ("poll 无失败", tracker.window(0)["poll_failures"] == 0,
         f"{tracker.window(0)['polls']} 次"),
        ("无 429 / 5xx", not any(mark in log_text for mark in ("HTTP 429", "HTTP 5")),
         "见日志"),
        ("日志无 Traceback", "Traceback" not in log_text, ""),
        (f"事件 = {added_total} added + 1 confirmed + 1 completed",
         len(stored) == added_total + 2, len(stored)),
        ("/v1/events 可读且条数一致",
         status_events == 200 and page is not None
         and len(page["events"]) == added_total + 2,
         status_events),
        ("WAV 字节 = 会话数 × (批大小 × 500 × 640 + 44)",
         retention.usage(output)["wav_bytes"] == expected_wav,
         f"{retention.usage(output)['wav_bytes']} / {expected_wav}"),
        ("report.py 不变量全过", verification["ok"],
         [check["id"] for check in verification["checks"] if check["status"] == "FAIL"]),
        ("retention --dry-run 不删新数据",
         dry.returncode == 0 and "wav_deleted=0" in dry.stdout,
         dry.stdout.strip().splitlines()[-1] if dry.stdout.strip() else dry.stderr[-80:]),
        ("RSS 无显著增长（末次 ≤ 首次 + 16 MiB）",
         bool(first and last) and last["rss_mib"] <= first["rss_mib"] + 16,
         f"{first.get('rss_mib')} → {last.get('rss_mib')} MiB"),
        ("线程无泄漏（峰值 < 64）",
         max((sample["threads"] or 0) for sample in samples) < 64,
         max((sample["threads"] or 0) for sample in samples)),
        ("fd 无泄漏（峰值 < 256）",
         max((sample["fds"] or 0) for sample in samples) < 256,
         max((sample["fds"] or 0) for sample in samples)),
        ("末段 poll p95 未超首段 3 倍 + 50ms",
         bool(first and last) and last["poll_p95"] <= first["poll_p95"] * 3 + 0.05,
         f"{(first.get('poll_p95') or 0) * 1000:.1f} → {(last.get('poll_p95') or 0) * 1000:.1f} ms"),
    ]

    print("\n趋势（每 %d 秒）" % args.sample_seconds)
    print("=" * 104)
    print(f"{'t(s)':>7}{'RSS MiB':>9}{'线程':>6}{'fd':>5}{'poll p95':>10}{'poll max':>10}"
          f"{'slice p95':>11}{'磁盘 MB':>9}{'事件':>6}{'poll 失败':>9}")
    for sample in samples:
        print(f"{sample['at']:>7.0f}{sample['rss_mib']:>9.1f}{str(sample['threads']):>6}"
              f"{str(sample['fds']):>5}{(sample['poll_p95'] or 0) * 1000:>10.1f}"
              f"{(sample['poll_max'] or 0) * 1000:>10.1f}"
              f"{(sample['slice_p95'] or 0) * 1000:>11.1f}{sample['disk_mb']:>9.1f}"
              f"{sample['events']:>6}{sample['poll_failures']:>9}")

    print("\n检查项")
    print("=" * 104)
    failed = 0
    for name, ok, actual in checks:
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL':<5}{name:<44}{actual}")
    print("-" * 104)
    print(f"总耗时 {elapsed:.1f}s；上传 {upload_elapsed:.1f}s；"
          f"音频 {frames * 640 / 1024 / 1024:.1f} MiB；失败 {failed}")
    print("长时间运行未发现退化。" if failed == 0 else "存在退化或异常，见上表。")

    if args.keep:
        print(f"保留目录：{work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
