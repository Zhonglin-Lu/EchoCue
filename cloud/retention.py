"""数据保留与清理：WAV、transcript、记忆归档、事件轮转与启动用量统计。

工程默认（**全部待产品确认**，可用环境变量覆盖）：
  * WAV_KEEP_FAILED_DAYS = 7
      转写或抽取失败（没有 extracted.json 标记）的 WAV 保留 7 天，过期删除；
      抽取成功的会话由 extract.py 写完标记后立即删除 WAV（「抽取成功后即删」）。
  * TRANSCRIPT_KEEP_DAYS = 30
      transcript.json 保留 30 天，过期删除（记忆里已有 quote，不依赖转写原文）。
  * MEMORY_ARCHIVE_DAYS = 90
      done / dismissed 的记忆超过 90 天后搬到 memories/archive/<device>.json；
      0 表示永不归档。pending / confirmed 永远不归档。
  * EVENTS_MAX_BYTES = 4 MiB
      事件日志超过阈值后轮转到 events/ 归档段，游标继续有效（见 events.py）。

环境变量：ECHOCUE_WAV_KEEP_FAILED_DAYS、ECHOCUE_TRANSCRIPT_KEEP_DAYS、
ECHOCUE_MEMORY_ARCHIVE_DAYS、ECHOCUE_EVENTS_MAX_BYTES。

清理是幂等的：第二次执行计数为 0、不报错；--dry-run 只统计不删除。
删除/归档都打计数日志（RETENTION / DATA_USAGE），没有逐文件刷屏。
"""

import argparse
import json
import os
import re
import time
from pathlib import Path

import events
import store

DAY_SECONDS = 86400

# 待产品确认的默认值
WAV_KEEP_FAILED_DAYS = 7
TRANSCRIPT_KEEP_DAYS = 30
MEMORY_ARCHIVE_DAYS = 90
EVENTS_MAX_BYTES = events.DEFAULT_MAX_BYTES

WAV_ENV = "ECHOCUE_WAV_KEEP_FAILED_DAYS"
TRANSCRIPT_ENV = "ECHOCUE_TRANSCRIPT_KEEP_DAYS"
MEMORY_ENV = "ECHOCUE_MEMORY_ARCHIVE_DAYS"

EXTRACTED_NAME = "extracted.json"
TRANSCRIPT_NAME = "transcript.json"
JOB_NAME = "job.json"
WAV_NAME = re.compile(r"[a-f0-9]{24}\.wav")
DEVICE_FILE = re.compile(r"[a-f0-9]{12}\.json")
SESSION_DIR = re.compile(r"[a-f0-9]{24}")
DEVICE_DIR = re.compile(r"[a-f0-9]{12}")
ARCHIVED_STATUSES = ("done", "dismissed")


def _env_int(name, default, minimum=0):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"WARNING invalid {name}={raw!r}; using {default}", flush=True)
        return default
    if value < minimum:
        print(f"WARNING {name}={raw!r} below {minimum}; using {default}", flush=True)
        return default
    return value


def settings():
    """把环境变量读成一份清理配置（秒/字节）；非法值回退默认并告警。"""
    return {
        "wav_keep_failed_seconds": _env_int(WAV_ENV, WAV_KEEP_FAILED_DAYS) * DAY_SECONDS,
        "transcript_keep_seconds": _env_int(TRANSCRIPT_ENV, TRANSCRIPT_KEEP_DAYS) * DAY_SECONDS,
        "memory_archive_seconds": _env_int(MEMORY_ENV, MEMORY_ARCHIVE_DAYS) * DAY_SECONDS,
        "events_max_bytes": events.max_bytes_from_env(EVENTS_MAX_BYTES),
    }


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _reference_time(wav, job):
    """判断 WAV 年龄的参考时间：优先用 job 的记录时间，没有 job 才用文件时间。"""
    stamps = []
    for key in ("finished", "last_failed_at", "created"):
        value = (job or {}).get(key)
        if isinstance(value, (int, float)):
            stamps.append(float(value))
    return max(stamps) if stamps else _mtime(wav)


def mark_extracted(session_dir, payload):
    """写抽取成功标记（原子替换）；cleanup 据此立即删除对应 WAV。"""
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    target = session_dir / EXTRACTED_NAME
    pending = target.with_name(target.name + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    pending.replace(target)
    return target


def release_wav(wav):
    """删除一个已抽取成功的 WAV；文件不在时返回 False（幂等）。"""
    wav = Path(wav)
    if not wav.is_file():
        return False
    wav.unlink()
    return True


def _remove(path, dry_run):
    if dry_run:
        return True
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _archive_memories(root, moment, keep_seconds, dry_run):
    """把过期的 done/dismissed 记忆搬到 memories/archive/<device>.json。"""
    if keep_seconds <= 0:
        return 0
    folder = Path(root) / "memories"
    if not folder.is_dir():
        return 0
    cutoff = moment - keep_seconds
    archived = 0
    for file in sorted(folder.glob("*.json")):
        if not DEVICE_FILE.fullmatch(file.name):
            continue
        data = _read_json(file)
        if not data or not isinstance(data.get("memories"), list):
            continue
        moving, active = [], []
        for memory in data["memories"]:
            created = memory.get("created")
            old = not isinstance(created, (int, float)) or created < cutoff
            if memory.get("status") in ARCHIVED_STATUSES and old:
                moving.append(memory)
            else:
                active.append(memory)
        if not moving:
            continue
        archived += len(moving)
        if dry_run:
            continue
        _append_archive(folder / "archive" / file.name, moving)
        data["memories"] = active
        store.save(root, file.stem, data)
    return archived


def _append_archive(file, memories):
    """追加归档并跳过已存在的 id，避免崩溃重试造成重复。"""
    file.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_json(file) or []
    known = {memory.get("id") for memory in existing}
    existing.extend(memory for memory in memories if memory.get("id") not in known)
    pending = file.with_name(file.name + ".tmp")
    pending.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(file)


def cleanup(root, now=None, dry_run=False, config=None):
    """按保留策略删除/归档过期数据；返回各项计数（dry_run 时只统计）。"""
    config = config or settings()
    moment = time.time() if now is None else float(now)
    root = Path(root)
    result = {"wav_deleted": 0, "transcript_deleted": 0,
              "memory_archived": 0, "events_rotated": 0, "dry_run": bool(dry_run)}

    for wav in sorted(root.glob("*/*.wav")):
        if not WAV_NAME.fullmatch(wav.name):
            continue
        session = wav.with_suffix("")
        extracted = (session / EXTRACTED_NAME).exists()
        keep = config["wav_keep_failed_seconds"]
        if not extracted and moment - _reference_time(wav, _read_json(session / JOB_NAME)) < keep:
            continue
        if _remove(wav, dry_run):
            result["wav_deleted"] += 1

    for transcript in sorted(root.glob(f"*/*/{TRANSCRIPT_NAME}")):
        if moment - _mtime(transcript) < config["transcript_keep_seconds"]:
            continue
        if _remove(transcript, dry_run):
            result["transcript_deleted"] += 1

    result["memory_archived"] = _archive_memories(
        root, moment, config["memory_archive_seconds"], dry_run)

    if dry_run:
        result["events_rotated"] = len(events.plan_rotation(
            root, config["events_max_bytes"])[0])
    else:
        result["events_rotated"] = events.rotate(root, config["events_max_bytes"])
    return result


def usage(root):
    """统计 data 目录的用量：只数文件，不读内容。"""
    root = Path(root)
    info = {"files": 0, "total_bytes": 0, "sessions": 0,
            "wav_files": 0, "wav_bytes": 0, "transcript_files": 0,
            "memory_files": 0, "event_files": 0, "event_bytes": 0}
    if not root.is_dir():
        return info
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        info["files"] += 1
        info["total_bytes"] += size
        name = path.name
        if WAV_NAME.fullmatch(name):
            info["wav_files"] += 1
            info["wav_bytes"] += size
        elif name == TRANSCRIPT_NAME:
            info["transcript_files"] += 1
        elif name == events.FILE_NAME or path.parent.name == events.ARCHIVE_DIR:
            info["event_files"] += 1
            info["event_bytes"] += size
        elif path.parent.name == "memories" and DEVICE_FILE.fullmatch(name):
            info["memory_files"] += 1
    info["sessions"] = len([item for item in root.glob("*/*")
                            if item.is_dir() and SESSION_DIR.fullmatch(item.name)
                            and DEVICE_DIR.fullmatch(item.parent.name)])
    return info


def log_usage(root):
    info = usage(root)
    print("DATA_USAGE " + " ".join(f"{key}={value}" for key, value in info.items()), flush=True)
    return info


def log_cleanup(result):
    print("RETENTION " + " ".join(f"{key}={value}" for key, value in result.items()), flush=True)
    return result


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="receiver output directory")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不删除也不归档")
    parser.add_argument("--now", type=float, default=None,
                        help="用指定 epoch 秒代替当前时间（补算/测试用）")
    return parser


def main():
    args = build_parser().parse_args()
    log_usage(args.data)
    log_cleanup(cleanup(args.data, now=args.now, dry_run=args.dry_run))
    log_usage(args.data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
