"""data 目录的一致性快照与恢复，用于比赛部署和换服务器。

快照包含：
  * memories/<device>.json 与 memories/archive/<device>.json（记忆 + 归档）
  * events.jsonl 与 events/*.jsonl（事件日志 + 归档段）
  * 会话元数据 <device>/<session>/{job.json,transcript.json,extracted.json}

默认不含 WAV 与分片（体积大）；`--include-audio` 时连音频一起拷。
receiver.key 不进快照：换服务器应生成新密钥，旧密钥不应跟着数据走。

一致性：
  * memories 与 job/transcript/extracted 都是「临时文件 + 原子改名」写出的，
    复制到的每个 JSON 都是完整的；
  * events.jsonl 只追加，复制时若正好抓到末尾半行，快照会丢掉这一行并记
    events_truncated_tail=true——只会少一个尚未确认的半行，不会留下坏 JSON；
  * 快照不保证「同一时刻」的跨文件快照（没有数据库事务）。写入期间做快照时，
    单个文件内部一致，跨文件可能相差一个请求；对比赛数据足够，严格一致请先停服务。

用法：
    python3 backup.py create  --data data --dest backups/2026-12-17
    python3 backup.py verify  --snapshot backups/2026-12-17
    python3 backup.py restore --snapshot backups/2026-12-17 --dest /srv/echocue-data
    python3 backup.py check   --data /srv/echocue-data
"""

import argparse
import hashlib
import json
import re
import shutil
import time
from pathlib import Path

import events
import store

MANIFEST = "manifest.json"
VERSION = 1
DEVICE_FILE = re.compile(r"[a-f0-9]{12}\.json")
DEVICE_DIR = re.compile(r"[a-f0-9]{12}")
SESSION_DIR = re.compile(r"[a-f0-9]{24}")
META_NAMES = ("job.json", "transcript.json", "extracted.json")
AUDIO_NAMES = ("*.wav", "*.pcm", "*.part", "*.tmp")


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _data_files(root, include_audio):
    """列出需要进快照的文件（相对 data 根的路径）。"""
    root = Path(root)
    files = []
    for path in sorted((root / "memories").glob("*.json")):
        if DEVICE_FILE.fullmatch(path.name):
            files.append(path)
    archive = root / "memories" / "archive"
    if archive.is_dir():
        files.extend(sorted(path for path in archive.glob("*.json")
                            if DEVICE_FILE.fullmatch(path.name)))
    if (root / events.FILE_NAME).is_file():
        files.append(root / events.FILE_NAME)
    event_dir = root / events.ARCHIVE_DIR
    if event_dir.is_dir():
        files.extend(sorted(path for path in event_dir.glob("*.jsonl") if path.is_file()))
    for device in sorted(root.iterdir()) if root.is_dir() else []:
        if not device.is_dir() or not DEVICE_DIR.fullmatch(device.name):
            continue
        for session in sorted(device.iterdir()):
            if not session.is_dir() or not SESSION_DIR.fullmatch(session.name):
                continue
            for name in META_NAMES:
                path = session / name
                if path.is_file():
                    files.append(path)
        if include_audio:
            for pattern in ("*.wav",):
                files.extend(sorted(device.glob(pattern)))
            for session in sorted(device.iterdir()):
                if not session.is_dir() or not SESSION_DIR.fullmatch(session.name):
                    continue
                for pattern in AUDIO_NAMES[1:]:
                    files.extend(sorted(session.glob(pattern)))
    return files


def _copy_events(source, target):
    """复制事件日志并丢掉末尾不完整的半行；返回是否丢了半行。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    data = Path(source).read_bytes()
    truncated = False
    if data and not data.endswith(b"\n"):
        cut = data.rfind(b"\n")
        data = data[:cut + 1] if cut >= 0 else b""
        truncated = True
    target.write_bytes(data)
    return truncated


def create(data, dest, include_audio=False, now=None):
    """生成一致性快照，返回 manifest。"""
    data, dest = Path(data), Path(dest)
    if not data.is_dir():
        raise ValueError(f"data directory not found: {data}")
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f"destination is not empty: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    files, truncated = [], False
    for source in _data_files(data, include_audio):
        relative = source.relative_to(data)
        target = dest / relative
        if source == data / events.FILE_NAME:
            truncated = _copy_events(source, target) or truncated
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        files.append({"path": str(relative), "bytes": target.stat().st_size,
                      "sha256": _sha256(target)})
    # 用恢复后的视角复核事件条数与最后一条 id，恢复后据此验证游标连续
    loaded = events.load(dest)
    counts = {"memories": 0, "events": len(loaded), "sessions": 0, "jobs": 0,
              "transcripts": 0, "audio_files": 0, "audio_bytes": 0}
    for entry in files:
        name = Path(entry["path"]).name
        if name == events.FILE_NAME or Path(entry["path"]).parent.name == events.ARCHIVE_DIR:
            continue
        if name == "job.json":
            counts["jobs"] += 1
        elif name == "transcript.json":
            counts["transcripts"] += 1
        elif name.endswith((".wav", ".pcm", ".part", ".tmp")):
            counts["audio_files"] += 1
            counts["audio_bytes"] += entry["bytes"]
    for file in (dest / "memories").glob("*.json"):
        if DEVICE_FILE.fullmatch(file.name):
            counts["memories"] += len(store.load(dest, file.stem)["memories"])
    counts["sessions"] = len({Path(entry["path"]).parent
                              for entry in files if Path(entry["path"]).name in META_NAMES})
    manifest = {
        "version": VERSION,
        "created_at": time.time() if now is None else float(now),
        "source": str(data),
        "include_audio": bool(include_audio),
        "files": sorted(files, key=lambda entry: entry["path"]),
        "counts": counts,
        "events_total": counts["events"],
        "last_event_id": loaded[-1]["event_id"] if loaded else None,
        "events_truncated_tail": truncated,
    }
    pending = dest / (MANIFEST + ".tmp")
    pending.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(dest / MANIFEST)
    return manifest


def verify(snapshot):
    """按 manifest 校验快照内每个文件的字节数与 sha256。"""
    snapshot = Path(snapshot)
    manifest = json.loads((snapshot / MANIFEST).read_text(encoding="utf-8"))
    problems = []
    for entry in manifest.get("files") or []:
        path = snapshot / entry["path"]
        if not path.is_file():
            problems.append(f"missing: {entry['path']}")
            continue
        if path.stat().st_size != entry["bytes"]:
            problems.append(f"size mismatch: {entry['path']}")
        elif _sha256(path) != entry["sha256"]:
            problems.append(f"sha256 mismatch: {entry['path']}")
    if problems:
        raise ValueError("; ".join(problems))
    return manifest


def restore(snapshot, dest, force=False):
    """校验后把快照恢复到新目录，返回恢复后的数据自检结果。"""
    manifest = verify(snapshot)
    snapshot, dest = Path(snapshot), Path(dest)
    if dest.exists() and any(dest.iterdir()) and not force:
        raise ValueError(f"destination is not empty: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    for entry in manifest["files"]:
        target = dest / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(snapshot / entry["path"], target)
    return check(dest, expected=manifest)


def check(root, expected=None):
    """自检一个 data 目录：记忆、事件、job、WAV 是否都能解析。"""
    root = Path(root)
    info = {"memories": 0, "events": 0, "last_event_id": None, "sessions": 0,
            "jobs": 0, "transcripts": 0, "wav_ok": 0, "wav_bad": 0}
    memories_dir = root / "memories"
    if memories_dir.is_dir():
        for file in memories_dir.glob("*.json"):
            if not DEVICE_FILE.fullmatch(file.name):
                continue
            try:
                info["memories"] += len(store.load(root, file.stem)["memories"])
            except (OSError, ValueError):
                info["memories"] += 0  # 坏文件不计入，下面的 matches 会暴露差异
    loaded = events.load(root)
    info["events"] = len(loaded)
    info["last_event_id"] = loaded[-1]["event_id"] if loaded else None
    for job in sorted(root.glob("*/*/job.json")):
        if not (DEVICE_DIR.fullmatch(job.parent.parent.name)
                and SESSION_DIR.fullmatch(job.parent.name)):
            continue
        info["sessions"] += 1
        try:
            json.loads(job.read_text(encoding="utf-8-sig"))
            info["jobs"] += 1
        except (OSError, ValueError):
            pass
        transcript = job.parent / "transcript.json"
        if transcript.is_file():
            try:
                json.loads(transcript.read_text(encoding="utf-8-sig"))
                info["transcripts"] += 1
            except (OSError, ValueError):
                pass
    for wav in sorted(root.glob("*/*.wav")):
        try:
            with __import__("wave").open(str(wav), "rb") as audio:
                audio.getnframes()
            info["wav_ok"] += 1
        except Exception:
            info["wav_bad"] += 1
    if expected:
        info["expected"] = {"memories": expected["counts"]["memories"],
                            "events": expected["events_total"],
                            "last_event_id": expected["last_event_id"]}
        info["matches"] = (info["memories"] == expected["counts"]["memories"]
                           and info["events"] == expected["events_total"]
                           and info["last_event_id"] == expected["last_event_id"])
    return info


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create_parser = sub.add_parser("create", help="生成快照")
    create_parser.add_argument("--data", type=Path, required=True)
    create_parser.add_argument("--dest", type=Path, required=True)
    create_parser.add_argument("--include-audio", action="store_true")
    verify_parser = sub.add_parser("verify", help="按 manifest 校验快照")
    verify_parser.add_argument("--snapshot", type=Path, required=True)
    restore_parser = sub.add_parser("restore", help="恢复到新目录")
    restore_parser.add_argument("--snapshot", type=Path, required=True)
    restore_parser.add_argument("--dest", type=Path, required=True)
    restore_parser.add_argument("--force", action="store_true")
    check_parser = sub.add_parser("check", help="自检一个 data 目录")
    check_parser.add_argument("--data", type=Path, required=True)
    return parser


def main():
    args = build_parser().parse_args()
    if args.command == "create":
        manifest = create(args.data, args.dest, include_audio=args.include_audio)
        print("BACKUP " + " ".join(f"{key}={value}"
                                   for key, value in manifest["counts"].items())
              + f" events_total={manifest['events_total']}"
              + f" truncated_tail={manifest['events_truncated_tail']}"
              + f" dest={args.dest}", flush=True)
        return 0
    if args.command == "verify":
        manifest = verify(args.snapshot)
        print(f"BACKUP_VERIFY ok=true files={len(manifest['files'])} "
              f"events_total={manifest['events_total']}", flush=True)
        return 0
    if args.command == "restore":
        info = restore(args.snapshot, args.dest, force=args.force)
        print("RESTORE " + " ".join(f"{key}={value}" for key, value in info.items()
                                    if key != "expected"), flush=True)
        if info.get("matches") is False:
            raise SystemExit("restored data does not match the snapshot manifest")
        return 0
    info = check(args.data)
    print("DATA_CHECK " + " ".join(f"{key}={value}" for key, value in info.items()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
