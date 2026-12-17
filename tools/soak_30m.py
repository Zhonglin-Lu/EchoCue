"""回归长跑：单设备 30 分钟、32 KB/s 实时上传，限流与事件接口都开启。

用真实 receiver 进程（不 mock）跑一次接近实机的长会话：

  1. 每 10 秒上传一片（500 帧 = 10 秒音频 = 320 KB），30 分钟共 180 片；
     节奏由单调时钟补齐，平均正好 32 KB/s；
  2. 全程每 1 秒 poll 一次，统计失败与延迟；
  3. finish 后跑 asr_worker stub，把 transcript 写成三句话（其中一句重复两遍），
     按抽取出入库，验证判重、确认、完成各自产生的事件；
  4. 通过 /v1/events 按游标拉取，核对事件条数与记忆变更一致；
  5. 扫描 receiver 日志：无 Traceback、无 ERROR、无 REJECT、无 429、无 5xx；
  6. 最后跑一次 retention.py --dry-run，确认没有误删。

限流使用默认值（slice 2/s 突发 240、finish 1/s 突发 20、poll 2/s 突发 20）：
实测节奏是 slice 0.1/s、poll 1/s，均在额度内，出现 429 即为异常。

用法：
    python3 -m tools.soak_30m                 # 30 分钟
    python3 -m tools.soak_30m --seconds 600   # 快速冒烟
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "cloud"
sys.path.insert(0, str(CLOUD))
sys.path.insert(0, str(ROOT))

import events  # noqa: E402
import extract  # noqa: E402
import receiver as receiver_module  # noqa: E402
import retention  # noqa: E402
import store  # noqa: E402
import tasks  # noqa: E402
from tools.badge_sim import protocol  # noqa: E402
from tools.badge_sim.badge import Badge  # noqa: E402
from tools.fault_injection import Receiver  # noqa: E402

BPS = 32000                          # 16 kHz × 16 bit 单声道
SLICE_SECONDS = 10                   # 每片 10 秒音频
FRAMES_PER_SLICE = protocol.FRAMES_PER_SLICE
TEXTS = ["我周三交初稿",
         "同学们注意一下，期末必考动态规划。",
         "我周三交初稿"]  # 第三句与第一句重复，用于判重


class Poller(threading.Thread):
    def __init__(self, server, device, interval=1.0):
        super().__init__(daemon=True)
        self.badge = Badge(server.host, server.port, server.key, device=device)
        self.interval = interval
        self.stop_event = threading.Event()
        self.total = 0
        self.failures = []
        self.latencies = []

    def run(self):
        while not self.stop_event.is_set():
            self.total += 1
            began = time.monotonic()
            try:
                response = self.badge.poll(timeout=10)
                if response.status != 200:
                    self.failures.append(f"HTTP {response.status} (poll #{self.total})")
            except Exception as error:  # noqa: BLE001 现场记录任何异常
                self.failures.append(f"{type(error).__name__}: {error} (poll #{self.total})")
            self.latencies.append(time.monotonic() - began)
            self.stop_event.wait(self.interval)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=15)


def http_events(port, key, cursor, limit=200):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/events?cursor={cursor}&limit={limit}",
        headers={"X-Device-Key": key})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, None


def run_asr(output):
    return subprocess.run(
        [sys.executable, str(CLOUD / "asr_worker.py"), "--data", str(output),
         "--backend", "stub", "--once"],
        capture_output=True, text=True, cwd=str(ROOT))


def write_transcript(session_dir, device, session_id, lines):
    payload = {"device": device, "session": session_id, "text": "\n".join(lines),
               "segments": [{"start": index * 5.0, "end": index * 5.0 + 4.0, "text": text}
                            for index, text in enumerate(lines)],
               "backend": "stub", "wav": f"{session_id}.wav"}
    path = session_dir / "transcript.json"
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    pending.replace(path)


def check(name, ok, actual):
    return {"name": name, "ok": bool(ok), "actual": actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=1800.0, help="会话时长，默认 1800 秒")
    parser.add_argument("--keep", action="store_true", help="保留临时数据目录")
    args = parser.parse_args()

    seconds = args.seconds
    slices = int(round(seconds / SLICE_SECONDS))
    frames = slices * FRAMES_PER_SLICE
    work = Path(tempfile.mkdtemp(prefix="echocue-soak-"))
    output = work / "data"
    output.mkdir()
    checks, statuses = [], {"slice": {}, "poll": {}, "finish": None}
    server = None
    started = time.monotonic()
    try:
        # 显式锁定共享密钥模式、默认限流、事件接口开启
        server = Receiver(output, env={"ECHOCUE_AUTH_MODE": "shared",
                                       "ECHOCUE_REQUIRE_SIGNATURE": "0"})
        server.start()
        badge = Badge(server.host, server.port, server.key)
        device, session = badge.device, badge.session
        poller = Poller(server, device)
        poller.start()

        upload_started = time.monotonic()
        for seq in range(slices):
            # 直接走底层上传以便记录 429/5xx 而不抛异常中断整轮
            payload = protocol.slice_payload(device, session, seq, FRAMES_PER_SLICE)
            response = badge.client.upload_chunked(badge.slice_path(seq), payload, timeout=30)
            statuses["slice"][response.status] = statuses["slice"].get(response.status, 0) + 1
            # 按单调时钟补齐到第 seq+1 片的发送时刻，保证平均 32 KB/s
            target = upload_started + (seq + 1) * SLICE_SECONDS
            remaining = target - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        upload_elapsed = time.monotonic() - upload_started

        finish = badge.finish(slices, frames)
        statuses["finish"] = finish.status
        poller.stop()
        statuses["poll"] = {"ok": poller.total - len(poller.failures)}
        if poller.failures:
            statuses["poll"]["failed"] = len(poller.failures)

        checks.append(check(f"{slices} 片全部 204",
                            statuses["slice"] == {204: slices}, statuses["slice"]))
        checks.append(check("finish 204", finish.status == 204, finish.status))
        checks.append(check("上传期间 poll 无失败", not poller.failures,
                            f"{poller.total - len(poller.failures)}/{poller.total} 成功"))
        checks.append(check("实际节奏接近 32 KB/s",
                            abs(frames * protocol.FRAME_BYTES / upload_elapsed - BPS) / BPS < 0.02,
                            f"{frames * protocol.FRAME_BYTES / upload_elapsed:.0f} B/s，"
                            f"耗时 {upload_elapsed:.1f}s"))

        asr = run_asr(output)
        checks.append(check("asr stub 退出码 0", asr.returncode == 0,
                            (asr.stderr or asr.stdout or "")[-120:]))
        session_dir = output / device / session
        job = json.loads((session_dir / "job.json").read_text(encoding="utf-8"))
        checks.append(check("job 最终 done", job.get("status") == "done", job.get("status")))

        write_transcript(session_dir, device, session, TEXTS)
        transcript = json.loads((session_dir / "transcript.json").read_text(encoding="utf-8"))
        result = extract.BACKENDS["stub"](transcript)
        added = store.append(output, device, result["items"])
        for intent in result["intents"]:
            tasks.handle_intent(output, device, intent)
        memories = store.load(output, device)["memories"]
        checks.append(check("判重后新增 2 条", len(added) == 2, len(added)))
        checks.append(check("库里 2 条记忆", len(memories) == 2, len(memories)))

        task = next(item for item in memories if item["type"] == "todo")
        store.update_status(output, device, task["id"], "confirmed")
        store.update_status(output, device, task["id"], "done")

        stored = events.load(output)
        kinds = {}
        for event in stored:
            kinds[event["type"]] = kinds.get(event["type"], 0) + 1
        checks.append(check("事件 = 新增 2 + 确认 1 + 完成 1",
                            kinds.get(events.TYPE_ADDED) == 2
                            and kinds.get(events.TYPE_CONFIRMED) == 1
                            and kinds.get(events.TYPE_COMPLETED) == 1 and len(stored) == 4,
                            kinds))

        # 事件接口按游标拉取
        status_all, page = http_events(server.port, server.key, 0)
        checks.append(check("/v1/events 返回 200 且条数一致",
                            status_all == 200 and page is not None
                            and len(page["events"]) == 4 and page["next_cursor"] == 4,
                            f"HTTP {status_all}，{None if page is None else len(page['events'])} 条"))
        status_tail, tail = http_events(server.port, server.key, 3)
        checks.append(check("游标 3 只返回最后 1 条",
                            status_tail == 200 and tail is not None
                            and len(tail["events"]) == 1
                            and tail["events"][0]["event_id"] == stored[-1]["event_id"],
                            None if tail is None else [e["type"] for e in tail["events"]]))

        pcm = list(output.glob("*/*/*.pcm"))
        wav = output / device / f"{session}.wav"
        checks.append(check("PCM 清空", not pcm, len(pcm)))
        checks.append(check("WAV 存在且大小正确",
                            wav.is_file() and wav.stat().st_size == frames * 640 + 44,
                            f"{wav.stat().st_size if wav.is_file() else 0} B"))
        checks.append(check("没有孤儿会话", not receiver_module.find_orphans(output),
                            len(receiver_module.find_orphans(output))))

        log = server.log_text()
        anomalies = [line for line in log.splitlines()
                     if any(mark in line for mark in ("Traceback", "ERROR", "REJECT",
                                                     "HTTP 429", "HTTP 5", "POLICY"))]
        checks.append(check("日志无异常（无 429/5xx/REJECT/Traceback）", not anomalies,
                            anomalies[:3]))

        # retention --dry-run：新数据不应被删
        dry = subprocess.run([sys.executable, str(CLOUD / "retention.py"),
                              "--data", str(output), "--dry-run"],
                             capture_output=True, text=True, cwd=str(ROOT))
        lines = [line for line in dry.stdout.splitlines()
                 if line.startswith(("DATA_USAGE", "RETENTION"))]
        usage = retention.usage(output)
        checks.append(check("retention --dry-run 退出码 0", dry.returncode == 0,
                            (dry.stderr or "")[-120:]))
        checks.append(check("dry-run 不删任何新数据",
                            "wav_deleted=0" in dry.stdout and "transcript_deleted=0" in dry.stdout,
                            lines[-1] if lines else dry.stdout[-120:]))
        expected = frames * 640 + 44
        checks.append(check("磁盘 WAV 字节 = 音频总量",
                            usage["wav_bytes"] == expected,
                            f"{usage['wav_bytes']} / {expected}"))
    finally:
        if server is not None:
            server.stop()

    elapsed = time.monotonic() - started
    print("\n结果表")
    print("=" * 96)
    print(f"{'检查项':<40}{'结果':<6}{'实际'}")
    print("-" * 96)
    failed = 0
    for item in checks:
        failed += 0 if item["ok"] else 1
        print(f"{item['name']:<38}{'PASS' if item['ok'] else 'FAIL':<7}{item['actual']}")
    print("-" * 96)
    print(f"总耗时 {elapsed:.1f}s；音频 {frames * 640 / 1024 / 1024:.1f} MiB "
          f"（{frames / 50 / 60:.0f} 分钟 @ 32 KB/s）；"
          f"slice {statuses['slice']}；poll {statuses['poll']}；finish {statuses['finish']}")
    if args.keep:
        print(f"保留临时目录：{work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
