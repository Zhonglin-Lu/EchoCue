#!/usr/bin/env python3
"""verify_continuous_log.py 的自测：造通过/失败日志，断言退出码与关键输出。

运行：
  python firmware/tests/test_verify_continuous_log.py
"""
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFY = ROOT / "tools" / "verify_continuous_log.py"


def status(kind, ts, frames, slices, heap=60000, largest=38000, ring=0,
           error="none", aborts=0):
    return (
        f"I ({ts}) audio_probe: {kind} id=00112233445566778899aabb wifi=1 pga=18 alc=1 "
        f"frames={frames} slices={slices} peak=0 rms_1s=0 near_clip=0 full_scale=0 "
        f"i2s_overrun=0 read_errors=0 ring_overwrites={ring} ring_high=1 rotations=0 "
        f"session_aborts={aborts} heap={heap} heap_min={heap} largest={largest} "
        f"largest_min={largest} battery=80 mv=3900 error={error}"
    )


def record_log(rotation=False, slices=180, largest=38000, slice_ms=None,
               slice_count=None, zero_frame=False):
    lines = [
        "I (1000) audio_probe: SESSION_START continuous=0 seconds=1800",
        status("START", 1000, 0, 0, largest=largest),
        status("RUN", 900000, 45000, 90),
    ]
    if rotation:
        lines.append("I (1200000) audio_upload: SESSION_ROTATE id=dead reason=boundary")
    n = slices if slice_count is None else slice_count
    for i in range(n):
        frames = 0 if (zero_frame and i == 0) else 500
        ms = slice_ms[i] if slice_ms and i < len(slice_ms) else 1200
        lines.append(f"I ({1000 + i * 10000}) audio_upload: "
                     f"SLICE_DONE slice={i} frames={frames} ms={ms}")
    lines.append(status("SAVED", 1800000, 90000, slices))
    return "\n".join(lines) + "\n"


def cont_log(intervals=(300000,) * 6, fail=False, ring=True, slice_ms=None,
             poll_skip=False, poll_unmarked=False, reminder=False,
             reminder_new_only=False):
    lines = [
        "I (1000) audio_probe: SESSION_START continuous=1 seconds=1800",
        status("START", 1000, 0, 0, largest=38000),
    ]
    mark = "0" if poll_unmarked else "1"
    for t in (1000, 6000, 11000, 16000):
        lines.append(f"I ({t}) todo_poll: POLL_OK now=0 confirm=0 requests=0 reminders=0 "
                     f"bytes=100 heap=60000->60000 recording={mark}")
    if poll_skip:
        lines.append("I (20000) todo_poll: POLL_SKIP recording in progress")
    if reminder or reminder_new_only:
        lines.append("I (21000) todo_poll: REMINDER_NEW task=t1 due_version=1 due=09:30")
    if reminder:
        lines.append("I (21001) todo_poll: REMINDER_RING task=t1 due_version=1 recording=1")
        lines.append("I (21002) audio_probe: REMINDER_DEFERRED reason=recording")
    ts = 1000
    for i, delta in enumerate(intervals):
        ts += delta
        lines.append(f"I ({ts}) audio_upload: SESSION_ROTATE id=s{i} reason=boundary")
        lines.append(status("RUN", ts + 1000, (i + 1) * 15000, (i + 1) * 30,
                            ring=0 if ring else 0))
    if fail:
        lines.append(status("FAIL", ts + 2000, 0, 0, error="upload"))
    if slice_ms:
        for i, ms in enumerate(slice_ms):
            lines.append(f"I ({ts + 3000 + i * 20000}) audio_upload: "
                         f"SLICE_DONE slice={i} frames=500 ms={ms}")
    return "\n".join(lines) + "\n"


def run(text, *args):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "serial.log"
        path.write_text(text, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(VERIFY), str(path), *args],
            capture_output=True, text=True,
        )
        return proc.returncode, proc.stdout + proc.stderr


def expect(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name} 失败 {detail}")
    print(f"  PASS {name}")


def main():
    print("test_verify_continuous_log:")

    code, out = run(record_log(), "--scenario", "record")
    expect("record 通过", code == 0 and "结论: 通过" in out, f"code={code}\n{out}")
    expect("record 单会话", "[PASS   ]" in out and "90000" in out)
    expect("record 片数一致", "片记录数 = finish count" in out and "180 条" in out)

    code, out = run(record_log(rotation=True, slices=179), "--scenario", "record")
    expect("record 轮转/片数失败", code == 1 and "全程无轮转" in out, f"code={code}\n{out}")

    code, out = run(record_log(zero_frame=True), "--scenario", "record")
    expect("0 帧分片失败", code == 1 and "frames=0" in out, f"code={code}\n{out}")

    code, out = run(record_log(slice_count=179), "--scenario", "record")
    expect("片记录数不符失败", code == 1 and "SLICE_DONE 179 条" in out, f"code={code}\n{out}")

    code, out = run(cont_log(slice_ms=[1500] * 10, reminder=True), "--scenario", "cont")
    expect("cont 通过", code == 0 and "轮转间隔" in out, f"code={code}\n{out}")
    expect("cont 间隔 300s", "300.0s" in out, out)
    expect("cont 轮询 5s", "median=5.0s" in out, out)
    expect("cont 提醒可见", "提醒事件" in out, out)

    code, out = run(cont_log(slice_ms=[1500] * 10, poll_skip=True), "--scenario", "cont")
    expect("cont 轮询被跳过失败", code == 1 and "POLL_SKIP" in out, f"code={code}\n{out}")

    code, out = run(cont_log(slice_ms=[1500] * 10, poll_unmarked=True),
                    "--scenario", "cont")
    expect("轮询未标 recording 失败", code == 1 and "未标记 recording=1" in out,
           f"code={code}\n{out}")

    code, out = run(cont_log(slice_ms=[1500] * 10), "--scenario", "cont")
    expect("缺提醒证据判 BLOCKED", code == 2 and "日志窗口内没有到点提醒" in out,
           f"code={code}\n{out}")

    code, out = run(cont_log(slice_ms=[1500] * 10, reminder_new_only=True),
                    "--scenario", "cont")
    expect("提醒无 RING/DEFERRED 失败", code == 1 and "没有对应的 RING" in out,
           f"code={code}\n{out}")

    code, out = run(cont_log(intervals=(300000, 120000), fail=True), "--scenario", "cont")
    expect("cont 间隔/FAIL 失败", code == 1 and "偏离" in out and "全程无 FAIL" in out,
           f"code={code}\n{out}")

    code, out = run(cont_log(slice_ms=[1000] * 9 + [8000]), "--scenario", "cont")
    expect("p95 超 5000 失败", code == 1 and "余量不足" in out, f"code={code}\n{out}")

    code, out = run(record_log(largest=15000), "--scenario", "record")
    expect("内存不足失败", code == 1 and "最大连续块不足" in out, f"code={code}\n{out}")

    code, out = run(cont_log(), "--scenario", "cont")
    expect("缺 SLICE_DONE 判无法判定",
           code == 2 and "无法判定" in out and "没有 SLICE_DONE" in out,
           f"code={code}\n{out}")

    code, out = run("I (1000) audio_probe: hello\n", "--scenario", "auto")
    expect("无会话判无法判定", code == 2 and "场景识别" in out, f"code={code}\n{out}")

    print("test_verify_continuous_log: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
