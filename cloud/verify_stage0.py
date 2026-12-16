"""阶段 0 回归验收：仓库基线、接收端测试、ASR worker 管线、抽取与存储。

逐项输出 PASS / FAIL，全部通过时退出码为 0，否则为 1。
只依赖本机 Python 与 git，不联网，不依赖 ESP-IDF / faster-whisper / GPU。
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
from datetime import datetime
from pathlib import Path

CLOUD = Path(__file__).resolve().parent
REPO = CLOUD.parent
BASELINE_TAG = "baseline-20261125"
DEVICE = "0123456789ab"
SESSION = "0123456789abcdef01234567"
FIXTURE = CLOUD / "fixtures" / "student_dialogue.json"
NEGATIVE_TEXT = (
    "1840年鸦片战争以后，中国逐步成为半殖民地半封建社会，国家蒙辱、人民蒙难、文明蒙尘，"
    "中华民族遭受了前所未有的劫难。从那时起，实现中华民族伟大复兴，"
    "就成为中国人民和中华民族最伟大的梦想。"
)
EXPECTED_ITEMS = [("key_point", None), ("todo", "下周三"), ("commitment", "周五"), ("idea", None)]
# 本次任务刻意不提交：改动留在工作区。范围外的改动只提示、不判定（并行任务可能在改别的文件）。
EXPECTED_CHANGES = {
    "cloud/extract.py",
    "cloud/store.py",
    "cloud/tasks.py",
    "cloud/test_device_api.py",
    "cloud/test_tasks.py",
    "cloud/timeparse.py",
    "cloud/verify_stage0.py",
}
CHILD_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")

RESULTS = []


def record(name, ok, reason=""):
    RESULTS.append((name, bool(ok), reason))
    print(f"PASS {name}" if ok else f"FAIL {name}: {reason}", flush=True)


def run(cmd, cwd):
    proc = subprocess.run(cmd, cwd=str(cwd), env=CHILD_ENV, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def git(*args):
    return run(["git", *args], REPO)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def worker(data):
    return run([sys.executable, "asr_worker.py", "--data", str(data), "--backend", "stub",
                "--once"], CLOUD)


def extract(transcript, data):
    return run([sys.executable, "extract.py", "--transcript", str(transcript), "--data", str(data),
                "--backend", "rules"], CLOUD)


def counts(stdout):
    match = re.search(r"extracted=(\d+) added=(\d+)", stdout)
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)


def make_job(root):
    """Lay out one receiver-style session: <root>/<device>/<session>/job.json + 同级 wav。"""
    session_dir = Path(root) / DEVICE / SESSION
    session_dir.mkdir(parents=True)
    wav = Path(root) / DEVICE / f"{SESSION}.wav"
    with wave.open(str(wav), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00" * 3200)
    job = session_dir / "job.json"
    write_json(job, {
        "device": DEVICE,
        "session": SESSION,
        "wav": wav.name,
        "frames": 1600,
        "seconds": 0.1,
        "slices": 1,
        "status": "pending",
        "attempts": 0,
        "created": time.time(),
    })
    return job, session_dir / "transcript.json"


def check_repo():
    code, out, err = git("tag", "--list", BASELINE_TAG)
    record(f"基线 tag {BASELINE_TAG} 存在",
           code == 0 and out.strip() == BASELINE_TAG,
           f"git tag 返回码 {code}，输出 {out.strip()!r}，错误 {err.strip()!r}")

    code, out, err = git("status", "--porcelain", "-z")
    entries = [entry for entry in out.split("\0") if entry]
    paths = {entry[3:] for entry in entries}
    stray = sorted(entry[3:] for entry in entries
                   if entry[:2] == "??" and entry[3:] not in EXPECTED_CHANGES)
    touched = sorted(path for path in paths - EXPECTED_CHANGES
                     if not any(entry[3:] == path and entry[:2] == "??" for entry in entries))
    if touched:
        print(f"INFO 本任务范围外被修改的已跟踪文件（不计入判定）：{touched!r}", flush=True)
    record("工作区没有预期外的新增文件",
           code == 0 and not stray,
           f"git status 返回码 {code}，预期外新增 {stray!r}，错误 {err.strip()!r}")

    # 严格门禁：防漏提交，工作区必须完全干净（含未跟踪文件）。
    code, out, err = git("status", "--porcelain")
    record("工作区干净",
           code == 0 and not out.strip(),
           f"git status 返回码 {code}，未提交改动 {out.strip().splitlines()!r}，"
           f"错误 {err.strip()!r}")

    code, out, err = git("check-ignore", "firmware/managed_components")
    record("firmware/managed_components 被忽略",
           code == 0,
           f"git check-ignore 返回码 {code}，错误 {err.strip()!r}")

    code, out, err = git("ls-files")
    files = [line for line in out.splitlines() if line.strip()]
    record(f"git ls-files 文件数（仅记录）= {len(files)}",
           code == 0,
           f"git ls-files 返回码 {code}，错误 {err.strip()!r}")


def check_receiver():
    code, out, err = run([sys.executable, "-m", "unittest", "test_receiver"], CLOUD)
    text = out + err
    ran = re.search(r"Ran (\d+) tests", text)
    ok = code == 0 and ran and ran.group(1) == "3" and re.search(r"^OK\s*$", text, re.M)
    record("接收端 unittest 3 项通过",
           ok,
           f"返回码 {code}，实际运行 {ran.group(1) if ran else '未知'} 项，"
           f"输出尾部 {text.strip().splitlines()[-3:]!r}")


def check_worker():
    with tempfile.TemporaryDirectory() as data:
        job, transcript = make_job(data)

        code, out, err = worker(data)
        status = read_json(job).get("status") if job.exists() else None
        record("worker 处理 pending 任务并写出 transcript",
               code == 0 and status == "done" and transcript.exists(),
               f"返回码 {code}，job status={status!r}，transcript 存在={transcript.exists()}，"
               f"stderr={err.strip()!r}")

        before_bytes = transcript.read_bytes() if transcript.exists() else b""
        before_mtime = os.stat(transcript).st_mtime_ns if transcript.exists() else None
        code, out, err = worker(data)
        after_bytes = transcript.read_bytes() if transcript.exists() else b""
        after_mtime = os.stat(transcript).st_mtime_ns if transcript.exists() else None
        record("worker 重复运行不重复处理",
               code == 0 and after_bytes == before_bytes and after_mtime == before_mtime,
               f"返回码 {code}，内容变化={after_bytes != before_bytes}，"
               f"mtime 变化={after_mtime != before_mtime}")

        payload = read_json(job)
        payload["status"] = "processing"
        payload["started"] = 1.0
        write_json(job, payload)
        code, out, err = worker(data)
        status = read_json(job).get("status")
        record("worker 回收卡死的 processing 任务并重新完成",
               code == 0 and status == "done" and ("TRANSCRIBED" in out or "SKIPPED" in out),
               f"返回码 {code}，job status={status!r}，stdout={out.strip()!r}")

    with tempfile.TemporaryDirectory() as data:
        session_dir = Path(data) / DEVICE / "badsession"
        session_dir.mkdir(parents=True)
        (session_dir / "job.json").write_bytes(b"\x00\x01not json at all {{{")
        code, out, err = worker(data)
        record("worker 跳过无法解析的 job.json 并打印 SKIPPED",
               "SKIPPED" in out,
               f"返回码 {code}，stdout={out.strip()!r}，stderr={err.strip()!r}")


def check_extract():
    import store

    with tempfile.TemporaryDirectory() as data:
        code, out, err = extract(FIXTURE, data)
        extracted, added = counts(out)
        record("抽取学生对话样本得到 4 条",
               code == 0 and extracted == 4 and added == 4,
               f"返回码 {code}，extracted={extracted} added={added}，stderr={err.strip()!r}")

        memories = read_json(Path(data) / "memories" / f"{DEVICE}.json")["memories"]
        actual = [(memory["type"], memory["due"]) for memory in memories]
        record("抽取结果类型与 due 符合预期",
               actual == EXPECTED_ITEMS,
               f"实际 {actual!r}，预期 {EXPECTED_ITEMS!r}")

        code, out, err = extract(FIXTURE, data)
        extracted, added = counts(out)
        record("重跑抽取幂等 added=0",
               code == 0 and extracted == 4 and added == 0,
               f"返回码 {code}，extracted={extracted} added={added}，stderr={err.strip()!r}")

        hits = store.search(data, DEVICE, "动态规划")
        record("store.search 命中 1 条",
               len(hits) == 1,
               f"实际命中 {len(hits)} 条")

        memory_id = hits[0]["id"] if hits else read_json(
            Path(data) / "memories" / f"{DEVICE}.json")["memories"][0]["id"]
        updated = store.update_status(data, DEVICE, memory_id, "confirmed")
        persisted = [memory for memory in store.load(data, DEVICE)["memories"]
                     if memory["id"] == memory_id]
        record("store.update_status 改为 confirmed 成功",
               updated is not None and updated["status"] == "confirmed"
               and persisted and persisted[0]["status"] == "confirmed",
               f"返回值={updated!r}，落盘状态={persisted[0]['status'] if persisted else None!r}")

        try:
            store.update_status(data, DEVICE, memory_id, "bogus")
            record("store.update_status 非法状态抛 ValueError", False, "未抛出 ValueError")
        except ValueError:
            record("store.update_status 非法状态抛 ValueError", True)

        first = store.delete(data, DEVICE, memory_id)
        second = store.delete(data, DEVICE, memory_id)
        record("store.delete 首次 True、再次 False",
               first is True and second is False,
               f"首次返回 {first!r}，再次返回 {second!r}")

    with tempfile.TemporaryDirectory() as data:
        transcript = Path(data) / "negative_transcript.json"
        write_json(transcript, {
            "device": "ffffffffffff",
            "session": "f" * 24,
            "wav": "negative.wav",
            "seconds": 12.0,
            "backend": "fixture",
            "text": NEGATIVE_TEXT,
            "segments": [{"start": 0.0, "end": 12.0, "text": NEGATIVE_TEXT}],
        })
        code, out, err = extract(transcript, data)
        extracted, added = counts(out)
        record("负样本朗读文段零误报",
               code == 0 and extracted == 0 and added == 0,
               f"返回码 {code}，extracted={extracted} added={added}，stderr={err.strip()!r}")


def run_rules(text, session, now):
    """在进程内跑规则后端抽取一句话，返回 {"items": [...], "intents": [...]}。"""
    import extract

    return extract.extract_rules({"device": DEVICE, "session": session, "text": text,
                                  "segments": [{"start": 0.0, "end": 3.0, "text": text}]}, now=now)


def check_tasks():
    import store
    import tasks
    import timeparse

    now = datetime(2026, 12, 8, 9, 0, 0)  # 周二上午 9 点
    cases = [("周三", "2026-12-09T09:00:00"), ("下周三", "2026-12-16T09:00:00"),
             ("周五晚八点", "2026-12-11T20:00:00"), ("明天上午十点", "2026-12-09T10:00:00"),
             ("12月20号", "2026-12-20T09:00:00")]
    actual = [timeparse.parse_time(text, now) for text, _ in cases]
    record("中文时间解析成绝对时间（5 例）",
           actual == [expected for _, expected in cases],
           f"实际 {actual!r}，预期 {[expected for _, expected in cases]!r}")

    with tempfile.TemporaryDirectory() as data:
        added = store.append(data, DEVICE, run_rules("我周三交初稿", "a" * 24, now)["items"])
        task = added[0] if added else {}
        record("录音产生 1 条带稳定 ID 与绝对 due 的待办",
               len(added) == 1 and task.get("id", "").startswith("t_")
               and task.get("due") == "周三" and task.get("due_at") == "2026-12-09T09:00:00"
               and task.get("due_version") == 1,
               f"新增 {len(added)} 条，条目 {task!r}")

        again = store.append(data, DEVICE, run_rules("我周三交初稿", "b" * 24, now)["items"])
        record("同一句重复录音不新增任务",
               again == [] and len(tasks.list_tasks(data, DEVICE)) == 1,
               f"再次新增 {len(again)} 条，现有 {len(tasks.list_tasks(data, DEVICE))} 条")

        intents = run_rules("初稿改到周五晚八点", "c" * 24, now)["intents"]
        outcome = tasks.handle_intent(data, DEVICE, intents[0]) if intents else {}
        current = tasks.list_tasks(data, DEVICE)
        record("改期后仍只有 1 条待办、ID 不变、due 已更新",
               outcome.get("state") == "applied" and len(current) == 1
               and current[0]["id"] == task.get("id") and current[0]["due"] == "周五晚八点"
               and current[0]["due_at"] == "2026-12-11T20:00:00" and current[0]["due_version"] == 2,
               f"状态 {outcome.get('state')!r}，现有任务 {current!r}")

        record("基于旧 due 的提醒已失效（旧时间点不投递）",
               tasks.due_reminders(data, DEVICE, now=datetime(2026, 12, 9, 9, 0)) == []
               and tasks.due_reminders(data, DEVICE, now=datetime(2026, 12, 10, 9, 0)) == [],
               "旧时间点仍被投递")

        first = tasks.due_reminders(data, DEVICE, now=datetime(2026, 12, 11, 20, 0))
        second = tasks.due_reminders(data, DEVICE, now=datetime(2026, 12, 11, 20, 0))
        record("新 due 到点只投递一次",
               [item["id"] for item in first] == [task.get("id")] and second == [],
               f"首次 {[item['id'] for item in first]!r}，再次 {[item['id'] for item in second]!r}")

        edited = store.update_fields(data, DEVICE, task["id"], {"content": "我周三交初稿（终版）"})
        record("稳定 ID 不随内容修改变化",
               edited is not None and edited["id"] == task["id"]
               and store.get(data, DEVICE, task["id"])["content"] == "我周三交初稿（终版）",
               f"返回值 {edited!r}")

        owners = [item["owner"] for item in run_rules("这个交给李明", "d" * 24, now)["items"]]
        record("指派句的 owner 为具体人名",
               owners == ["李明"],
               f"实际 owner {owners!r}")

    with tempfile.TemporaryDirectory() as data:
        store.append(data, DEVICE, run_rules("我周三交初稿", "e" * 24, now)["items"])
        store.append(data, DEVICE, run_rules("我周五交初稿", "f" * 24, now)["items"])
        intents = run_rules("初稿改到下周一", "g" * 24, now)["intents"]
        outcome = tasks.handle_intent(data, DEVICE, intents[0]) if intents else {}
        request = outcome.get("request") or {}
        record("匹配不清进入待点选并带候选（任务未被改）",
               outcome.get("state") == "needs_choice" and len(request.get("candidates", [])) == 2
               and [item["due"] for item in tasks.list_tasks(data, DEVICE)] == ["周三", "周五"],
               f"状态 {outcome.get('state')!r}，候选 {request.get('candidates')!r}")

        candidates = request.get("candidates") or []
        resolved = (tasks.resolve_choice(data, DEVICE, request["id"], candidates[0]["task_id"])
                    if candidates else {})
        record("三键点选后改期落到被选中的任务",
               resolved.get("state") == "applied" and resolved["task"]["due"] == "下周一"
               and resolved["task"]["due_version"] == 2
               and tasks.list_requests(data, DEVICE, "needs_choice") == [],
               f"点选结果 {resolved!r}")

    with tempfile.TemporaryDirectory() as data:
        added = store.append(data, DEVICE, run_rules("我周三交初稿", "h" * 24, now)["items"])
        task = added[0] if added else {}
        store.update_status(data, DEVICE, task.get("id"), "done")
        again = store.append(data, DEVICE, run_rules("我周三交初稿", "i" * 24, now)["items"])
        record("已完成任务不参与判重（同一句能新建任务）",
               len(again) == 1 and again[0]["id"] != task.get("id")
               and len(store.load(data, DEVICE)["memories"]) == 2,
               f"再次新增 {len(again)} 条，条目 {again!r}")

    with tempfile.TemporaryDirectory() as data:
        added = store.append(data, DEVICE, run_rules("我周三交初稿", "j" * 24, now)["items"])
        task = added[0] if added else {}
        intents = run_rules("初稿改到2月30日", "k" * 24, now)["intents"]
        outcome = tasks.handle_intent(data, DEVICE, intents[0]) if intents else {}
        request = outcome.get("request") or {}
        current = store.get(data, DEVICE, task.get("id")) or {}
        record("新时间无法解析时不自动改期并标记 time_unrecognized",
               outcome.get("state") == "needs_choice" and request.get("time_unrecognized") is True
               and [item["task_id"] for item in request.get("candidates", [])] == [task.get("id")]
               and current.get("due") == "周三" and current.get("due_at") == "2026-12-09T09:00:00"
               and current.get("due_version") == 1
               and (current.get("reminder") or {}).get("state") == "armed",
               f"状态 {outcome.get('state')!r}，请求 {request!r}，任务 {current!r}")


def check_task_tests():
    code, out, err = run([sys.executable, "-m", "unittest", "test_tasks"], CLOUD)
    text = out + err
    ran = re.search(r"Ran (\d+) tests", text)
    record("任务模型 unittest 通过",
           code == 0 and ran and re.search(r"^OK\s*$", text, re.M),
           f"返回码 {code}，实际运行 {ran.group(1) if ran else '未知'} 项，"
           f"输出尾部 {text.strip().splitlines()[-3:]!r}")


def check_device_api_tests():
    code, out, err = run([sys.executable, "-m", "unittest", "test_device_api"], CLOUD)
    text = out + err
    ran = re.search(r"Ran (\d+) tests", text)
    ok = code == 0 and ran and ran.group(1) == "13" and re.search(r"^OK\s*$", text, re.M)
    record("设备接口 unittest 13 项通过",
           ok,
           f"返回码 {code}，实际运行 {ran.group(1) if ran else '未知'} 项，"
           f"输出尾部 {text.strip().splitlines()[-3:]!r}")


def main():
    print(f"阶段 0 回归验收：仓库 {REPO}", flush=True)
    if str(CLOUD) not in sys.path:
        sys.path.insert(0, str(CLOUD))
    check_repo()
    check_receiver()
    check_worker()
    check_extract()
    check_tasks()
    check_task_tests()
    check_device_api_tests()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"汇总：共 {len(RESULTS)} 项，通过 {passed} 项，失败 {failed} 项", flush=True)
    for name, ok, reason in RESULTS:
        if not ok:
            print(f"  未通过：{name} —— {reason}", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
