"""落盘取证：WAV 参数/时长/内容哈希、job 状态、分片文件清单。

判定口径与 docs/验收标准-S4-S5.md 的 B5 一致：
1 通道 / 2 字节 / 16000 Hz，采样帧数必须等于 finish 里声明的 frames。
"""

import hashlib
import json
import wave
from pathlib import Path


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def wav_facts(path):
    path = Path(path)
    if not path.exists():
        return {"exists": False}
    with wave.open(str(path), "rb") as audio:
        params = audio.getparams()
        data = audio.readframes(params.nframes)
    return {
        "exists": True,
        "channels": params.nchannels,
        "sample_bytes": params.sampwidth,
        "rate": params.framerate,
        "frames": params.nframes,
        "seconds": round(params.nframes / params.framerate, 3),
        "data_bytes": len(data),
        "digest": hashlib.sha256(data).hexdigest(),
        "file_bytes": path.stat().st_size,
    }


def session_facts(output, device, session):
    output = Path(output)
    session_dir = output / device / session
    parts = sorted(session_dir.glob("*.pcm"))
    job_path = session_dir / "job.json"
    transcript_path = session_dir / "transcript.json"
    return {
        "session_dir": str(session_dir),
        "wav_path": str(output / device / f"{session}.wav"),
        "wav": wav_facts(output / device / f"{session}.wav"),
        "pcm_parts": len(parts),
        "pcm_sizes": [part.stat().st_size for part in parts],
        "pcm_total_bytes": sum(part.stat().st_size for part in parts),
        "temp_files": sorted(item.name for item in session_dir.glob("*.tmp")),
        "job_exists": job_path.exists(),
        "job": read_json(job_path) if job_path.exists() else None,
        "transcript": read_json(transcript_path) if transcript_path.exists() else None,
    }


def memories(output, device):
    path = Path(output) / "memories" / f"{device}.json"
    if not path.exists():
        return {"device": device, "memories": [], "requests": []}
    return read_json(path)


def percentile(values, ratio):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((len(ordered) - 1) * ratio)))
    return round(ordered[index], 4)
