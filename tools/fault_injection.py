"""破坏性故障注入：在临时目录里用真实 receiver 进程跑灾难场景。

用法：
    python3 -m tools.fault_injection [--keep]

场景：
  1. finish 合成途中 kill -9        —— 重启后恢复/补齐，重发 finish 幂等
  2. 写盘失败（目录只读）+ 磁盘低水位 —— 不留下半截分片，恢复后可重传
  3. 系统时间回拨（数据时间戳在未来）—— 不误删、不丢提醒、事件游标不变
  4. events.jsonl 半行损坏          —— 坏行被隔离，后续事件照常追加

所有数据都在 tempfile.mkdtemp() 下，绝不读写仓库里的 data/。
每个场景最后打印一行 PASS/FAIL，结束时打印「场景 → 恢复结果 → 残留」表。
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "cloud"
sys.path.insert(0, str(CLOUD))
sys.path.insert(0, str(ROOT))

import backup  # noqa: E402
import events  # noqa: E402
import store  # noqa: E402
from tools.badge_sim import fixtures, protocol  # noqa: E402
from tools.badge_sim.badge import Badge  # noqa: E402

DAY = 86400


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Receiver:
    """真实 receiver 子进程；输出到临时目录，日志留在 <output>/receiver.log。"""

    def __init__(self, output, port=None, env=None):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.host = "127.0.0.1"
        self.port = port or free_port()
        self.env = dict(os.environ, **(env or {}))
        self.log_path = self.output / "receiver.log"
        self.proc = None
        self._log = None

    def start(self):
        self._log = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(CLOUD / "receiver.py"),
             "--bind", self.host, "--port", str(self.port), "--output", str(self.output)],
            cwd=str(ROOT), stdout=self._log, stderr=subprocess.STDOUT, text=True, env=self.env)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"receiver exited early rc={self.proc.returncode}")
            try:
                with socket.create_connection((self.host, self.port), timeout=0.5):
                    return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("receiver did not listen in time")

    @property
    def key(self):
        return (self.output / "receiver.key").read_text(encoding="ascii").strip()

    def kill9(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait(timeout=10)
        self._close_log()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._close_log()

    def _close_log(self):
        if self._log:
            self._log.close()
            self._log = None

    def log_text(self):
        return self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()
        return False


def http_get_json(port, path, key):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     headers={"X-Device-Key": key})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read())


def check_text(ok, detail=""):
    return {"ok": bool(ok), "detail": detail}


# ---------------------------------------------------------------- 场景 1


def scenario_kill_during_finish(work):
    output = work / "kill"
    steps, residuals = [], []
    receiver = Receiver(output)
    receiver.start()
    try:
        key = receiver.key
        badge = Badge(receiver.host, receiver.port, key)
        seeded = fixtures.seed(output, badge.device)
        payload = badge.poll().json()
        first = payload["confirm"][0]
        status, body = badge._act({"action": "confirm", "task_id": first["task_id"],
                                   "due_version": first["due_version"]})
        steps.append(check_text(status == 200 and body.get("state") == "confirmed",
                                f"前置：确认一条任务 HTTP {status}"))
        memories_before = {item["id"]: item.get("status")
                           for item in store.load(output, badge.device)["memories"]}
        events_before = len(events.load(output))

        upload = badge.upload(protocol.FRAMES_PER_SLICE * 150 / protocol.FRAMES_PER_SECOND)
        steps.append(check_text(upload["slices"] == 150, f"上传 {upload['slices']} 片"))

        def send_finish():
            try:
                badge.finish(upload["slices"], upload["frames"])
            except Exception:
                pass

        thread = threading.Thread(target=send_finish, daemon=True)
        thread.start()
        session = output / badge.device / badge.session
        caught = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if session.with_suffix(".part").exists() or session.with_suffix(".tmp").exists():
                caught = True
                break
            if (session.with_suffix(".wav").exists() and (session / "job.json").exists()):
                break
            time.sleep(0.002)
        receiver.kill9()
        thread.join(timeout=10)
        steps.append(check_text(True, "kill 命中合成窗口" if caught
                                else "kill 未命中窗口（finish 已先完成）"))

        restarted = Receiver(output, port=receiver.port)
        restarted.start()
        try:
            steps.append(check_text(True, f"重启恢复日志：{_recovery_lines(restarted.log_text())}"))
            jobs = list(output.glob("*/*/job.json"))
            steps.append(check_text(all(_json_ok(path) for path in jobs),
                                    f"重启后 job.json {len(jobs)} 个，全部可解析"))
            steps.append(check_text(not list(output.glob("*/*.tmp"))
                                    and not list(output.glob("*/*.part")),
                                    "无 .tmp/.part 残留"))

            again = Badge(restarted.host, restarted.port, restarted.key,
                          device=badge.device)
            again.session = badge.session
            finish = again.finish(upload["slices"], upload["frames"])
            steps.append(check_text(finish.status == 204, f"重发 finish HTTP {finish.status}"))
            wavs = list((output / badge.device).glob("*.wav"))
            pcm = list(session.glob("*.pcm"))
            jobs = list(output.glob("*/*/job.json"))
            steps.append(check_text(len(wavs) == 1 and not pcm and len(jobs) == 1
                                    and _wav_ok(wavs[0]) and _json_ok(jobs[0]),
                                    f"重发后 WAV {len(wavs)} 个、job {len(jobs)} 个、PCM {len(pcm)} 个"))

            memories_after = {item["id"]: item.get("status")
                              for item in store.load(output, badge.device)["memories"]}
            steps.append(check_text(memories_after == memories_before,
                                    f"记忆 {len(memories_after)} 条（含已确认状态）未丢"))
            steps.append(check_text(len(events.load(output)) == events_before,
                                    f"事件 {events_before} 条未变"))
            status, polled = http_get_json(restarted.port,
                                           f"/v1/device/{badge.device}/poll", restarted.key)
            steps.append(check_text(status == 200 and len(polled.get("confirm") or []) >= 1,
                                    f"重启后 poll HTTP {status}，confirm "
                                    f"{len(polled.get('confirm') or [])} 条"))
            residuals = [str(path.relative_to(output)) for path in output.rglob("*")
                         if path.suffix in (".tmp", ".part", ".pcm")]
        finally:
            restarted.stop()
        return _result("finish 合成途中 kill -9", steps, residuals)
    finally:
        receiver.stop()


def _recovery_lines(text):
    lines = [line.strip() for line in text.splitlines()
             if re.match(r"(RECOVERED|ADOPTED|DROPPED|PCM_DELETED)", line.strip())]
    return lines[-2:] or ["无（无需恢复）"]


# ---------------------------------------------------------------- 场景 2


def scenario_write_failure(work):
    output = work / "writefail"
    steps, residuals = [], []
    receiver = Receiver(output)
    receiver.start()
    try:
        badge = Badge(receiver.host, receiver.port, receiver.key)
        device = badge.device
        fixtures.seed(output, device)
        memories_before = len(store.load(output, device)["memories"])

        badge.upload_slice(0, 500)
        session = output / badge.device / badge.session
        os.chmod(session, 0o500)  # 目录只读：等价写盘失败（无 root 挂满 tmpfs 的替代）
        try:
            response = badge.client.upload_chunked(
                badge.slice_path(1), protocol.slice_payload(badge.device, badge.session, 1, 500))
        finally:
            os.chmod(session, 0o700)
        steps.append(check_text(response.status >= 500,
                                f"只读目录写入 HTTP {response.status}（期望 5xx）"))
        steps.append(check_text(not (session / "001.pcm").exists()
                                and not (session / "001.tmp").exists(),
                                "写失败的半截分片已清理"))

        retry = badge.upload_slice(1, 500)
        finish = badge.finish(2, 1000)
        steps.append(check_text(retry["status"] == 204 and finish.status == 204,
                                f"恢复写权限后重传 {retry['status']} / finish {finish.status}"))
        kept = len(store.load(output, badge.device)["memories"]) == memories_before
        steps.append(check_text(kept, f"记忆 {memories_before} 条未变"))
    finally:
        receiver.stop()

    # 磁盘低水位：新会话 503，已存在会话继续
    limited = Receiver(output, env={"ECHOCUE_MIN_FREE_BYTES": str(10 ** 18)})
    limited.start()
    try:
        fresh = Badge(limited.host, limited.port, limited.key)
        response = fresh.client.upload_chunked(
            fresh.slice_path(0), protocol.slice_payload(fresh.device, fresh.session, 0, 500))
        steps.append(check_text(response.status == 503,
                                f"低水位新会话 slice HTTP {response.status}（期望 503）"))
        finish = fresh.finish(1, 500)
        steps.append(check_text(finish.status == 503, f"低水位新会话 finish HTTP {finish.status}"))
        status, health = http_get_json(limited.port, "/healthz", "")
        steps.append(check_text(health.get("disk_low") is True and status == 200,
                                f"healthz status={health.get('status')} disk_low={health.get('disk_low')}"))
        old = Badge(limited.host, limited.port, limited.key, device=badge.device)
        old.session = badge.session
        steps.append(check_text(old.finish(2, 1000).status == 204,
                                "低水位下已发布会话 finish 仍 204"))
    finally:
        limited.stop()

    normal = Receiver(output, port=limited.port)
    normal.start()
    try:
        badge = Badge(normal.host, normal.port, normal.key)
        mem = store.load(output, device)["memories"]
        steps.append(check_text(len(mem) >= 1, f"重启后记忆可读 {len(mem)} 条"))
        ok = badge.upload_slice(0, 500)["status"] == 204 and badge.finish(1, 500).status == 204
        steps.append(check_text(ok, "水位恢复正常后新会话可上传并 finish"))
    finally:
        normal.stop()
    residuals = [str(path.relative_to(output)) for path in output.rglob("*")
                 if path.suffix in (".tmp", ".part")]
    return _result("写盘失败 + 磁盘低水位", steps, residuals)


# ---------------------------------------------------------------- 场景 3


def scenario_clock_rollback(work):
    output = work / "clock"
    steps, residuals = [], []
    receiver = Receiver(output)
    receiver.start()
    try:
        badge = Badge(receiver.host, receiver.port, receiver.key)
        fixtures.seed(output, badge.device)
        upload = badge.upload(60)
        steps.append(check_text(badge.finish(upload["slices"], upload["frames"]).status == 204,
                                "前置：完成一个会话"))
    finally:
        receiver.stop()

    future = time.time() + 30 * DAY
    session = output / badge.device / badge.session
    for path in (session / "job.json", session / "transcript.json"):
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for key in ("created", "finished", "last_failed_at"):
            if key in payload:
                payload[key] = future
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.utime(path, (future, future))
    wav = session.with_suffix(".wav")
    if wav.exists():
        os.utime(wav, (future, future))
    data = store.load(output, badge.device)
    for memory in data["memories"]:
        memory["created"] = future
        if memory.get("due_at") and memory.get("reminder", {}).get("state") == "armed":
            memory["due_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(future + DAY))
    store.save(output, badge.device, data)
    events_before = len(events.load(output))

    earlier = time.time()  # 回拨后的“现在”仍早于数据里的未来时间戳
    cleanup = subprocess.run(
        [sys.executable, str(CLOUD / "retention.py"), "--data", str(output),
         "--dry-run", "--now", str(earlier)],
        capture_output=True, text=True, cwd=str(ROOT))
    retention_line = next((line for line in cleanup.stdout.splitlines()
                           if line.startswith("RETENTION ")), "")
    steps.append(check_text("wav_deleted=0" in retention_line
                            and "transcript_deleted=0" in retention_line
                            and "memory_archived=0" in retention_line,
                            f"回拨后清理不误删：{retention_line or cleanup.stderr[-200:]}"))

    restarted = Receiver(output, port=receiver.port)
    restarted.start()
    try:
        status, health = http_get_json(restarted.port, "/healthz", "")
        steps.append(check_text(status == 200 and "uptime_seconds" in health,
                                f"重启后 healthz {health.get('status')}"))
        status, polled = http_get_json(restarted.port,
                                       f"/v1/device/{badge.device}/poll", restarted.key)
        reminders = polled.get("reminders") or []
        steps.append(check_text(status == 200 and not reminders,
                                f"未来 due 的提醒不误发（reminders={len(reminders)}）"))
        data = store.load(output, badge.device)
        armed = [item for item in data["memories"]
                 if (item.get("reminder") or {}).get("state") == "armed"]
        steps.append(check_text(bool(armed), f"提醒仍 armed {len(armed)} 条，没有丢"))
        steps.append(check_text(len(events.load(output)) == events_before,
                                f"事件 {events_before} 条，游标未受影响"))
        steps.append(check_text(len(data["memories"]) > 0,
                                f"记忆 {len(data['memories'])} 条可读"))
        residual_paths = [path for path in output.rglob("*")
                          if path.is_file() and path.stat().st_mtime > time.time() + DAY]
        residuals = [str(path.relative_to(output)) for path in residual_paths[:6]]
    finally:
        restarted.stop()
    return _result("系统时间回拨（数据时间戳在未来）", steps, residuals)


# ---------------------------------------------------------------- 场景 4


def scenario_events_half_line(work):
    output = work / "events"
    steps, residuals = [], []
    receiver = Receiver(output)
    receiver.start()
    try:
        badge = Badge(receiver.host, receiver.port, receiver.key)
        seeded = fixtures.seed(output, badge.device)
        payload = badge.poll().json()
        task = payload["confirm"][0]
        badge._act({"action": "confirm", "task_id": task["task_id"],
                    "due_version": task["due_version"]})
        valid_before = len(events.load(output))
    finally:
        receiver.stop()

    with (output / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"event_id": "e_corrupt", "type": "memory.added"')  # 半行，无换行

    restarted = Receiver(output, port=receiver.port)
    restarted.start()
    try:
        status, page = http_get_json(restarted.port, "/v1/events?cursor=0&limit=500",
                                     restarted.key)
        steps.append(check_text(status == 200 and len(page["events"]) == valid_before,
                                f"坏行被隔离：仍返回 {len(page['events'])}/{valid_before} 条"))
        steps.append(check_text(all(item.get("event_id") for item in page["events"]),
                                "返回的事件都带 event_id"))

        badge = Badge(restarted.host, restarted.port, restarted.key, device=badge.device)
        payload = badge.poll().json()
        second = payload["confirm"][0]
        status, body = badge._act({"action": "confirm", "task_id": second["task_id"],
                                   "due_version": second["due_version"]})
        steps.append(check_text(status == 200, f"坏行之后仍能写入新事件（confirm HTTP {status}）"))

        status, page = http_get_json(restarted.port,
                                     f"/v1/events?cursor={valid_before}&limit=10", restarted.key)
        steps.append(check_text(status == 200 and len(page["events"]) == 1,
                                f"游标 {valid_before} 起拿到 1 条新事件"))
        steps.append(check_text(len(events.load(output)) == valid_before + 1,
                                f"日志共 {valid_before + 1} 条有效事件"))
        raw = (output / "events.jsonl").read_text(encoding="utf-8")
        steps.append(check_text('"e_corrupt"' in raw,
                                "损坏行仍在文件里但被隔离（没有被当成有效事件）"))
        steps.append(check_text(len(store.load(output, badge.device)["memories"]) >= len(
            seeded["tasks"]), "记忆未受影响"))
        residuals = ["events.jsonl 中 1 行损坏半行（读取时跳过）"]
    finally:
        restarted.stop()
    return _result("events.jsonl 半行损坏", steps, residuals)


# ---------------------------------------------------------------- 工具


def _json_ok(path):
    try:
        json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return True
    except (OSError, ValueError):
        return False


def _wav_ok(path):
    try:
        with wave.open(str(path), "rb") as audio:
            return audio.getnframes() > 0
    except Exception:
        return False


def _result(name, steps, residuals):
    ok = all(step["ok"] for step in steps)
    recovery = "；".join(step["detail"] for step in steps)
    return {"name": name, "ok": ok, "recovery": recovery,
            "residual": "；".join(residuals) if residuals else "无"}


def print_table(results):
    print("\n场景 → 恢复结果 → 残留")
    print("=" * 100)
    for item in results:
        print(f"场景：{item['name']}")
        print(f"  结果：{'PASS' if item['ok'] else 'FAIL'}")
        print(f"  恢复：{item['recovery']}")
        print(f"  残留：{item['residual']}")
        print("-" * 100)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="保留临时数据目录供排查")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="echocue-faults-"))
    print(f"fault work dir: {work}", flush=True)
    scenarios = (scenario_kill_during_finish, scenario_write_failure,
                 scenario_clock_rollback, scenario_events_half_line)
    results = []
    try:
        for scenario in scenarios:
            try:
                results.append(scenario(work))
            except Exception as error:
                results.append({"name": scenario.__name__, "ok": False,
                                "recovery": f"脚本异常：{type(error).__name__}: {error}",
                                "residual": "-"})
            print(f"{results[-1]['name']}: {'PASS' if results[-1]['ok'] else 'FAIL'}",
                  flush=True)
    finally:
        print_table(results)
        if args.keep:
            print(f"保留临时目录：{work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
