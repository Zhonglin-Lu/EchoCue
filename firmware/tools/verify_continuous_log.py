#!/usr/bin/env python3
"""EchoCue 串口日志验收：record 1800 / cont 1 / 上行余量 / 内存。

用法（Windows 用 python 或 py 均可）：
  python firmware/tools/verify_continuous_log.py <日志文件>
  python firmware/tools/verify_continuous_log.py <日志文件> --scenario record
  python firmware/tools/verify_continuous_log.py <日志文件> --scenario cont \
      --largest-min-bytes 20480 --slice-max-ms 5000 --rotation-tolerance-ms 30000

退出码：
  0 = 全部 PASS（允许 WARN）
  1 = 至少一项 FAIL
  2 = 无 FAIL，但有 BLOCKED（日志缺少必要证据，无法判定）

约定：
  * 一个日志文件只放一个场景；混跑会把 “只有一个 SESSION_START” 判失败。
  * 时间戳取 ESP-IDF 的 I (毫秒) 格式；没有时间戳时轮转间隔判 BLOCKED。
  * 当前固件在每片成功后打印 SLICE_DONE slice=<n> frames=<n> ms=<n>。
"""
import argparse
import math
import re
import statistics
import sys
from pathlib import Path

PASS, FAIL, WARN, BLOCKED = "PASS", "FAIL", "WARN", "BLOCKED"

ANSI = re.compile(r"\x1b\[[0-9;]*m")
LOG_RE = re.compile(r"^\s*[IWE]\s*\((\d+)\)\s+([^:\s]+):\s*(.*)$")
FIELD_RE = re.compile(r"(\w+)=([^\s]+)")
SLICE_RE = re.compile(r"\bSLICE_DONE\b.*\bms=(\d+)")


class Entry:
    def __init__(self, ts, tag, msg, raw):
        self.ts = ts
        self.tag = tag
        self.msg = msg
        self.raw = raw
        self.fields = dict(FIELD_RE.findall(msg))


class Report:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail):
        self.checks.append((name, status, detail))

    def counts(self):
        out = {PASS: 0, FAIL: 0, WARN: 0, BLOCKED: 0}
        for _, status, _ in self.checks:
            out[status] = out.get(status, 0) + 1
        return out

    def exit_code(self):
        c = self.counts()
        if c[FAIL]:
            return 1
        if c[BLOCKED]:
            return 2
        return 0


def parse_log(text):
    entries = []
    for raw in text.splitlines():
        line = ANSI.sub("", raw)
        m = LOG_RE.match(line)
        if m:
            entries.append(Entry(int(m.group(1)), m.group(2), m.group(3), line))
        elif line.strip():
            # 保留无时间戳的行，仅用于 FAIL 关键字扫描与提示。
            entries.append(Entry(None, "", line.strip(), line))
    return entries


def check_memory(entries, threshold):
    first = next((e for e in entries if e.msg.startswith("START ")), None)
    if not first:
        return [( "内存: 首次 START 的 heap/largest", BLOCKED,
                  "日志里没有 START 行，无法读取 heap/largest" )]
    heap = first.fields.get("heap")
    largest = first.fields.get("largest")
    if heap is None or largest is None:
        return [("内存: 首次 START 的 heap/largest", BLOCKED,
                 f"START 行缺少字段（heap={heap}, largest={largest}）")]
    heap_i, largest_i = int(heap), int(largest)
    detail = f"heap={heap_i} B, largest={largest_i} B（阈值 largest ≥ {threshold} B）"
    status = PASS if largest_i >= threshold else FAIL
    if status == FAIL:
        detail += "；最大连续块不足，先降 RING_FRAMES 或查内存碎片"
    return [("内存: 首次 START 的 heap/largest", status, detail)]


def check_slice_margin(entries, max_ms):
    values = []
    for e in entries:
        if "SLICE_DONE" not in e.msg:
            continue
        m = SLICE_RE.search(e.msg)
        if m:
            values.append(int(m.group(1)))
    if not values:
        return [("上行余量: SLICE_DONE 中位数/p95", BLOCKED,
                 "日志中没有 SLICE_DONE ms=，无法判定；确认固件已包含该行日志")]
    ordered = sorted(values)
    median = statistics.median(ordered)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    p95 = ordered[rank - 1]
    peak = ordered[-1]
    detail = (f"n={len(values)}, median={median:.0f} ms, p95={p95} ms, "
              f"max={peak} ms（阈值 p95 ≤ {max_ms} ms，10 s 片）")
    status = PASS if p95 <= max_ms else FAIL
    if status == FAIL:
        detail += "；余量不足：单片上传接近/超过半个片长，链路没有追赶空间"
    elif peak > max_ms:
        return [("上行余量: SLICE_DONE 中位数/p95", WARN,
                 detail + "；但存在个别超阈值片，注意抖动")]
    return [("上行余量: SLICE_DONE 中位数/p95", status, detail)]


def check_zero_frame_slices(entries):
    slices = [e for e in entries if e.msg.startswith("SLICE_DONE ")]
    if not slices:
        return [("片记录: 无 0 帧分片", BLOCKED, "日志中没有 SLICE_DONE，无法核对")]
    zero = [e for e in slices if e.fields.get("frames") == "0"]
    if zero:
        return [("片记录: 无 0 帧分片", FAIL,
                 f"出现 {len(zero)} 条 frames=0（例如 {zero[0].msg[:70]}），服务器会拒收")]
    return [("片记录: 无 0 帧分片", PASS, f"{len(slices)} 条 SLICE_DONE，均至少 1 帧")]


def check_record(entries):
    checks = []
    starts = [e for e in entries if e.msg.startswith("SESSION_START ")]
    rotations = [e for e in entries if e.msg.startswith("SESSION_ROTATE ")]

    if not starts:
        return [("record 1800: 会话", BLOCKED,
                 "日志中没有 SESSION_START（旧固件或未跑 record）")]

    if len(starts) != 1:
        checks.append(("record 1800: 单会话", FAIL,
                       f"出现 {len(starts)} 个 SESSION_START，应恰好 1 个"))
    else:
        checks.append(("record 1800: 单会话", PASS, "恰好 1 个 SESSION_START"))

    start = starts[-1]
    continuous = start.fields.get("continuous")
    seconds = start.fields.get("seconds")
    if continuous == "0" and seconds == "1800":
        checks.append(("record 1800: 启动参数", PASS, "continuous=0, seconds=1800"))
    else:
        checks.append(("record 1800: 启动参数", FAIL,
                       f"continuous={continuous}, seconds={seconds}，应为 0/1800"))

    if rotations:
        ids = ", ".join(e.fields.get("reason", "?") for e in rotations)
        checks.append(("record 1800: 全程无轮转", FAIL,
                       f"出现 {len(rotations)} 次 SESSION_ROTATE（{ids}）"))
    else:
        checks.append(("record 1800: 全程无轮转", PASS, "没有 SESSION_ROTATE"))

    idx = entries.index(start)
    ends = [e for e in entries[idx + 1:]
            if e.msg.startswith("SAVED ") or e.msg.startswith("FAIL ")]
    if not ends:
        checks.append(("record 1800: 结束状态", BLOCKED, "SESSION_START 之后没有 SAVED/FAIL"))
        return checks

    last = ends[-1]
    if not last.msg.startswith("SAVED "):
        checks.append(("record 1800: 结束状态", FAIL, "最后状态是 FAIL"))
        return checks
    checks.append(("record 1800: 结束状态", PASS, "最后状态是 SAVED"))

    frames = last.fields.get("frames")
    slices = last.fields.get("slices")
    error = last.fields.get("error")
    ok = frames == "90000" and slices == "180" and error == "none"
    checks.append(("record 1800: frames/slices/error", PASS if ok else FAIL,
                   f"frames={frames}, slices={slices}, error={error}"
                   + ("" if ok else "（应为 90000/180/none）")))

    logged = [e for e in entries if e.msg.startswith("SLICE_DONE ")]
    if not logged:
        checks.append(("record 1800: 片记录数 = finish count", BLOCKED,
                       "日志中没有 SLICE_DONE，无法核对片数"))
    elif slices is not None and slices.isdigit():
        same = len(logged) == int(slices)
        checks.append(("record 1800: 片记录数 = finish count", PASS if same else FAIL,
                       f"SLICE_DONE {len(logged)} 条，finish slices={slices}"))
    return checks


def check_cont(entries, tolerance_ms):
    checks = []
    starts = [e for e in entries
              if e.msg.startswith("SESSION_START ") and e.fields.get("continuous") == "1"]
    if not starts:
        return [("cont 1: 会话", BLOCKED, "日志中没有 continuous=1 的 SESSION_START")]

    idx = entries.index(starts[-1])
    start = starts[-1]
    after = entries[idx:]
    rotations = [e for e in after
                 if e.msg.startswith("SESSION_ROTATE ") and e.fields.get("reason") == "boundary"]
    if not rotations:
        checks.append(("cont 1: 5 分钟轮转", FAIL,
                       "没有 SESSION_ROTATE reason=boundary"))
    else:
        checks.append(("cont 1: 5 分钟轮转", PASS,
                       f"出现 {len(rotations)} 次 boundary 轮转"))

    if not rotations:
        pass
    elif start.ts is None or any(r.ts is None for r in rotations):
        checks.append(("cont 1: 轮转间隔", BLOCKED, "缺少 ESP-IDF 时间戳，无法核对间隔"))
    else:
        prev = start.ts
        bad = []
        intervals = []
        for r in rotations:
            delta = r.ts - prev
            intervals.append(delta)
            if abs(delta - 300000) > tolerance_ms:
                bad.append(f"{delta / 1000:.1f}s")
            prev = r.ts
        shown = ", ".join(f"{d / 1000:.1f}s" for d in intervals)
        if bad:
            checks.append(("cont 1: 轮转间隔", FAIL,
                           f"间隔 {shown}；偏离 300s 超过 {tolerance_ms / 1000:.0f}s：{', '.join(bad)}"))
        else:
            checks.append(("cont 1: 轮转间隔", PASS,
                           f"间隔 {shown}（容差 ±{tolerance_ms / 1000:.0f}s）"))

    fails = [e for e in after
             if e.msg.startswith("FAIL ") or "UPLOAD_FAIL" in e.msg or "FINISH_FAIL" in e.msg]
    if fails:
        checks.append(("cont 1: 全程无 FAIL", FAIL,
                       f"命中 {len(fails)} 行，例如：{fails[0].msg[:80]}"))
    else:
        checks.append(("cont 1: 全程无 FAIL", PASS, "未出现 FAIL/UPLOAD_FAIL/FINISH_FAIL"))

    ring_entries = [e for e in entries if "ring_overwrites=" in e.msg]
    if not ring_entries:
        checks.append(("cont 1: ring_overwrites 可见", FAIL,
                       "所有状态行都没有 ring_overwrites 字段"))
    else:
        last_ring = ring_entries[-1].fields.get("ring_overwrites")
        aborts = ring_entries[-1].fields.get("session_aborts")
        status = PASS
        detail = f"最后一次 ring_overwrites={last_ring}, session_aborts={aborts}"
        if aborts is not None and aborts != "0":
            status = WARN
            detail += "；有会话被放弃，采集未停但该段无 WAV"
        checks.append(("cont 1: ring_overwrites 可见", status, detail))

    polls = [e for e in after if e.msg.startswith("POLL_OK ")]
    skips = [e for e in after if "POLL_SKIP recording in progress" in e.msg]
    if skips:
        checks.append(("cont 1: 录音期间持续轮询", FAIL,
                       f"仍出现 {len(skips)} 次 POLL_SKIP recording in progress"))
    elif not polls:
        checks.append(("cont 1: 录音期间持续轮询", FAIL, "录音会话内没有 POLL_OK"))
    else:
        marked = [e for e in polls if e.fields.get("recording") == "1"]
        if not marked:
            checks.append(("cont 1: 录音期间持续轮询", FAIL,
                           f"{len(polls)} 次 POLL_OK 均未标记 recording=1"))
        else:
            stamps = [e.ts for e in marked if e.ts is not None]
            if len(stamps) < 3:
                checks.append(("cont 1: 录音期间持续轮询", BLOCKED,
                               f"POLL_OK 样本不足（{len(stamps)} 次），无法核对 5 s 间隔"))
            else:
                gaps = [b - a for a, b in zip(stamps, stamps[1:])]
                med = statistics.median(gaps)
                detail = (f"n={len(stamps)}, median={med / 1000:.1f}s, "
                          f"max={max(gaps) / 1000:.1f}s")
                if 3000 <= med <= 8000:
                    checks.append(("cont 1: 录音期间持续轮询", PASS, detail))
                else:
                    checks.append(("cont 1: 录音期间持续轮询", FAIL,
                                   detail + "；中位间隔偏离 5 s"))

    new_reminders = [e for e in after if e.msg.startswith("REMINDER_NEW ")]
    shown = [e for e in after if e.msg.startswith("REMINDER_RING ") or
             e.msg.startswith("REMINDER_DEFERRED ")]
    if new_reminders and not shown:
        checks.append(("cont 1: 提醒在录音中可见", FAIL,
                       f"{len(new_reminders)} 条 REMINDER_NEW 没有对应的 RING/DEFERRED"))
    elif shown:
        deferred = [e for e in shown if e.msg.startswith("REMINDER_DEFERRED ")]
        ring_rec = [e for e in shown if e.msg.startswith("REMINDER_RING ") and
                    e.fields.get("recording") == "1"]
        checks.append(("cont 1: 提醒在录音中可见", PASS,
                       f"{len(shown)} 条提醒事件（RING recording=1: {len(ring_rec)}，"
                       f"延后响铃: {len(deferred)}）"))
    else:
        checks.append(("cont 1: 提醒在录音中可见", BLOCKED,
                       "日志窗口内没有到点提醒，无法验证（需注入或等到点）"))
    return checks


def main():
    parser = argparse.ArgumentParser(description="EchoCue 连续录音串口日志验收")
    parser.add_argument("log", help="串口日志文件")
    parser.add_argument("--scenario", choices=["auto", "record", "cont"], default="auto")
    parser.add_argument("--largest-min-bytes", type=int, default=20 * 1024,
                        help="首次 START 的 largest 下限，默认 20480 B")
    parser.add_argument("--slice-max-ms", type=int, default=5000,
                        help="SLICE_DONE p95 上限，默认 5000 ms")
    parser.add_argument("--rotation-tolerance-ms", type=int, default=30000,
                        help="轮转间隔相对 300000 ms 的容差，默认 30000 ms")
    args = parser.parse_args()

    path = Path(args.log)
    if not path.is_file():
        print(f"找不到日志文件: {path}")
        return 2
    entries = parse_log(path.read_text(encoding="utf-8", errors="replace"))

    print(f"日志: {path}")
    print(f"行数: {len(entries)}    场景: {args.scenario}")

    report = Report()
    for name, status, detail in check_memory(entries, args.largest_min_bytes):
        report.add(name, status, detail)
    for name, status, detail in check_slice_margin(entries, args.slice_max_ms):
        report.add(name, status, detail)
    for name, status, detail in check_zero_frame_slices(entries):
        report.add(name, status, detail)

    has_record = any(e.msg.startswith("SESSION_START ") and e.fields.get("continuous") == "0"
                     for e in entries)
    has_cont = any(e.msg.startswith("SESSION_START ") and e.fields.get("continuous") == "1"
                   for e in entries)

    run_record = args.scenario == "record" or (args.scenario == "auto" and has_record)
    run_cont = args.scenario == "cont" or (args.scenario == "auto" and has_cont)

    if not run_record and not run_cont:
        report.add("场景识别", BLOCKED,
                   "日志中没有 SESSION_START；旧固件无法判定，或日志不是本固件产生")
    if run_record:
        for name, status, detail in check_record(entries):
            report.add(name, status, detail)
    if run_cont:
        for name, status, detail in check_cont(entries, args.rotation_tolerance_ms):
            report.add(name, status, detail)

    print()
    width = max(len(name) for name, _, _ in report.checks) if report.checks else 0
    for name, status, detail in report.checks:
        print(f"[{status:<7}] {name:<{width}}  {detail}")

    counts = report.counts()
    print()
    print(f"汇总: PASS={counts[PASS]} FAIL={counts[FAIL]} "
          f"WARN={counts[WARN]} BLOCKED={counts[BLOCKED]}")
    code = report.exit_code()
    print({0: "结论: 通过", 1: "结论: 失败", 2: "结论: 无法判定（缺证据）"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
