"""Transcribe finished recordings queued by receiver.py.

Each finished session gets a job.json with status "pending". This worker claims a
job, transcribes the WAV next to the session directory and writes transcript.json.
"""

import argparse
import json
import time
from pathlib import Path

JOB_NAME = "job.json"
TRANSCRIPT_NAME = "transcript.json"
MAX_ATTEMPTS = 3
STALE_SECONDS = 600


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


def transcribe_whisper(wav, model_dir=None, model_size="large-v3-turbo", device="cpu",
                       compute_type=None, **_):
    """Match the settings validated in the 2026-11-25 distance experiments.

    The WAV is decoded here and passed as a float32 array because feeding a file
    path to faster-whisper hit a PyAV read incompatibility on the original machine.
    """
    import importlib.metadata
    import wave

    import numpy as np
    from faster_whisper import WhisperModel

    with wave.open(str(wav), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (16000, 1, 2):
            raise ValueError(f"Expected original 16 kHz mono PCM16 WAV: {wav}")
        samples = np.frombuffer(audio.readframes(audio.getnframes()),
                                dtype="<i2").astype(np.float32) / 32768.0

    settings = {
        "language": "zh",
        "task": "transcribe",
        "beam_size": 5,
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "vad_filter": True,
        "word_timestamps": True,
        "initial_prompt": None,
        "hotwords": None,
    }
    if compute_type is None:
        compute_type = "int8_float16" if device == "cuda" else "int8"

    model = WhisperModel(model_dir or model_size, device=device, compute_type=compute_type,
                         num_workers=1)
    segments, info = model.transcribe(samples, **settings)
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
    write_json(job_path, payload)

    started = time.time()
    try:
        result = BACKENDS[backend](wav, **options)
    except Exception as error:
        payload["attempts"] = payload.get("attempts", 0) + 1
        payload["error"] = f"{type(error).__name__}: {error}"
        payload["status"] = "pending" if payload["attempts"] < MAX_ATTEMPTS else "failed"
        write_json(job_path, payload)
        print(f"FAILED {job_path} attempts={payload['attempts']} {payload['error']}", flush=True)
        return False

    result.update({
        "device": payload["device"],
        "session": payload["session"],
        "wav": payload["wav"],
        "seconds": payload.get("seconds"),
        "backend": backend,
        "elapsed": round(time.time() - started, 2),
    })
    write_json(session_dir / TRANSCRIPT_NAME, result)
    payload["status"] = "done"
    payload["finished"] = time.time()
    payload.pop("error", None)
    write_json(job_path, payload)
    print(f"TRANSCRIBED {session_dir / TRANSCRIPT_NAME} ({result['elapsed']} s)", flush=True)
    return True


def main():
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
    args = parser.parse_args()

    if args.backend == "stub":
        print("WARNING: stub backend produces empty transcripts; use it only to check the pipeline",
              flush=True)

    options = {
        "model_dir": args.model_dir,
        "model_size": args.model_size,
        "device": args.device,
        "compute_type": args.compute_type,
    }
    retried_failed = set()
    while True:
        for job_path, payload in find_jobs(args.data, args.stale,
                                           retry_failed=args.retry_failed,
                                           retried=retried_failed):
            handle(job_path, payload, args.backend, options)
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
