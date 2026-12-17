"""真机跑完后的验收入口：读数据目录，出一份人看得懂的摘要 + 不变量检查。

用法：
    python3 tools/report.py --data data
    python3 tools/report.py --data data --device 0123456789ab --since-hours 24
    python3 tools/report.py --data data --json > report.json

输出分两段：
  1. 摘要：设备、会话与每段 WAV 时长、job 状态分布、transcript 数、记忆按类型统计、
     事件条数、孤儿会话、临时文件、磁盘占用；
  2. 检查项：逐项 PASS / FAIL / WARN。退出码 0 = 没有 FAIL，1 = 有 FAIL。

检查项只读，不修改任何文件；跨设备汇总时按设备分别读取 memories/<device>.json。
"""

import argparse
import json
import sys
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cloud"))

import events  # noqa: E402
import receiver  # noqa: E402
import retention  # noqa: E402
import store  # noqa: E402

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
JOB_STATES = ("pending", "done", "failed")
MEMORY_TYPES = ("todo", "key_point", "idea", "commitment")
# 设备帧是 20 ms（50 帧/秒），每帧 640 字节 PCM16 = 320 个采样；WAV 按 16 kHz 落盘。
SAMPLES_PER_FRAME = receiver.FRAME_BYTES // 2
FUTURE_TOLERANCE = 300.0     # 允许的时钟抖动；超过即视为未来时间戳
TEMP_SUFFIXES = (".tmp", ".part")
MAX_SESSIONS_JSON = 500


def item(ident, status, detail):
    return {"id": ident, "status": status, "detail": detail}


def wav_seconds(path):
    try:
        with wave.open(str(path), "rb") as audio:
            return round(audio.getnframes() / audio.getframerate(), 3), audio.getnframes()
    except (OSError, wave.Error, EOFError):
        return None, None


def newest_mtime(paths, fallback):
    times = []
    for path in paths:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(times) if times else fallback


def collect(data, device_filter=None, since_hours=None, now=None):
    """扫一遍 data，返回 (sessions, devices, events_list, orphans)。"""
    now = time.time() if now is None else now
    cutoff = None if since_hours is None else now - since_hours * 3600
    sessions = []
    devices = set()
    for device_dir in sorted(Path(data).glob("*")):
        if not device_dir.is_dir() or not receiver.DEVICE_DIR.fullmatch(device_dir.name):
            continue
        device = device_dir.name
        if device_filter and device != device_filter:
            continue
        for session_dir in sorted(device_dir.iterdir()):
            if not session_dir.is_dir() or not receiver.SESSION_DIR.fullmatch(session_dir.name):
                continue
            session = session_dir.name
            wav = device_dir / f"{session}.wav"
            job_path = session_dir / receiver.JOB_NAME
            transcript = session_dir / "transcript.json"
            files = [item for item in session_dir.rglob("*") if item.is_file()]
            if wav.exists():
                files.append(wav)
            mtime = newest_mtime(files, now)
            if cutoff is not None and mtime < cutoff:
                continue
            job = None
            if job_path.exists():
                try:
                    job = json.loads(job_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    job = {"status": "unreadable"}
            seconds, frames = wav_seconds(wav) if wav.exists() else (None, None)
            sessions.append({
                "device": device, "session": session,
                "wav": wav.exists(), "wav_seconds": seconds, "wav_frames": frames,
                "job": None if job is None else job.get("status"),
                "job_frames": None if job is None else job.get("frames"),
                "transcript": transcript.exists(),
                "pcm": len(list(session_dir.glob("*.pcm"))),
                "mtime": mtime,
            })
            devices.add(device)
    orphans = [entry for entry in receiver.find_orphans(data)
               if not device_filter or entry["device"] == device_filter]
    if cutoff is not None:
        orphans = [entry for entry in orphans if entry["newest"] >= cutoff]
    return sessions, sorted(devices), events.load(data), orphans


def memory_stats(data, devices):
    per_device, counts = {}, {kind: 0 for kind in MEMORY_TYPES}
    for device in devices:
        memories = store.load(data, device)["memories"]
        per_device[device] = memories
        for memory in memories:
            counts[memory.get("type", "unknown")] = counts.get(memory.get("type", "unknown"), 0) + 1
    return per_device, counts


def run_checks(data, sessions, devices, stored_events, orphans, memories, now=None):
    now = time.time() if now is None else now
    checks = []
    by_device_memories = {device: {m["id"]: m for m in memories.get(device, [])} for device in devices}

    # 1. WAV 必须有 job
    missing_job = [s["session"] for s in sessions if s["wav"] and s["job"] is None]
    checks.append(item("wav.has_job", FAIL if missing_job else PASS,
                       f"{len(missing_job)} 个 WAV 缺 job.json" if missing_job
                       else f"{sum(1 for s in sessions if s['wav'])} 个 WAV 都有 job"))

    # 2. done 的 job 必须有 WAV
    missing_wav = [s["session"] for s in sessions if s["job"] == "done" and not s["wav"]]
    checks.append(item("job.done_has_wav", FAIL if missing_wav else PASS,
                       f"{len(missing_wav)} 个 done job 缺 WAV" if missing_wav
                       else "done job 都有 WAV"))

    # 3. frames 与 WAV 采样数一致（1 设备帧 = 320 个 16 kHz 采样）
    mismatched = [f"{s['session'][:8]}:{s['job_frames']}帧/{s['wav_frames']}采样"
                  for s in sessions
                  if s["job_frames"] is not None and s["wav_frames"] is not None
                  and int(s["job_frames"]) * SAMPLES_PER_FRAME != int(s["wav_frames"])]
    checks.append(item("job.frames_match", FAIL if mismatched else PASS,
                       f"{len(mismatched)} 个不一致：{', '.join(mismatched[:3])}" if mismatched
                       else "job.frames × 320 与 WAV 采样数一致"))

    # 4. job 状态取值
    unknown = sorted({s["job"] for s in sessions if s["job"] not in JOB_STATES + (None, "unreadable")})
    unreadable = [s["session"] for s in sessions if s["job"] == "unreadable"]
    if unreadable:
        checks.append(item("job.readable", FAIL, f"{len(unreadable)} 个 job.json 无法解析"))
    else:
        checks.append(item("job.readable", PASS, "job.json 均可解析"))
    checks.append(item("job.status_values", WARN if unknown else PASS,
                       f"未知状态：{', '.join(unknown)}" if unknown else "状态取值正常"))

    # 5. PCM 清理：done 的会话不应残留分片
    leftover_done = [s["session"] for s in sessions if s["job"] == "done" and s["pcm"]]
    leftover_other = [s["session"] for s in sessions if s["job"] != "done" and s["pcm"]]
    if leftover_done:
        checks.append(item("pcm.cleared", FAIL,
                           f"{len(leftover_done)} 个 done 会话残留 PCM"))
    elif leftover_other:
        checks.append(item("pcm.cleared", WARN,
                           f"{len(leftover_other)} 个未完成会话保留 PCM（可容忍）"))
    else:
        checks.append(item("pcm.cleared", PASS, "无 PCM 残留"))

    # 6. done 的 job 应该有 transcript
    missing_transcript = [s["session"] for s in sessions if s["job"] == "done" and not s["transcript"]]
    checks.append(item("transcript.for_done", WARN if missing_transcript else PASS,
                       f"{len(missing_transcript)} 个 done 会话没有 transcript" if missing_transcript
                       else "done 会话都有 transcript"))

    # 7. 事件与记忆对齐
    added = {event["memory_id"]: event for event in stored_events
             if event["type"] == events.TYPE_ADDED}
    duplicates = len(added) != sum(1 for event in stored_events
                                   if event["type"] == events.TYPE_ADDED)
    unknown_memory = [event["event_id"] for event in stored_events
                      if event["type"] in (events.TYPE_CONFIRMED, events.TYPE_COMPLETED,
                                           events.TYPE_RESCHEDULED, events.TYPE_DISMISSED)
                      and event.get("memory_id") not in by_device_memories.get(event["device"], {})]
    dangling_added = [memory_id for memory_id in added
                      if memory_id not in by_device_memories.get(added[memory_id]["device"], {})]
    if duplicates:
        checks.append(item("events.unique_added", FAIL, "同一 memory_id 出现多条 added 事件"))
    elif dangling_added:
        checks.append(item("events.unique_added", WARN,
                           f"{len(dangling_added)} 条 added 事件的记忆已归档或删除"))
    else:
        checks.append(item("events.unique_added", PASS,
                           f"{len(added)} 条 added 事件各对应 1 条记忆"))
    checks.append(item("events.memory_link", FAIL if unknown_memory else PASS,
                       f"{len(unknown_memory)} 条变更事件指向不存在的记忆" if unknown_memory
                       else "变更事件都能找到对应记忆"))
    per_device_gap = {device: len(by_device_memories[device]) - len(
        [memory_id for memory_id in added
         if added[memory_id]["device"] == device]) for device in devices}
    gaps = {device: gap for device, gap in per_device_gap.items() if gap > 0}
    checks.append(item("events.aligned_with_memories", FAIL if gaps else PASS,
                       f"缺 added 事件的设备：{gaps}" if gaps
                       else f"记忆总数 {sum(len(v) for v in by_device_memories.values())} "
                            f"与 added 事件一致"))

    # 8. 未来时间戳
    future_sessions = [s["session"] for s in sessions if s["mtime"] > now + FUTURE_TOLERANCE]
    future_events = [event["event_id"] for event in stored_events
                     if event.get("at", 0) > now + FUTURE_TOLERANCE]
    future_memories = [memory["id"] for device in devices
                       for memory in memories.get(device, [])
                       if memory.get("created", 0) > now + FUTURE_TOLERANCE]
    if future_sessions or future_events or future_memories:
        checks.append(item("timestamps.future", WARN,
                           f"会话 {len(future_sessions)}、事件 {len(future_events)}、"
                           f"记忆 {len(future_memories)} 条时间戳在未来；"
                           "系统时间可能回拨，清理与提醒会延后"))
    else:
        checks.append(item("timestamps.future", PASS, "没有未来时间戳"))

    # 9. 临时文件
    temps = [path for path in Path(data).rglob("*")
             if path.is_file() and path.name.endswith(TEMP_SUFFIXES)]
    checks.append(item("temp.clean", WARN if temps else PASS,
                       f"{len(temps)} 个 .tmp/.part 残留" if temps else "无临时文件残留"))

    # 10. 孤儿会话
    checks.append(item("sessions.orphans", WARN if orphans else PASS,
                       f"{len(orphans)} 个孤儿会话，{sum(o['bytes'] for o in orphans)} 字节"
                       if orphans else "没有孤儿会话"))
    return checks


def build_report(data, device_filter=None, since_hours=None, now=None):
    now = time.time() if now is None else now
    data = Path(data)
    if not data.is_dir():
        return {"ok": False, "data": str(data), "error": "data 目录不存在",
                "summary": {}, "checks": [], "devices": [], "sessions": []}
    sessions, devices, stored_events, orphans = collect(
        data, device_filter=device_filter, since_hours=since_hours, now=now)
    memories, type_counts = memory_stats(data, devices)
    checks = run_checks(data, sessions, devices, stored_events, orphans, memories, now=now)
    usage = retention.usage(data)
    statuses = {}
    for session in sessions:
        key = session["job"] or "no-job"
        statuses[key] = statuses.get(key, 0) + 1
    event_counts = {}
    for event in stored_events:
        if device_filter and event.get("device") != device_filter:
            continue
        event_counts[event["type"]] = event_counts.get(event["type"], 0) + 1
    failing = [check for check in checks if check["status"] == FAIL]
    return {
        "ok": not failing,
        "data": str(data),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "filters": {"device": device_filter, "since_hours": since_hours},
        "summary": {
            "devices": len(devices),
            "sessions": len(sessions),
            "job_status": statuses,
            "wav_total_seconds": round(sum(s["wav_seconds"] or 0 for s in sessions), 3),
            "transcripts": sum(1 for s in sessions if s["transcript"]),
            "memories": type_counts,
            "memory_total": sum(type_counts.values()),
            "events": event_counts,
            "event_total": sum(event_counts.values()),
            "orphans": len(orphans),
            "orphan_bytes": sum(entry["bytes"] for entry in orphans),
            "temp_files": sum(1 for path in data.rglob("*")
                              if path.is_file() and path.name.endswith(TEMP_SUFFIXES)),
            "disk": usage,
        },
        "checks": checks,
        "devices": devices,
        "sessions": sessions[:MAX_SESSIONS_JSON],
    }


def print_report(report):
    if report.get("error"):
        print(f"错误：{report['error']}")
        return
    summary = report["summary"]
    print(f"数据目录 {report['data']}    生成于 {report['generated_at']}")
    if report["filters"]["device"] or report["filters"]["since_hours"]:
        print(f"过滤：设备 {report['filters']['device'] or '全部'}，"
              f"最近 {report['filters']['since_hours'] or '全部'} 小时")
    print()
    print("摘要")
    print("=" * 92)
    print(f"设备 {summary['devices']} 台；会话 {summary['sessions']} 个；"
          f"WAV 总时长 {summary['wav_total_seconds']:.1f} s；transcript {summary['transcripts']} 个")
    print(f"job 状态：{summary['job_status'] or '无'}")
    print(f"记忆：{summary['memory_total']} 条 {summary['memories']}")
    print(f"事件：{summary['event_total']} 条 {summary['events']}")
    print(f"孤儿会话 {summary['orphans']} 个（{summary['orphan_bytes']} 字节）；"
          f"临时文件 {summary['temp_files']} 个")
    disk = summary["disk"]
    print(f"磁盘：{disk['files']} 个文件，{disk['total_bytes']} 字节"
          f"（WAV {disk['wav_bytes']} B / {disk['wav_files']} 个，"
          f"transcript {disk['transcript_files']}，记忆 {disk['memory_files']}，"
          f"事件 {disk['event_bytes']} B）")
    if report["sessions"]:
        print()
        print(f"会话明细（最多显示 {MAX_SESSIONS_JSON} 条）")
        print("-" * 92)
        print(f"{'设备':<14}{'会话':<26}{'WAV秒':>9}{'frames':>9}{'job':>8}{'转录':>6}{'PCM':>5}")
        for session in report["sessions"]:
            print(f"{session['device']:<14}{session['session']:<26}"
                  f"{session['wav_seconds'] if session['wav_seconds'] is not None else '-':>9}"
                  f"{session['wav_frames'] if session['wav_frames'] is not None else '-':>9}"
                  f"{session['job'] or '-':>8}{'有' if session['transcript'] else '无':>6}"
                  f"{session['pcm']:>5}")
    print()
    print("检查项")
    print("=" * 92)
    for check in report["checks"]:
        print(f"{check['status']:<5}{check['id']:<28}{check['detail']}")
    counts = {status: sum(1 for c in report["checks"] if c["status"] == status)
              for status in (PASS, WARN, FAIL)}
    print("-" * 92)
    print(f"PASS {counts[PASS]} / WARN {counts[WARN]} / FAIL {counts[FAIL]}")
    print("验收通过。" if report["ok"] else "存在 FAIL，按上面明细排查。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="EchoCue 数据目录验收摘要")
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--device", default=None, help="只看指定设备（12 位 id）")
    parser.add_argument("--since-hours", type=float, default=None,
                        help="只看最近 N 小时（按会话最新文件时间）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    report = build_report(args.data, device_filter=args.device,
                          since_hours=args.since_hours)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
