"""容量测试：10 台设备并发 5 分钟，32 KB/s 实时上传，每 5 秒轮询，限流开启。

每台设备独立线程：每 10 秒上传一片（500 帧 = 10 秒音频 = 320 KB），共 30 片；同时每 5 秒
poll 一次。主线程每 2 秒采样 receiver 的 RSS / 线程数 / fd 数 / CPU 时间，记录峰值。

结论里的「能支撑多少台」是本脚本按实测 CPU 占比外推的，负载模型必须在报告里写清：
  * 每台设备 32 KB/s 匀速（内容实时），每 10 秒一片、每 5 秒一次 poll；
  * 单进程 ThreadingHTTPServer，每个进行中的请求占一个线程；
  * 不跑 ASR / 抽取（这两者是独立进程，需单独算）。

用法：
    python3 -m tools.capacity_10dev [--devices 10] [--seconds 300] [--keep] [--json out.json]
"""

import argparse
import json
import shutil
import statistics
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

import retention  # noqa: E402
from tools.badge_sim import protocol  # noqa: E402
from tools.badge_sim.badge import Badge  # noqa: E402
from tools.fault_injection import Receiver  # noqa: E402

SLICE_SECONDS = 10
FRAMES_PER_SLICE = protocol.FRAMES_PER_SLICE
BPS = 32000
POLL_INTERVAL = 5.0
SAMPLE_INTERVAL = 2.0


def proc_snapshot(pid):
    snap = {"rss_kb": None, "threads": None, "fds": None, "cpu_s": None}
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                snap["rss_kb"] = int(line.split()[1])
            elif line.startswith("Threads:"):
                snap["threads"] = int(line.split()[1])
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        snap["cpu_s"] = (int(stat[11]) + int(stat[12])) / os_clock_ticks()
        snap["fds"] = len(list(Path(f"/proc/{pid}/fd").iterdir()))
    except (OSError, IndexError, ValueError):
        pass
    return snap


def os_clock_ticks():
    import os
    return os.sysconf("SC_CLK_TCK")


class Sampler(threading.Thread):
    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid = pid
        self.stop_event = threading.Event()
        self.samples = []

    def run(self):
        while not self.stop_event.is_set():
            snap = proc_snapshot(self.pid)
            snap["at"] = time.monotonic()
            self.samples.append(snap)
            self.stop_event.wait(SAMPLE_INTERVAL)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=10)

    def peak(self, key):
        values = [sample[key] for sample in self.samples if sample.get(key) is not None]
        return max(values) if values else None


class Device(threading.Thread):
    def __init__(self, server, seconds):
        super().__init__(daemon=True)
        self.badge = Badge(server.host, server.port, server.key)
        self.seconds = seconds
        self.slices = int(round(seconds / SLICE_SECONDS))
        self.upload_started = None
        self.upload_elapsed = None
        self.finish_elapsed = None
        self.finish_status = None
        self.poll_latencies = []
        self.poll_failures = []
        self.slice_statuses = {}
        self.error = None
        self.stop_poll = threading.Event()
        self.poller = None

    def poll_loop(self):
        while not self.stop_poll.is_set():
            began = time.monotonic()
            try:
                response = self.badge.poll(timeout=10)
                if response.status != 200:
                    self.poll_failures.append(f"HTTP {response.status}")
            except Exception as error:  # noqa: BLE001 记录任何异常
                self.poll_failures.append(f"{type(error).__name__}: {error}")
            self.poll_latencies.append(time.monotonic() - began)
            self.stop_poll.wait(POLL_INTERVAL)

    def run(self):
        try:
            self.poller = threading.Thread(target=self.poll_loop, daemon=True)
            self.poller.start()
            device, session = self.badge.device, self.badge.session
            self.upload_started = time.monotonic()
            for seq in range(self.slices):
                payload = protocol.slice_payload(device, session, seq, FRAMES_PER_SLICE)
                response = self.badge.client.upload_chunked(
                    self.badge.slice_path(seq), payload, timeout=30)
                self.slice_statuses[response.status] = \
                    self.slice_statuses.get(response.status, 0) + 1
                target = self.upload_started + (seq + 1) * SLICE_SECONDS
                remaining = target - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
            self.upload_elapsed = time.monotonic() - self.upload_started
            began = time.monotonic()
            self.finish_status = self.badge.finish(self.slices, self.slices * FRAMES_PER_SLICE).status
            self.finish_elapsed = time.monotonic() - began
        except Exception as error:  # noqa: BLE001 单台失败不影响其它设备
            self.error = f"{type(error).__name__}: {error}"
        finally:
            self.stop_poll.set()
            if self.poller is not None:
                self.poller.join(timeout=10)


def percentile(values, ratio):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1))))
    return ordered[index]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--devices", type=int, default=10)
    parser.add_argument("--seconds", type=float, default=300.0)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--json", default=None)
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="echocue-capacity-"))
    output = work / "data"
    output.mkdir()
    server = Receiver(output, env={"ECHOCUE_AUTH_MODE": "shared",
                                   "ECHOCUE_REQUIRE_SIGNATURE": "0"})
    server.start()
    sampler = Sampler(server.proc.pid)
    sampler.start()
    started = time.monotonic()
    try:
        devices = [Device(server, args.seconds) for _ in range(args.devices)]
        for device in devices:
            device.start()
        for device in devices:
            device.join(timeout=args.seconds + 300)
    finally:
        sampler.stop()
        elapsed = time.monotonic() - started
        cpu_before = sampler.samples[0]["cpu_s"] if sampler.samples else None
        cpu_after = sampler.samples[-1]["cpu_s"] if sampler.samples else None
        server.stop()

    uploads = [d.upload_elapsed for d in devices if d.upload_elapsed]
    finishes = [d.finish_elapsed for d in devices if d.finish_elapsed]
    poll_latencies = [value for d in devices for value in d.poll_latencies]
    poll_failures = [f"{index}: {failure}" for index, d in enumerate(devices)
                     for failure in d.poll_failures]
    statuses = {}
    for device in devices:
        for status, count in device.slice_statuses.items():
            statuses[status] = statuses.get(status, 0) + count
    finish_statuses = {}
    for device in devices:
        key = device.finish_status
        finish_statuses[key] = finish_statuses.get(key, 0) + 1
    errors = [f"{index}: {d.error}" for index, d in enumerate(devices) if d.error]

    peak_rss = sampler.peak("rss_kb")
    peak_threads = sampler.peak("threads")
    peak_fds = sampler.peak("fds")
    idle_fds = sampler.samples[0]["fds"] if sampler.samples else 0
    idle_threads = sampler.samples[0]["threads"] if sampler.samples else 0
    cpu_used = (cpu_after - cpu_before) if cpu_before is not None and cpu_after is not None else None
    cpu_fraction = (cpu_used / elapsed) if cpu_used else None
    per_device = (cpu_fraction / args.devices) if cpu_fraction else None
    # 按 80% 单核占用留余量外推；这是本负载模型下的线性外推，不是通用结论。
    cpu_capacity = int(0.8 / per_device) if per_device and per_device > 0 else None
    # 每个并发上传/轮询占一个连接（约 2 个 fd），fd 上限通常比 CPU 更早成为瓶颈。
    fd_per_device = ((peak_fds or idle_fds) - idle_fds) / args.devices if peak_fds else None
    import resource
    fd_limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    fd_capacity = int((fd_limit * 0.8 - idle_fds) / fd_per_device) if fd_per_device else None
    capacity = min([value for value in (cpu_capacity, fd_capacity) if value]) if (
        cpu_capacity or fd_capacity) else None

    usage = retention.usage(output)
    frames = int(round(args.seconds / SLICE_SECONDS)) * FRAMES_PER_SLICE
    expected_wav = args.devices * (frames * protocol.FRAME_BYTES + 44)
    checks = [
        ("全部设备上传完成", not errors and len(uploads) == args.devices, f"{len(uploads)}/{args.devices}"),
        (f"每台上传耗时≈{args.seconds:.0f}s",
         all(abs(value - args.seconds) < 15 for value in uploads),
         f"{min(uploads):.1f}–{max(uploads):.1f}s" if uploads else "-"),
        ("全部 finish 204", finish_statuses == {204: args.devices}, finish_statuses),
        ("无 429 / 5xx", set(statuses) == {204}, statuses),
        ("poll 无失败", not poll_failures, f"{len(poll_latencies)} 次，失败 {len(poll_failures)}"),
        ("WAV 字节 = 设备数 × 时长 × 32KB/s", usage["wav_bytes"] == expected_wav,
         f"{usage['wav_bytes']} / {expected_wav}"),
        ("receiver 日志无 5xx/429/Traceback",
         not any(mark in server.log_text() for mark in ("HTTP 429", "HTTP 5", "Traceback")),
         "见日志"),
    ]

    print("\n每台设备")
    print("=" * 96)
    print(f"{'#':<4}{'设备':<14}{'上传秒':>8}{'finish ms':>11}{'poll 次数':>9}"
          f"{'p95 ms':>9}{'max ms':>9}{'poll 失败':>9}")
    for index, device in enumerate(devices):
        latencies = device.poll_latencies
        print(f"{index:<4}{device.badge.device:<14}{(device.upload_elapsed or 0):>8.1f}"
              f"{(device.finish_elapsed or 0) * 1000:>11.1f}{len(latencies):>9}"
              f"{(percentile(latencies, 0.95) or 0) * 1000:>9.1f}"
              f"{(max(latencies) if latencies else 0) * 1000:>9.1f}"
              f"{len(device.poll_failures):>9}")

    print("\n资源与状态")
    print("=" * 96)
    print(f"总耗时 {elapsed:.1f}s；slice 状态 {statuses}；finish 状态 {finish_statuses}；错误 {errors or '无'}")
    print(f"poll 总数 {len(poll_latencies)}，失败 {len(poll_failures)}；"
          f"p50 {percentile(poll_latencies, 0.5) * 1000:.1f} ms，"
          f"p95 {percentile(poll_latencies, 0.95) * 1000:.1f} ms，"
          f"max {max(poll_latencies) * 1000:.1f} ms")
    print(f"峰值：RSS {peak_rss / 1024:.1f} MiB，线程 {peak_threads}，fd {peak_fds}"
          f"（空载 fd {idle_fds}、线程 {idle_threads}）")
    print(f"receiver CPU：{cpu_used:.2f} s / {elapsed:.1f} s"
          f"（{cpu_fraction * 100:.1f}% 单核；每台约 {per_device * 100:.2f}%）")
    print(f"磁盘：{usage['total_bytes']} B（WAV {usage['wav_bytes']} B / {usage['wav_files']} 个）")

    print("\n检查项")
    print("=" * 96)
    failed = 0
    for name, ok, actual in checks:
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL':<5}{name:<36}{actual}")

    if capacity:
        conclusion = (
            f"本模型（每台 32 KB/s 匀速、10 秒一片、5 秒一次 poll、限流开启）下，"
            f"{args.devices} 台并发占 {cpu_fraction * 100:.1f}% 单核、RSS {peak_rss / 1024:.0f} MiB、"
            f"线程 {peak_threads}、fd {peak_fds}；"
            f"按 CPU 80% 水位外推约 {cpu_capacity} 台，按 fd 上限（{fd_limit}）外推约 {fd_capacity} 台，"
            f"两者取小：**约 {capacity} 台**。")
    else:
        conclusion = "CPU 采样不足，无法外推容量。"
    print("\n结论")
    print("=" * 96)
    print(conclusion)
    print(f"适用边界：单进程 ThreadingHTTPServer、每连接一线程；不含 ASR/抽取（独立进程）、"
          f"不含 TLS 与逐设备签名；轮询可能阻塞到 1 秒（receiver 的 poll 等待逻辑），"
          f"超过 ~50 台建议改为多进程/多实例并重新测量，不能把线性外推当保证值。")

    if args.keep:
        print(f"保留目录：{work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    result = {"devices": args.devices, "seconds": args.seconds, "elapsed": elapsed,
              "slice_status": statuses, "finish_status": finish_statuses,
              "poll": {"count": len(poll_latencies), "failures": len(poll_failures),
                       "p95_ms": percentile(poll_latencies, 0.95) * 1000,
                       "max_ms": max(poll_latencies) * 1000},
              "peak": {"rss_mib": peak_rss / 1024, "threads": peak_threads, "fds": peak_fds},
              "cpu": {"seconds": cpu_used, "fraction": cpu_fraction, "per_device": per_device},
              "capacity_estimate": capacity, "wav_bytes": usage["wav_bytes"],
              "checks": [{"name": name, "ok": ok, "actual": actual} for name, ok, actual in checks]}
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
