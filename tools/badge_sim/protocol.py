"""协议常量与可复现的 PCM 生成器。

常量全部从云端实现核对而来（cloud/receiver.py 第 86-98 行、firmware/sales_audio/main/upload.c）：
16 kHz / 16 bit / 单声道，20 ms 一帧 = 320 采样 = 640 字节，500 帧 = 10 秒 = 320000 字节一片，
单会话最多 180 片（= 30 分钟）。

生成的音频是「可校验的伪音频」：440 Hz 低幅正弦 + 每片首 16 字节写入
(slice 序号, 帧数, device/session 摘要)，因此
  * 任何一片缺失或错位都会让整段字节哈希对不上；
  * 不同设备/不同会话的 WAV 内容互不相同，能发现串流。
它不是语音，**不得**用于评估 ASR 或抽取准确率。
"""

import hashlib
import math
import re
import secrets
import struct

RATE = 16000
CHANNELS = 1
SAMPLE_BYTES = 2
FRAME_BYTES = 640                    # 320 采样 × 2 字节
SAMPLES_PER_FRAME = 320              # 一个 20 ms 传输帧里的采样帧数（WAV 的 nframes 单位）
FRAMES_PER_SECOND = 50               # 20 ms 一帧
FRAMES_PER_SLICE = 500               # 云端当前固定 500 帧 = 10 秒
SLICE_BYTES = FRAME_BYTES * FRAMES_PER_SLICE
MAX_SLICES = 180                     # 单会话上限
MAX_FRAMES = MAX_SLICES * FRAMES_PER_SLICE
MAX_SECONDS = MAX_FRAMES / FRAMES_PER_SECOND

DEVICE_PATTERN = re.compile(r"[a-f0-9]{12}")
SESSION_PATTERN = re.compile(r"[a-f0-9]{24}")
KEY_PATTERN = re.compile(r"[a-f0-9]{64}")

TONE_HZ = 440
TONE_AMPLITUDE = 2400
TAG_BYTES = 16                       # 每片首 16 字节：seq(4) + frames(4) + 摘要(8)


def new_device_id():
    """设备 id：12 位小写十六进制（receiver 的路由正则要求）。"""
    return secrets.token_hex(6)


def new_session_id():
    """会话 id：24 位小写十六进制。"""
    return secrets.token_hex(12)


def frame_count(seconds):
    """时长（秒）→ 帧数；超出单会话上限直接报错，避免静默截断。"""
    frames = int(round(float(seconds) * FRAMES_PER_SECOND))
    if frames < 1:
        raise ValueError(f"duration too short: {seconds!r} s")
    if frames > MAX_FRAMES:
        raise ValueError(f"duration {seconds} s exceeds single-session cap "
                         f"{MAX_SECONDS:.0f} s ({MAX_FRAMES} frames)")
    return frames


def slice_plan(frames, per_slice=FRAMES_PER_SLICE):
    """按每片帧数切分：返回 [(seq, frames_in_slice), ...]，最后一片可以是半片。"""
    if per_slice < 1:
        raise ValueError(f"frames per slice must be >= 1: {per_slice!r}")
    plan, remaining, seq = [], frames, 0
    while remaining > 0:
        take = min(per_slice, remaining)
        plan.append((seq, take))
        remaining -= take
        seq += 1
    return plan


def _tone():
    """一秒 440 Hz 低幅正弦，缓存后按需切片，避免逐样本算 sin。"""
    cached = getattr(_tone, "cached", None)
    if cached is None:
        import array
        samples = array.array("h", (int(TONE_AMPLITUDE * math.sin(2 * math.pi * TONE_HZ * i / RATE))
                                    for i in range(RATE)))
        cached = samples.tobytes()
        _tone.cached = cached
    return cached


def slice_tag(device, session):
    """device/session 的 8 字节摘要，写进每片首部用于识别串流。"""
    return hashlib.sha256(f"{device}/{session}".encode("utf-8")).digest()[:8]


def slice_payload(device, session, seq, frames):
    """生成一片 PCM：frames × 640 字节，前 16 字节携带 (seq, frames, 摘要)。"""
    if frames < 1:
        raise ValueError("frames must be >= 1")
    size = frames * FRAME_BYTES
    tone = _tone()
    body = bytearray((tone * (size // len(tone) + 1))[:size])
    body[:TAG_BYTES] = struct.pack("<II", seq, frames) + slice_tag(device, session)
    return bytes(body)


def payload_frames(payload, frame_bytes=FRAME_BYTES):
    """把一片 PCM 切成按帧的 chunk，供 chunked 上传逐帧发送。"""
    for start in range(0, len(payload), frame_bytes):
        yield payload[start:start + frame_bytes]


def payload_digest(device, session, frames, per_slice=FRAMES_PER_SLICE):
    """整段音频的期望 SHA-256：与上传内容一一对应，用来校验落盘 WAV 无缺失/错位。"""
    digest = hashlib.sha256()
    for seq, count in slice_plan(frames, per_slice):
        digest.update(slice_payload(device, session, seq, count))
    return digest.hexdigest()


def bytes_for(seconds):
    """时长 → PCM 字节数（用于报告里的体积换算）。"""
    return frame_count(seconds) * FRAME_BYTES
