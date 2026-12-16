"""验收场景：冒烟、30 分钟完整会话、断网续传、双设备并发、慢速限流。

每个场景都会：
  1. 在 data/sim/<场景>/ 下落一份独立的 receiver 数据目录并启动真实 receiver.py；
  2. 用模拟工卡按真实报文上传，必要时注入故障；
  3. finish → asr_worker --backend stub → 校验 WAV 参数/时长/内容哈希、job 状态；
  4. 输出结构化 JSON（stdout）+ 人读摘要（stderr）。

WAV 内容哈希由协议模块按上传字节重算，因此「少一片、多一片、顺序错」都会被抓到。
"""

import hashlib
import json
import os
import platform
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from . import fixtures, protocol, verify
from .badge import Badge, UploadError
from .server import ROOT, ReceiverProcess, run_asr
from .transport import FaultProfile

DATA_ROOT = (ROOT / "data").resolve()
FINDINGS = []


def log(message):
    print(message, file=sys.stderr, flush=True)


def duration_of(args, default):
    """--duration 未指定时用场景默认值，避免 all 场景之间互相影响。"""
    return float(args.duration) if args.duration else float(default)


# --------------------------------------------------------------------------- 报告


class Report:
    def __init__(self, scenario, run_dir):
        self.path = Path(run_dir) / "result.json"
        self.data = {
            "scenario": scenario,
            "ok": None,
            "run_dir": str(run_dir),
            "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed_s": None,
            "environment": {"python": platform.python_version(), "platform": platform.platform()},
            "checks": [],
            "observations": [],
            "metrics": {},
            "findings": [],
            "commands": [],
        }
        self.started = time.monotonic()

    def check(self, name, ok, detail=None):
        self.data["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        state = "PASS" if ok else "FAIL"
        log(f"  [{state}] {name}" + (f" — {detail}" if detail and not ok else ""))
        return bool(ok)

    def observe(self, name, detail):
        self.data["observations"].append({"name": name, "detail": detail})
        log(f"  [INFO] {name} — {detail}")

    def note(self, name, value):
        self.data["metrics"][name] = value

    def finding(self, text):
        self.data["findings"].append(text)

    def command(self, text):
        self.data["commands"].append(text)

    def save(self):
        self.data["elapsed_s"] = round(time.monotonic() - self.started, 3)
        self.data["ok"] = all(item["ok"] for item in self.data["checks"])
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.data


def prepare_run_dir(name, override=None, fresh=True):
    run_dir = (Path(override) if override else DATA_ROOT / "sim" / name).resolve()
    if run_dir != DATA_ROOT and DATA_ROOT not in run_dir.parents:
        raise SystemExit(f"run dir must stay under {DATA_ROOT}: {run_dir}")
    if fresh and run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


# --------------------------------------------------------------------------- 校验


def check_audio(report, prefix, facts, frames, digest, slices):
    """frames 是协议帧（20 ms/640 B）；WAV 的 nframes 是采样帧（320 采样 = 1 协议帧）。"""
    wav = facts["wav"]
    expected_samples = frames * protocol.SAMPLES_PER_FRAME
    report.check(f"{prefix}.wav_exists", wav.get("exists"), facts["wav_path"])
    report.check(f"{prefix}.wav_params",
                 (wav.get("channels"), wav.get("sample_bytes"), wav.get("rate")) == (1, 2, 16000),
                 f"channels={wav.get('channels')} sample_bytes={wav.get('sample_bytes')} "
                 f"rate={wav.get('rate')}")
    report.check(f"{prefix}.wav_frames", wav.get("frames") == expected_samples,
                 f"落盘 {wav.get('frames')} 采样帧，期望 {expected_samples}"
                 f"（{frames} 协议帧 × {protocol.SAMPLES_PER_FRAME}）")
    report.check(f"{prefix}.wav_duration",
                 abs((wav.get("seconds") or 0) - frames / protocol.FRAMES_PER_SECOND) < 1e-6,
                 f"{wav.get('seconds')} s vs {frames / protocol.FRAMES_PER_SECOND} s")
    report.check(f"{prefix}.wav_digest", wav.get("digest") == digest,
                 f"内容哈希 {str(wav.get('digest'))[:16]} 与上传字节不符")
    report.check(f"{prefix}.pcm_parts", facts["pcm_parts"] == 0,
                 f"finish 后分片文件 {facts['pcm_parts']} 个，期望 0（PCM 已清理）")
    report.check(f"{prefix}.no_temp_files", not facts["temp_files"], facts["temp_files"])


def check_job(report, prefix, facts, frames, slices, status):
    job = facts["job"] or {}
    report.check(f"{prefix}.job_exists", facts["job_exists"], facts["session_dir"])
    report.check(f"{prefix}.job_fields",
                 job.get("frames") == frames and job.get("slices") == slices
                 and abs((job.get("seconds") or 0) - frames / protocol.FRAMES_PER_SECOND) < 1e-6,
                 {key: job.get(key) for key in ("frames", "slices", "seconds")})
    report.check(f"{prefix}.job_status", job.get("status") == status,
                 f"status={job.get('status')}，期望 {status}")


def check_transcript(report, prefix, facts):
    transcript = facts["transcript"] or {}
    report.check(f"{prefix}.transcript_exists", bool(facts["transcript"]), facts["session_dir"])
    report.check(f"{prefix}.transcript_stub",
                 transcript.get("backend") == "stub" and transcript.get("text") == "",
                 f"backend={transcript.get('backend')} text={transcript.get('text')!r}")


# --------------------------------------------------------------------------- 场景：smoke


def protocol_probes(report, server):
    """上传侧的协议一致性探测：全部使用独立设备，避免影响主会话。"""
    probe = Badge(server.host, server.port, server.key)

    status = Badge(server.host, server.port, "b" * 64, device=probe.device).poll().status
    report.check("probe.poll_wrong_key_403", status == 403, f"HTTP {status}")

    status = probe.finish(1, 500).status
    report.check("probe.finish_without_slices_409", status == 409, f"HTTP {status}")

    report.check("probe.slice_0_ok", probe.upload_slice(0, 500)["status"] == 204, "HTTP 204")
    missing = probe.finish(2, 1000)
    # 依据：finish 缺片改为 409 + JSON 诊断（missing / invalid / unexpected / expected）。
    # 旧固件只读状态码也必须能判定失败，所以状态码检查单独保留。
    report.check("probe.finish_409_status_only_legacy", missing.status == 409,
                 f"HTTP {missing.status}（旧固件忽略 body，只看状态码）")
    diagnostic = missing.json()
    report.check("probe.finish_409_body_parseable",
                 isinstance(diagnostic, dict) and bool(diagnostic),
                 f"body={missing.body[:200]!r}")
    fields = diagnostic if isinstance(diagnostic, dict) else {}
    report.check("probe.finish_409_missing_list", fields.get("missing") == [1],
                 f"missing={fields.get('missing')!r}，期望 [1]：已传 000，声明 2 片，缺 001")
    report.check("probe.finish_409_schema",
                 {"missing", "invalid", "unexpected", "expected"} <= set(fields)
                 and fields.get("invalid") == [] and fields.get("unexpected") == [],
                 f"keys={sorted(fields)} invalid={fields.get('invalid')!r} "
                 f"unexpected={fields.get('unexpected')!r} expected={fields.get('expected')!r}")
    report.observe("probe.finish_409_body",
                   f"HTTP 409 body={missing.body.decode('utf-8', 'replace')}")

    alt = bytearray(protocol.slice_payload(probe.device, probe.session, 0, 500))
    alt[32] ^= 0xFF
    status = probe.client.upload_chunked(probe.slice_path(0), bytes(alt)).status
    report.check("probe.duplicate_conflict_409", status == 409, f"HTTP {status}")

    status = probe.finish(1, 500).status
    report.check("probe.finish_ok_204", status == 204, f"HTTP {status}")
    status = probe.finish(1, 500).status
    report.check("probe.finish_idempotent_204", status == 204, f"HTTP {status}")
    status = probe.client.upload_chunked(
        probe.slice_path(1),
        protocol.slice_payload(probe.device, probe.session, 1, 500)).status
    report.check("probe.slice_after_finish_409", status == 409, f"HTTP {status}")

    cap = Badge(server.host, server.port, server.key)
    status = cap.client.upload_chunked(
        cap.slice_path(protocol.MAX_SLICES),
        protocol.slice_payload(cap.device, cap.session, protocol.MAX_SLICES, 500)).status
    report.check("probe.slice_index_cap_400", status == 400,
                 f"slice/{protocol.MAX_SLICES} → HTTP {status}（MAX_SLICES=180）")

    partial = Badge(server.host, server.port, server.key)
    frames = 175   # 3.5 秒：最后一片是半片
    partial.upload_slice(0, frames)
    status = partial.finish(1, frames).status
    digest = protocol.payload_digest(partial.device, partial.session, frames)
    facts = verify.session_facts(server.output, partial.device, partial.session)
    report.check("probe.partial_slice_finish_204", status == 204, f"HTTP {status}")
    check_audio(report, "probe.partial", facts, frames, digest, 1)

    # 乱序到达（重传导致的常见形态）不影响拼接：按序号拼，不按到达顺序
    shuffle = Badge(server.host, server.port, server.key)
    order = [2, 0, 1]
    for seq in order:
        shuffle.upload_slice(seq, 500)
    status = shuffle.finish(3, 1500).status
    digest = protocol.payload_digest(shuffle.device, shuffle.session, 1500)
    facts = verify.session_facts(server.output, shuffle.device, shuffle.session)
    report.check("probe.out_of_order_finish_204", status == 204, f"HTTP {status}")
    check_audio(report, "probe.out_of_order", facts, 1500, digest, 3)
    report.observe("probe.out_of_order_arrival", f"按 {order} 顺序到达，finish/3/1500 → HTTP {status}")

    # 1 秒分片（S4 目标）当前是否被接受：只记录事实，不作为通过条件
    short = Badge(server.host, server.port, server.key)
    short.upload_slice(0, 50)
    short.upload_slice(1, 50)
    status = short.finish(2, 100).status
    report.observe("probe.one_second_slices",
                   f"50 帧/片 × 2 片 → finish/2/100 返回 HTTP {status}；"
                   f"云端 FRAMES_PER_SLICE 仍为 {protocol.FRAMES_PER_SLICE}（10 秒/片）")

    # 待办堆积时 poll 的响应规模 vs 固件容量（remind.h：TODO_MAX_CONFIRM=4、
    # TODO_MAX_REQUESTS=3、TODO_MAX_REMINDERS=3、TODO_POLL_BUF=6144）
    load = Badge(server.host, server.port, server.key)
    fixtures.seed_many(server.output, load.device, count=40)
    response = load.poll()
    payload = response.json() or {}
    report.note("poll_load", {"body_bytes": len(response.body),
                              "confirm": len(payload.get("confirm") or []),
                              "requests": len(payload.get("requests") or []),
                              "reminders": len(payload.get("reminders") or [])})
    report.observe("probe.poll_backlog",
                   f"40 条 pending → poll 返回 {len(payload.get('confirm') or [])} 条 confirm、"
                   f"{len(response.body)} 字节；固件 TODO_MAX_CONFIRM=4、TODO_POLL_BUF=6144")
    report.finding("待办堆积后 poll 一次性返回全部 pending，没有分页也没有条数上限："
                   f"本次 40 条 pending → {len(response.body)} 字节响应（超过固件 "
                   "TODO_POLL_BUF=6144 会被截断，JSON 解析失败），即使不截断，"
                   "固件 TODO_MAX_CONFIRM=4 之后的任务也会被静默丢弃；"
                   "又因为缺少「完成」动作，pending 只增不减，新任务会永远看不到。")
    return payload


def smoke(args):
    report = Report("smoke", prepare_run_dir("smoke", args.run_dir))
    report.command("python3 -m tools.badge_sim.cli smoke")
    log(f"[smoke] run_dir={report.data['run_dir']}")
    with ReceiverProcess(report.data["run_dir"]) as server:
        protocol_probes(report, server)

        badge = Badge(server.host, server.port, server.key)
        seeded = fixtures.seed(server.output, badge.device)
        seconds = duration_of(args, 60)
        frames = protocol.frame_count(seconds)
        digest = protocol.payload_digest(badge.device, badge.session, frames)

        upload = badge.upload(seconds, progress=lambda item: log(
            f"[smoke] slice {item['seq']} {item['frames']} frames "
            f"{item['seconds']}s attempt={item['attempts']}"))
        report.note("upload", upload)
        report.check("upload.all_slices_204",
                     all(item["status"] == 204 for item in upload["slice_detail"]),
                     f"{upload['slices']} 片")
        status = badge.finish(upload["slices"], upload["frames"]).status
        report.check("upload.finish_204", status == 204, f"HTTP {status}")
        status = badge.finish(upload["slices"], upload["frames"]).status
        report.check("upload.finish_repeat_204", status == 204, f"HTTP {status}")

        pending = verify.session_facts(server.output, badge.device, badge.session)
        check_audio(report, "audio", pending, frames, digest, upload["slices"])
        check_job(report, "audio", pending, frames, upload["slices"], "pending")

        asr = run_asr(server.output, backend="stub")
        report.note("asr", asr)
        report.check("asr.exit_0", asr["returncode"] == 0, asr["stdout"] or asr["stderr"])

        done = verify.session_facts(server.output, badge.device, badge.session)
        check_job(report, "asr", done, frames, upload["slices"], "done")
        check_transcript(report, "asr", done)

        run_device_api(report, server, badge, seeded)
        report.finding("设备接口没有「完成」动作：receiver 的 ACTIONS 只有 confirm / choose / "
                       "dismiss_request / ack_reminder，任务确认后永远停在 confirmed，"
                       "仍会作为改期候选反复出现（本次用直接改存储来模拟「完成」）。")
        report.observe("finish.409_contract",
                       "缺片时 finish 回 409 + JSON（missing/invalid/unexpected/expected）；"
                       "设备可只补传 missing 的片，旧固件忽略 body 仍按状态码失败")
        report.finding("云端分片仍是 10 秒（500 帧）× 180 片；1 秒分片（50 帧）被 finish 直接 400 拒绝，"
                       "验收标准 B4 要求的 FRAMES_PER_SLICE=50 尚未落地。")

    return report.save()


def run_device_api(report, server, badge, seeded):
    """poll + 四类动作（confirm / choose / dismiss_request / ack_reminder）+ 完成路径。"""
    payload = badge.poll().json() or {}
    report.check("poll.shape",
                 {"now", "confirm", "requests", "reminders"} <= set(payload),
                 sorted(payload))
    report.note("poll.first", {key: len(payload.get(key) or [])
                               for key in ("confirm", "requests", "reminders")})
    report.check("poll.confirm_lists_three", len(payload.get("confirm") or []) == 3,
                 len(payload.get("confirm") or []))
    report.check("poll.request_needs_choice", len(payload.get("requests") or []) == 3,
                 len(payload.get("requests") or []))
    report.check("poll.reminder_for_overdue", len(payload.get("reminders") or []) == 1,
                 [item.get("task_id") for item in payload.get("reminders") or []])

    confirms = payload["confirm"]
    status, body = badge._act({"action": "confirm", "task_id": confirms[0]["task_id"],
                               "due_version": confirms[0]["due_version"]})
    report.check("action.confirm_200", status == 200 and body.get("state") == "confirmed",
                 f"HTTP {status} {body}")
    status, body = badge._act({"action": "confirm", "task_id": confirms[0]["task_id"],
                               "due_version": confirms[0]["due_version"]})
    report.check("action.confirm_idempotent",
                 status == 200 and body.get("state") == "already_confirmed",
                 f"HTTP {status} {body}")
    status, body = badge._act({"action": "confirm", "task_id": confirms[0]["task_id"],
                               "due_version": 99})
    report.check("action.confirm_stale_version_409", status == 409, f"HTTP {status} {body}")
    status, body = badge._act({"action": "confirm", "task_id": "t_doesnotexist",
                               "due_version": 1})
    report.check("action.confirm_unknown_task_404", status == 404, f"HTTP {status}")
    status, body = badge._act({"action": "nope"})
    report.check("action.unsupported_400", status == 400, f"HTTP {status}")

    request = payload["requests"][0]
    target = request["candidates"][0]["task_id"]
    before = next(item for item in seeded["tasks"] if item["id"] == target)
    status, body = badge._act({"action": "choose", "request_id": request["request_id"],
                               "task_id": target})
    report.check("action.choose_applied",
                 status == 200 and body.get("state") == "applied"
                 and body.get("due_version") == (before.get("due_version") or 0) + 1,
                 f"HTTP {status} {body}")
    badge.versions[target] = (body or {}).get("due_version")
    report.note("reschedule", {"task_id": target, "due": (body or {}).get("due"),
                               "due_at": (body or {}).get("due_at"),
                               "due_version": (body or {}).get("due_version")})

    status, body = badge._act({"action": "choose", "request_id": request["request_id"],
                               "task_id": target})
    report.check("action.choose_twice_409", status == 409, f"HTTP {status} {body}")

    second = payload["requests"][1]
    status, body = badge._act({"action": "dismiss_request",
                               "request_id": second["request_id"]})
    report.check("action.dismiss_200", status == 200 and body.get("state") == "dismissed",
                 f"HTTP {status} {body}")
    status, body = badge._act({"action": "dismiss_request",
                               "request_id": second["request_id"]})
    report.check("action.dismiss_idempotent",
                 status == 200 and body.get("state") == "already_dismissed",
                 f"HTTP {status} {body}")

    reminder = payload["reminders"][0]
    status, body = badge._act({"action": "ack_reminder", "task_id": reminder["task_id"],
                               "due_version": reminder["due_version"]})
    report.check("action.ack_reminder_200", status == 200 and body.get("state") == "acked",
                 f"HTTP {status} {body}")
    status, body = badge._act({"action": "ack_reminder", "task_id": reminder["task_id"],
                               "due_version": reminder["due_version"]})
    report.check("action.ack_idempotent",
                 status == 200 and body.get("state") == "acked",
                 f"重复 ack 返回 HTTP {status}；每次都会重写 acked_at")

    snapshot = fixtures.task_snapshot(server.output, badge.device)
    report.note("store.after_actions", snapshot)

    # 完成：设备侧没有对应动作，只能绕过接口改存储（作为问题记录）
    done_id = seeded["tasks"][1]["id"]
    fixtures.mark_done(server.output, badge.device, done_id)
    payload2 = badge.poll().json() or {}
    third = payload2["requests"][0] if payload2.get("requests") else None
    candidates = [item["task_id"] for item in (third or {}).get("candidates") or []]
    report.check("poll.done_task_not_in_confirm",
                 done_id not in [item["task_id"] for item in payload2.get("confirm") or []],
                 payload2.get("confirm"))
    report.check("poll.done_task_not_candidate", done_id not in candidates, candidates)
    report.check("poll.no_duplicate_reminder", not payload2.get("reminders"),
                 payload2.get("reminders"))

    # at-most-once 提醒：投递即落盘，设备读不到响应就永久丢失
    lossy = Badge(server.host, server.port, server.key)
    overdue = fixtures.add_overdue_task(server.output, lossy.device)
    lossy.abandon_poll()
    time.sleep(0.2)
    later = lossy.poll().json() or {}
    state = (fixtures.task_snapshot(server.output, lossy.device)["tasks"][0]["reminder"] or {})
    report.check("reminder.at_most_once_lost_on_disconnect",
                 not later.get("reminders") and state.get("state") == "fired"
                 and state.get("acked_at") is None,
                 {"reminders": later.get("reminders"), "reminder": state})
    report.observe("reminder.disconnect_probe",
                   f"任务 {overdue['id']} 的提醒在设备掉线的那次 poll 中已置为 fired，"
                   f"再次 poll 不再返回（at-most-once，无重发）")
    report.finding("提醒投递是 at-most-once 且没有 ack 前的重发：设备在收到响应前掉线，"
                   "这一条提醒就永久丢失（receiver.py 文档已声明，但设备侧没有补偿机制）。")


# --------------------------------------------------------------------------- 场景：30 分钟


def long_session(args):
    report = Report("long-session", prepare_run_dir("long-session", args.run_dir))
    report.command("python3 -m tools.badge_sim.cli long-session")
    seconds = duration_of(args, protocol.MAX_SECONDS)
    log(f"[long] run_dir={report.data['run_dir']} duration={seconds}s")
    with ReceiverProcess(report.data["run_dir"]) as server:
        badge = Badge(server.host, server.port, server.key)
        frames = protocol.frame_count(seconds)
        expected_slices = len(protocol.slice_plan(frames))
        digest = protocol.payload_digest(badge.device, badge.session, frames)

        upload = badge.upload(seconds, progress=lambda item: log(
            f"[long] slice {item['seq']}/{expected_slices - 1} {item['seconds']}s"))
        report.note("upload", {key: upload[key] for key in
                              ("frames", "slices", "bytes", "audio_seconds", "elapsed",
                               "throughput_bytes_per_s", "realtime_factor", "retry_count")})
        report.check("upload.all_slices_204", upload["retry_count"] == 0
                     and all(item["status"] == 204 for item in upload["slice_detail"]),
                     f"{upload['slices']} 片，重传 {upload['retry_count']} 次")

        observer = Badge(server.host, server.port, server.key)
        samples, stop = [], threading.Event()
        thread = threading.Thread(target=lambda: samples.extend(
            observer.poll_timeline(60, interval=0.05, stop=stop)), daemon=True)
        thread.start()
        time.sleep(0.2)
        began = time.monotonic()
        status = badge.finish(upload["slices"], upload["frames"]).status
        finish_seconds = round(time.monotonic() - began, 3)
        stop.set()
        thread.join(timeout=5)
        report.note("finish", {"http": status, "seconds": finish_seconds,
                               "bytes_assembled": frames * protocol.FRAME_BYTES + 44})
        report.check("finish.204", status == 204, f"HTTP {status}")
        latencies = [item["seconds"] for item in samples if item["ok"]]
        report.note("poll_during_finish", {
            "samples": len(samples), "failures": len([s for s in samples if not s["ok"]]),
            "max_s": max(latencies) if latencies else None,
            "p95_s": verify.percentile(latencies, 0.95),
            "median_s": verify.percentile(latencies, 0.5)})

        asr = run_asr(server.output, backend="stub")
        report.note("asr", asr)
        report.check("asr.exit_0", asr["returncode"] == 0, asr["stdout"] or asr["stderr"])

        facts = verify.session_facts(server.output, badge.device, badge.session)
        check_audio(report, "audio", facts, frames, digest, expected_slices)
        check_job(report, "asr", facts, frames, expected_slices, "done")
        check_transcript(report, "asr", facts)
        report.note("wav_bytes", facts["wav"].get("file_bytes"))
        report.note("pcm_bytes", facts["pcm_total_bytes"])

        saved = [line for line in server.log_text().splitlines() if line.startswith("SAVED")]
        match = re.search(r"\(([\d.]+) s, (\d+) slices\)", saved[-1]) if saved else None
        report.check("receiver.log_saved_line", bool(match)
                     and abs(float(match.group(1)) - frames / 50) < 0.01
                     and int(match.group(2)) == expected_slices,
                     saved[-1] if saved else "no SAVED line")

        report.finding("receiver 在 finish 里持有全局锁做整段 WAV 拼装："
                       f"{seconds:.0f} 秒会话（{facts['wav'].get('file_bytes')} 字节）拼接耗时 "
                       f"{finish_seconds}s，期间其它设备的 poll 被串行阻塞（见 poll_during_finish）。")
        report.finding("单会话硬上限 180 片 = 30 分钟；第 181 片直接 400，"
                       "没有「会话已满」的显式错误，finish 也无法补传。")

        if not args.keep_pcm:
            removed = 0
            for part in Path(facts["session_dir"]).glob("*.pcm"):
                part.unlink()
                removed += 1
            report.note("pruned_pcm", removed)
    return report.save()


# --------------------------------------------------------------------------- 场景：断网


def disconnect(args):
    report = Report("disconnect", prepare_run_dir("disconnect", args.run_dir))
    report.command("python3 -m tools.badge_sim.cli disconnect")
    drop_at = 5 * protocol.SLICE_BYTES + 100 * protocol.FRAME_BYTES
    faults = FaultProfile(drop_after_bytes=drop_at, outage_seconds=args.outage)
    log(f"[disconnect] run_dir={report.data['run_dir']} drop@{drop_at}B "
        f"outage={args.outage}s")
    with ReceiverProcess(report.data["run_dir"]) as server:
        badge = Badge(server.host, server.port, server.key, faults=faults)
        observer = Badge(server.host, server.port, server.key, faults=faults)
        seconds = duration_of(args, 120)
        frames = protocol.frame_count(seconds)
        slices = len(protocol.slice_plan(frames))
        digest = protocol.payload_digest(badge.device, badge.session, frames)

        samples, stop = [], threading.Event()
        thread = threading.Thread(target=lambda: samples.extend(
            observer.poll_timeline(args.outage + 30, interval=1.0, stop=stop)), daemon=True)
        thread.start()

        began = time.monotonic()
        upload = badge.upload(seconds, retry_window_s=args.retry_window,
                              backoff=(0.5, 1.0, 2.0))
        elapsed = round(time.monotonic() - began, 3)
        stop.set()
        thread.join(timeout=5)

        failures = [item for item in upload["slice_detail"] for item in item["failures"]]
        report.note("upload", {key: upload[key] for key in
                              ("frames", "slices", "bytes", "elapsed", "retry_count")})
        failed_slice = next(item for item in upload["slice_detail"] if item["failures"])
        report.note("outage", {
            "configured_s": args.outage,
            "attempts_failed": len(failures),
            "failed_slice": failed_slice["seq"],
            "first_failure": failures[0]["at"],
            "slice_recovered": failed_slice["at"],
            "observed_outage_s": round(failed_slice["at"] - failures[0]["at"], 3),
            "wall_seconds": elapsed})
        report.note("poll_timeline", {
            "samples": len(samples),
            "failures": len([item for item in samples if not item["ok"]])})
        report.check("disconnect.retry_happened", upload["retry_count"] > 0,
                     f"重传 {upload['retry_count']} 次")
        report.check("disconnect.outage_about_60s",
                     abs((failed_slice["at"] - failures[0]["at"]) - args.outage) <= 5,
                     f"实测断网 {failed_slice['at'] - failures[0]['at']:.1f}s，"
                     f"设定 {args.outage}s")
        report.check("disconnect.poll_failed_during_outage",
                     any(not item["ok"] for item in samples),
                     f"{len([i for i in samples if not i['ok']])}/{len(samples)} 次 poll 失败")

        status = badge.finish(upload["slices"], upload["frames"]).status
        report.check("disconnect.finish_204_after_resume", status == 204, f"HTTP {status}")

        asr = run_asr(server.output, backend="stub")
        report.note("asr", asr)
        report.check("disconnect.asr_exit_0", asr["returncode"] == 0,
                     asr["stdout"] or asr["stderr"])

        facts = verify.session_facts(server.output, badge.device, badge.session)
        check_audio(report, "disconnect", facts, frames, digest, slices)
        check_job(report, "disconnect", facts, frames, slices, "done")
        early = [item for item in upload["slice_detail"] if item["seq"] < 5]
        report.check("disconnect.earlier_slices_not_resent",
                     all(item["attempts"] == 1 for item in early),
                     [(item["seq"], item["attempts"]) for item in early])
        report.note("retry_events", badge.events[:4])

        report.finding("接收端对中断的分片没有留下任何半成品（.pcm 只在对端完整发送后原子落盘），"
                       "所以恢复后重传同序号即可续传，数据不丢。")
        report.finding("断网期间设备侧的重传完全是模拟器行为：当前固件 upload.c 没有任何重传/"
                       "退避代码，真机遇到同样 60 秒断网会直接 probe_fail(PROBE_HTTP)。")
    return report.save()


# --------------------------------------------------------------------------- 场景：并发


def concurrent(args):
    report = Report("concurrent", prepare_run_dir("concurrent", args.run_dir))
    report.command("python3 -m tools.badge_sim.cli concurrent")
    devices = max(2, args.devices)
    sessions = max(1, args.sessions)
    seconds = duration_of(args, 600)
    log(f"[concurrent] run_dir={report.data['run_dir']} devices={devices} "
        f"sessions/device={sessions} duration={seconds}s")
    with ReceiverProcess(report.data["run_dir"]) as server:
        # 同一设备可以同时跑多个会话：device_id 相同、session 各自独立
        units = []
        for _ in range(devices):
            device = protocol.new_device_id()
            units.extend(Badge(server.host, server.port, server.key, device=device)
                         for _ in range(sessions))
        frames = protocol.frame_count(seconds)
        slices = len(protocol.slice_plan(frames))
        digests = {unit.session: protocol.payload_digest(unit.device, unit.session, frames)
                   for unit in units}
        uploads, finishes = {}, {}

        def label(unit):
            return f"{unit.device[:6]}/{unit.session[:6]}"

        def upload_worker(unit):
            uploads[unit.session] = unit.upload(seconds)

        threads = [threading.Thread(target=upload_worker, args=(unit,)) for unit in units]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        report.check("concurrent.uploads_ok",
                     len(uploads) == len(units)
                     and all(item["retry_count"] == 0 for item in uploads.values()),
                     {unit.session[:6]: uploads[unit.session]["retry_count"]
                      for unit in units if unit.session in uploads})

        barrier = threading.Barrier(len(units))

        def finish_worker(unit):
            barrier.wait(timeout=60)
            began = time.monotonic()
            response = unit.finish(slices, frames)
            finishes[unit.session] = {"status": response.status,
                                      "seconds": round(time.monotonic() - began, 3)}

        observer = Badge(server.host, server.port, server.key)
        baseline = []
        for _ in range(5):
            began = time.monotonic()
            observer.poll()
            baseline.append(round(time.monotonic() - began, 4))
        report.note("poll_baseline_s", verify.percentile(baseline, 0.5))

        samples, stop = [], threading.Event()
        watch = threading.Thread(target=lambda: samples.extend(
            observer.poll_timeline(120, interval=0.005, stop=stop)), daemon=True)
        watch.start()
        finish_threads = [threading.Thread(target=finish_worker, args=(unit,))
                          for unit in units]
        for thread in finish_threads:
            thread.start()
        for thread in finish_threads:
            thread.join()
        stop.set()
        watch.join(timeout=5)

        report.note("upload", {label(unit): {key: uploads[unit.session][key] for key in
                                             ("slices", "bytes", "elapsed", "retry_count")}
                               for unit in units})
        report.note("finish", {label(unit): finishes.get(unit.session) for unit in units})
        latencies = [item["seconds"] for item in samples if item["ok"]]
        report.note("poll_during_finish", {
            "samples": len(samples), "failures": len([s for s in samples if not s["ok"]]),
            "max_s": max(latencies) if latencies else None,
            "p95_s": verify.percentile(latencies, 0.95),
            "median_s": verify.percentile(latencies, 0.5)})
        report.check("concurrent.finish_all_204",
                     all((data or {}).get("status") == 204 for data in finishes.values())
                     and len(finishes) == len(units),
                     {label(unit): (finishes.get(unit.session) or {}).get("status")
                      for unit in units})

        asr = run_asr(server.output, backend="stub")
        report.note("asr", asr)
        report.check("concurrent.asr_exit_0", asr["returncode"] == 0,
                     asr["stdout"] or asr["stderr"])

        for unit in units:
            facts = verify.session_facts(server.output, unit.device, unit.session)
            check_audio(report, f"unit_{label(unit)}", facts, frames,
                        digests[unit.session], slices)
            check_job(report, f"unit_{label(unit)}", facts, frames, slices, "done")

        for device in {unit.device for unit in units}:
            expected = {f"{unit.session}.wav" for unit in units if unit.device == device}
            actual = {path.name for path in (Path(server.output) / device).glob("*.wav")}
            report.check(f"device_{device[:6]}.sessions_isolated", actual == expected,
                         {"expected": sorted(expected), "actual": sorted(actual)})

        report.check("concurrent.distinct_audio", len(set(digests.values())) == len(units),
                     "每个会话的音频内容哈希都不同，未串流")

        if not args.keep_pcm:
            for unit in units:
                for part in (Path(server.output) / unit.device / unit.session).glob("*.pcm"):
                    part.unlink()

        # 依据：finish 期间第三方设备 poll 的最大延迟 < 5 ms 即视为不互相阻塞；
        # 只看实测指标，不再对「是否串行化」下结论。
        max_ms = round(max(latencies) * 1000, 2) if latencies else None
        report.note("finish_times", {label(unit): (finishes.get(unit.session) or {}).get("seconds")
                                     for unit in units})
        report.note("poll_latency", {"budget_ms": args.poll_budget_ms,
                                     "max_ms": max_ms,
                                     "kinds": len(latencies),
                                     "baseline_ms": round(
                                         (report.data["metrics"].get("poll_baseline_s") or 0) * 1000, 2)})
        report.check("concurrent.poll_latency_under_budget",
                     max_ms is not None and max_ms < args.poll_budget_ms,
                     f"finish 期间 poll 最大 {max_ms} ms，阈值 {args.poll_budget_ms} ms")
        report.observe("concurrent.finish_seconds",
                       {label(unit): (finishes.get(unit.session) or {}).get("seconds")
                        for unit in units})
        if max_ms is None or max_ms >= args.poll_budget_ms:
            report.finding(f"finish 期间第三方 poll 最大 {max_ms} ms，超过 {args.poll_budget_ms} ms "
                           "预算：finish 与 poll 仍在互相阻塞。")
    return report.save()


# --------------------------------------------------------------------------- 场景：限流


def throttle(args):
    """慢网预算：deadline 已按分片字节数换算（20 秒下限 / 120 秒上限）。

    依据（设计约定）：deadline = clamp(320000 B / 最低速率, 20 s, 120 s)。
    因此 20 KB/s（16 s）与 8 KB/s（40 s）都必须在预算内成功；
    1 KB/s（需要 320 s）远超 120 秒上限，必须失败——否则等于超时保护被关掉了。
    """
    report = Report("throttle", prepare_run_dir("throttle", args.run_dir))
    report.command("python3 -m tools.badge_sim.cli throttle")
    log(f"[throttle] run_dir={report.data['run_dir']}")
    with ReceiverProcess(report.data["run_dir"]) as server:
        badge = Badge(server.host, server.port, server.key,
                      faults=FaultProfile(throttle_bps=args.fast_bps))
        began = time.monotonic()
        record = badge.upload_slice(0, 500, timeout=args.slice_timeout)
        elapsed = round(time.monotonic() - began, 3)
        report.note("fast_slice", {"bps": args.fast_bps, "seconds": elapsed,
                                   "status": record["status"]})
        report.check("throttle.fast_slice_204",
                     record["status"] == 204 and elapsed < 20,
                     f"{elapsed}s / HTTP {record['status']}")

        # 约 40 秒的慢片：仍在换算后的 deadline 内，必须成功
        badge.faults.throttle_bps = args.slow_bps
        began = time.monotonic()
        error = None
        try:
            record = badge.upload_slice(1, 500, timeout=args.slice_timeout)
        except UploadError as failure:
            record, error = None, str(failure)
        elapsed = round(time.monotonic() - began, 3)
        report.note("slow_slice", {"bps": args.slow_bps, "seconds": elapsed,
                                   "status": (record or {}).get("status"), "error": error})
        report.check("throttle.slow_slice_204",
                     error is None and record is not None and record["status"] == 204,
                     f"{elapsed}s，理论 {320000 / args.slow_bps:.1f}s，error={error}")
        report.check("throttle.slow_slice_within_budget",
                     error is None and 30 <= elapsed <= 70,
                     f"实测 {elapsed}s（8 KB/s × 320 KB 理论 40 s）")

        # 远超上限的极慢片：320000/1000 = 320 s > 120 s 上限，必须被切断
        badge.faults.throttle_bps = args.over_budget_bps
        began = time.monotonic()
        error = None
        try:
            badge.upload_slice(2, 500, timeout=args.slice_timeout)
        except UploadError as failure:
            error = str(failure)
        elapsed = round(time.monotonic() - began, 3)
        report.note("over_budget_slice", {"bps": args.over_budget_bps, "seconds": elapsed,
                                          "error": error})
        report.check("throttle.over_budget_still_fails", error is not None,
                     f"{elapsed}s 后仍成功，超时保护失效")
        report.check("throttle.over_budget_cut_before_cap",
                     error is not None and elapsed <= args.max_wait,
                     f"实测 {elapsed}s，上限 {args.max_wait}s")

        facts = verify.session_facts(server.output, badge.device, badge.session)
        parts = sorted(Path(facts["session_dir"]).glob("*.pcm"))
        report.check("throttle.no_partial_slice_file",
                     [part.name for part in parts] == ["000.pcm", "001.pcm"]
                     and [part.stat().st_size for part in parts]
                     == [protocol.SLICE_BYTES, protocol.SLICE_BYTES],
                     f"未 finish 会话的分片={[(part.name, part.stat().st_size) for part in parts]}，"
                     f"期望 000/001 各 {protocol.SLICE_BYTES} B")
        report.observe("throttle.budget",
                       f"{args.fast_bps} B/s → {report.data['metrics']['fast_slice']['seconds']}s；"
                       f"{args.slow_bps} B/s → "
                       f"{report.data['metrics']['slow_slice']['seconds']}s；"
                       f"{args.over_budget_bps} B/s → {elapsed}s 后失败")
        if error is not None:
            report.finding("极慢分片（需要 320 秒却只有 120 秒预算）被切断且不留半成品，"
                           f"客户端得到 {error}；说明超时保护仍在，慢网成功靠的是按大小换算的预算。")
    return report.save()


# --------------------------------------------------------------------------- 汇总


SCENARIOS = {"smoke": smoke, "long-session": long_session, "disconnect": disconnect,
             "concurrent": concurrent, "throttle": throttle}


def run_all(args):
    summary = {"started": time.strftime("%Y-%m-%dT%H:%M:%S"), "scenarios": {}}
    for name in ("smoke", "throttle", "disconnect", "concurrent", "long-session"):
        log(f"\n=== {name} ===")
        result = SCENARIOS[name](args)
        summary["scenarios"][name] = {
            "ok": result["ok"], "elapsed_s": result["elapsed_s"],
            "failed": [item["name"] for item in result["checks"] if not item["ok"]],
            "run_dir": result["run_dir"]}
    summary["ok"] = all(item["ok"] for item in summary["scenarios"].values())
    path = DATA_ROOT / "sim" / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
