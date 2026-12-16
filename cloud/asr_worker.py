"""Transcribe finished recordings queued by receiver.py.

Each finished session gets a job.json with status "pending". This worker claims a
job, transcribes the WAV next to the session directory and writes transcript.json.
"""

import argparse
import hashlib
import importlib.metadata
import json
import time
from pathlib import Path

JOB_NAME = "job.json"
TRANSCRIPT_NAME = "transcript.json"
MAX_ATTEMPTS = 3
STALE_SECONDS = 600
_MODELS = {}


class ModelLoadError(RuntimeError):
    """模型加载失败：worker 必须退出，交给 systemd 重启，而不是按任务重试。"""


def file_sha256(path):
    """Return the SHA-256 of the WAV on disk, used to skip duplicate decoding."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, payload):
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(path)


def find_jobs(root, stale, retry_failed=False, retried=None):
    """Yield (job_path, payload) for jobs that are pending or stuck in processing.

    ``retry_failed`` additionally yields failed jobs once per worker run: the
    caller passes the same ``retried`` set to each call so an operator-triggered
    retry cannot turn into an endless loop.
    """
    now = time.time()
    for job in sorted(Path(root).glob(f"*/*/{JOB_NAME}")):
        try:
            payload = read_json(job)
        except (OSError, ValueError) as error:
            print(f"SKIPPED {job}: {type(error).__name__}: {error}", flush=True)
            continue
        status = payload.get("status")
        if status == "pending":
            yield job, payload
        elif status == "processing" and now - payload.get("started", now) > stale:
            yield job, payload
        elif status == "failed" and retry_failed:
            if retried is not None:
                if job in retried:
                    continue
                retried.add(job)
            yield job, payload


def transcribe_stub(wav, **_):
    """Pipeline check only: produces an empty transcript without listening to the audio."""
    return {"text": "", "segments": [], "model": "stub"}


def transcribe_settings(vad_filter=False):
    """Decode options used by the whisper backend.

    ``word_timestamps`` is absent on purpose: downstream only reads
    ``segments[].start/end/text``, so asking the model for word-level timings
    would add work nobody consumes.

    ``vad_filter`` defaults off. On 2026-12-16 a 25 s low-level far-field TTS
    recording produced an empty transcript with Silero VAD on, while the same
    audio with VAD off produced text (CER 16% after digit normalization, 22%
    strict). The effective value is returned here so transcript["settings"]
    records what actually ran.
    """
    return {
        "language": "zh",
        "task": "transcribe",
        "beam_size": 5,
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "vad_filter": bool(vad_filter),
        "initial_prompt": None,
        "hotwords": None,
    }


def _construct_model(model, device, compute_type):
    from faster_whisper import WhisperModel

    return WhisperModel(model, device=device, compute_type=compute_type, num_workers=1)


def load_model(model_dir=None, model_size="large-v3-turbo", device="cpu", compute_type=None):
    """Load and cache the whisper model once per worker process.

    A load failure raises ModelLoadError so the caller can exit instead of
    marking every pending job as failed.
    """
    if compute_type is None:
        compute_type = "int8_float16" if device == "cuda" else "int8"
    key = (model_dir or model_size, device, compute_type)
    model = _MODELS.get(key)
    if model is not None:
        return model
    print(f"MODEL_LOADING {key[0]} device={device} compute_type={compute_type}", flush=True)
    try:
        model = _construct_model(key[0], device, compute_type)
    except Exception as error:
        raise ModelLoadError(f"{type(error).__name__}: {error}") from error
    _MODELS[key] = model
    print(f"MODEL_READY {key[0]} device={device}", flush=True)
    return model


def transcribe_whisper(wav, model_dir=None, model_size="large-v3-turbo", device="cpu",
                       compute_type=None, vad_filter=False, **_):
    """Match the settings validated in the 2026-11-25 distance experiments.

    The WAV is decoded here and passed as a float32 array because feeding a file
    path to faster-whisper hit a PyAV read incompatibility on the original machine.
    The model is loaded before reading the audio so a load failure is never
    mistaken for a bad WAV. VAD is off unless the caller asks for it; see
    ``transcribe_settings`` for the 2026-12-16 low-level recording case.
    """
    import wave

    if compute_type is None:
        compute_type = "int8_float16" if device == "cuda" else "int8"
    model = load_model(model_dir=model_dir, model_size=model_size, device=device,
                       compute_type=compute_type)

    import numpy as np

    with wave.open(str(wav), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (16000, 1, 2):
            raise ValueError(f"Expected original 16 kHz mono PCM16 WAV: {wav}")
        samples = np.frombuffer(audio.readframes(audio.getnframes()),
                                dtype="<i2").astype(np.float32) / 32768.0

    settings = transcribe_settings(vad_filter)
    # 显式关闭 word timestamps，不依赖库默认值；下游只用 segments 的 start/end/text。
    segments, info = model.transcribe(samples, word_timestamps=False, **settings)
    items = [{"start": round(item.start, 2), "end": round(item.end, 2), "text": item.text.strip()}
             for item in segments]
    return {
        "text": "".join(item["text"] for item in items).strip(),
        "segments": items,
        "language": info.language,
        "duration": info.duration,
        "model": f"faster-whisper {model_size}",
        "engine_version": importlib.metadata.version("faster-whisper"),
        "asr_device": device,
        "compute_type": compute_type,
        "settings": settings,
    }


BACKENDS = {"stub": transcribe_stub, "whisper": transcribe_whisper}


def handle(job_path, payload, backend, options):
    session_dir = job_path.parent
    wav = session_dir.parent / payload["wav"]
    payload["status"] = "processing"
    payload["started"] = time.time()
    # retries 只统计真正重发的次数：attempts 之前已记录过失败时，这次才算重试。
    payload["retries"] = payload.get("retries", 0) + (1 if payload.get("attempts", 0) else 0)
    write_json(job_path, payload)

    started = time.time()
    transcript = session_dir / TRANSCRIPT_NAME
    try:
        digest = file_sha256(wav)
        payload["audio_sha256"] = digest
        existing = None
        if transcript.exists():
            try:
                existing = read_json(transcript)
            except (OSError, ValueError):
                existing = None
        if existing is not None and existing.get("audio_sha256") == digest:
            payload["status"] = "done"
            payload["finished"] = time.time()
            payload["skipped"] = "duplicate_audio"
            payload.pop("error", None)
            write_json(job_path, payload)
            print(f"SKIPPED {transcript} (audio_sha256={digest[:12]})", flush=True)
            return True
        result = BACKENDS[backend](wav, **options)
    except ModelLoadError:
        # 模型问题不是任务失败：把 job 还原成 pending，交给 main 退出重启。
        payload["status"] = "pending"
        payload.pop("started", None)
        payload.pop("error", None)
        write_json(job_path, payload)
        raise
    except Exception as error:
        payload["attempts"] = payload.get("attempts", 0) + 1
        message = f"{type(error).__name__}: {error}"
        payload["error"] = message
        payload["last_error"] = message
        payload["last_failed_at"] = time.time()
        payload["status"] = "pending" if payload["attempts"] < MAX_ATTEMPTS else "failed"
        write_json(job_path, payload)
        print(f"FAILED {job_path} attempts={payload['attempts']} {message}", flush=True)
        return False

    result.update({
        "device": payload["device"],
        "session": payload["session"],
        "wav": payload["wav"],
        "seconds": payload.get("seconds"),
        "audio_sha256": digest,
        "backend": backend,
        "elapsed": round(time.time() - started, 2),
    })
    write_json(transcript, result)
    payload["status"] = "done"
    payload["finished"] = time.time()
    payload.pop("error", None)
    payload.pop("skipped", None)
    write_json(job_path, payload)
    print(f"TRANSCRIBED {transcript} ({result['elapsed']} s)", flush=True)
    return True


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="receiver output directory")
    parser.add_argument("--backend", choices=sorted(BACKENDS), default="whisper")
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between polls")
    parser.add_argument("--stale", type=float, default=STALE_SECONDS,
                        help="reclaim jobs stuck in processing for this many seconds")
    parser.add_argument("--once", action="store_true", help="process current jobs and exit")
    parser.add_argument("--retry-failed", action="store_true",
                        help="attempt each failed job once per worker run (default off)")
    parser.add_argument("--model-dir", default=None, help="faster-whisper model directory")
    parser.add_argument("--model-size", default="large-v3-turbo")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--compute-type", default=None,
                        help="defaults to int8 on CPU and int8_float16 on CUDA")
    vad = parser.add_mutually_exclusive_group()
    vad.add_argument("--vad-filter", dest="vad_filter", action="store_true",
                     help="enable Silero VAD (default: off; measured to drop low-level "
                          "far-field recordings)")
    vad.add_argument("--no-vad-filter", dest="vad_filter", action="store_false",
                     help="disable Silero VAD (default)")
    parser.set_defaults(vad_filter=False)
    return parser


def main():
    args = build_parser().parse_args()

    if args.backend == "stub":
        print("WARNING: stub backend produces empty transcripts; use it only to check the pipeline",
              flush=True)

    options = {
        "model_dir": args.model_dir,
        "model_size": args.model_size,
        "device": args.device,
        "compute_type": args.compute_type,
        "vad_filter": args.vad_filter,
    }
    retried_failed = set()
    try:
        while True:
            for job_path, payload in find_jobs(args.data, args.stale,
                                               retry_failed=args.retry_failed,
                                               retried=retried_failed):
                handle(job_path, payload, args.backend, options)
            if args.once:
                return 0
            time.sleep(args.interval)
    except ModelLoadError as error:
        print(f"MODEL_LOAD_FAILED {error}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
