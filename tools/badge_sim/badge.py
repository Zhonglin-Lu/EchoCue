"""模拟工卡：上传、轮询与三键动作，全部走真实 HTTP 报文。

与真机一致的行为：
  * 会话开始时生成 24 位十六进制 session，按 500 帧一片切分上传，最后一片可为半片；
  * 上传失败（连接失败/中途断开）按退避重传同一片，序号不变；
  * 轮询拿到 confirm / requests / reminders 后按三键语义回 action，并维护本地 due_version，
    本地版本比提醒版本新时直接丢弃该提醒（receiver.py 文档要求的过期提醒约定）。
"""

import json
import time

from . import protocol
from .transport import FaultProfile, HttpClient, NetworkDown, UploadDropped


class UploadError(RuntimeError):
    pass


class Badge:
    def __init__(self, host, port, key, device=None, faults=None):
        self.device = device or protocol.new_device_id()
        self.session = protocol.new_session_id()
        self.client = HttpClient(host, port, key, faults if faults is not None else FaultProfile())
        self.versions = {}          # 设备侧已知 due_version
        self.fired = set()          # (task_id, due_version) 已响过，模拟 TODO_MAX_FIRED
        self.events = []            # 供报告引用的时间线

    # ---------- 音频上传 ----------

    @property
    def faults(self):
        """网络故障配置（与 HttpClient 共用同一个 FaultProfile）。"""
        return self.client.faults

    def rotate_session(self):
        self.session = protocol.new_session_id()
        return self.session

    def slice_path(self, seq):
        return f"/v1/audio/{self.device}/{self.session}/slice/{seq}"

    def upload_slice(self, seq, frames, retries=0, retry_window_s=0.0,
                     backoff=(0.2, 0.5, 1.0), timeout=30.0):
        """上传单片；网络类错误按退避重传同一序号，HTTP 4xx 直接失败。"""
        payload = protocol.slice_payload(self.device, self.session, seq, frames)
        started = time.monotonic()
        first_failure = None
        attempts, failures = 0, []
        while True:
            attempts += 1
            try:
                response = self.client.upload_chunked(self.slice_path(seq), payload, timeout=timeout)
            except (NetworkDown, UploadDropped, OSError) as error:
                failures.append({"attempt": attempts, "at": round(time.time(), 3),
                                 "error": f"{type(error).__name__}: {error}"})
                self.events.append({"kind": "upload_error", "seq": seq, "attempt": attempts,
                                    "at": round(time.time(), 3),
                                    "error": f"{type(error).__name__}: {error}"})
                if first_failure is None:
                    first_failure = time.monotonic()
                if not self._retry_allowed(attempts, first_failure, retries, retry_window_s):
                    raise UploadError(
                        f"slice {seq} failed after {attempts} attempts: "
                        f"{type(error).__name__}: {error}") from error
                time.sleep(backoff[min(attempts - 1, len(backoff) - 1)])
                continue
            if response.status == 204:
                return {"seq": seq, "frames": frames, "status": 204, "attempts": attempts,
                        "seconds": round(time.monotonic() - started, 3),
                        "at": round(time.time(), 3), "failures": failures}
            raise UploadError(f"slice {seq}: HTTP {response.status} after {attempts} attempts"
                              + (f" ({response.send_error})" if response.send_error else ""))

    @staticmethod
    def _retry_allowed(attempts, first_failure, retries, window):
        if retries and attempts > retries:
            return False
        if window and time.monotonic() - first_failure > window:
            return False
        return bool(retries or window)

    def upload(self, seconds, per_slice=protocol.FRAMES_PER_SLICE, retries=0,
               retry_window_s=0.0, backoff=(0.2, 0.5, 1.0), timeout=30.0, progress=None):
        """上传一段时长：返回结构化报告（片数、字节、耗时、重传次数、逐片明细）。"""
        frames = protocol.frame_count(seconds)
        plan = protocol.slice_plan(frames, per_slice)
        started = time.monotonic()
        detail = []
        for seq, count in plan:
            record = self.upload_slice(seq, count, retries=retries,
                                       retry_window_s=retry_window_s,
                                       backoff=backoff, timeout=timeout)
            detail.append(record)
            if progress:
                progress(record)
        elapsed = time.monotonic() - started
        sent = sum(item["frames"] for item in detail) * protocol.FRAME_BYTES
        return {
            "device": self.device, "session": self.session,
            "frames": frames, "slices": len(plan), "frames_per_slice": per_slice,
            "bytes": sent, "audio_seconds": round(frames / protocol.FRAMES_PER_SECOND, 3),
            "elapsed": round(elapsed, 3),
            "throughput_bytes_per_s": round(sent / elapsed, 1) if elapsed else None,
            "realtime_factor": round(elapsed / (frames / protocol.FRAMES_PER_SECOND), 4),
            "retry_count": sum(len(item["failures"]) for item in detail),
            "slice_detail": detail,
        }

    def finish(self, count, frames, timeout=120.0):
        return self.client.request(
            "POST", f"/v1/audio/{self.device}/{self.session}/finish/{count}/{frames}",
            body=b"", timeout=timeout)

    # ---------- 设备轮询与动作 ----------

    def poll(self, timeout=10.0):
        return self.client.request("GET", f"/v1/device/{self.device}/poll", timeout=timeout)

    def action(self, payload, timeout=10.0):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.client.request("POST", f"/v1/device/{self.device}/action", body=body,
                                   headers={"Content-Type": "application/json"}, timeout=timeout)

    def _act(self, payload):
        response = self.action(payload)
        return response.status, response.json()

    def abandon_poll(self):
        """发一次 poll 但立即断开，模拟设备在读响应前掉线。"""
        self.client.abandon(f"/v1/device/{self.device}/poll")

    def poll_round(self, confirm=True, choose=True, dismiss=False, ack=True, timeout=10.0):
        """一轮 poll + 三键动作，返回 (本轮事件, 原始响应)。"""
        response = self.poll(timeout=timeout)
        payload = response.json() or {}
        record = {"now": payload.get("now"), "confirm": [], "requests": [], "reminders": []}
        for item in payload.get("confirm") or []:
            entry = {"task_id": item["task_id"], "due_version": item.get("due_version")}
            if confirm:
                status, body = self._act({"action": "confirm", "task_id": item["task_id"],
                                          "due_version": item.get("due_version")})
                entry.update({"action": "confirm", "status": status,
                              "state": (body or {}).get("state")})
                if status == 200:
                    self.versions[item["task_id"]] = item.get("due_version")
            record["confirm"].append(entry)
        for item in payload.get("requests") or []:
            candidates = item.get("candidates") or []
            entry = {"request_id": item["request_id"],
                     "candidates": [candidate["task_id"] for candidate in candidates]}
            if dismiss:
                status, body = self._act({"action": "dismiss_request",
                                          "request_id": item["request_id"]})
                entry.update({"action": "dismiss_request", "status": status,
                              "state": (body or {}).get("state")})
            elif choose and candidates:
                target = candidates[0]["task_id"]
                status, body = self._act({"action": "choose", "request_id": item["request_id"],
                                          "task_id": target})
                entry.update({"action": "choose", "task_id": target, "status": status,
                              "state": (body or {}).get("state"),
                              "due_version": (body or {}).get("due_version")})
                if status == 200 and body:
                    self.versions[target] = body.get("due_version")
            record["requests"].append(entry)
        for item in payload.get("reminders") or []:
            task_id, version = item["task_id"], item.get("due_version")
            local = self.versions.get(task_id)
            key = (task_id, version)
            entry = {"task_id": task_id, "due_version": version, "local_version": local}
            if local is not None and local > version:
                entry["action"] = "discard_stale"
            elif key in self.fired:
                # 设备侧 TODO_MAX_FIRED：同一 due_version 已经响过，重复响应不再响铃。
                entry["action"] = "duplicate_suppressed"
            elif ack:
                status, body = self._act({"action": "ack_reminder", "task_id": task_id,
                                          "due_version": version})
                entry.update({"action": "ack_reminder", "status": status,
                              "state": (body or {}).get("state")})
                if status == 200:
                    self.fired.add(key)
            record["reminders"].append(entry)
        return record, payload

    def poll_timeline(self, seconds, interval=0.5, stop=None):
        """持续轮询并记录每次延迟/失败，用于观察上传与 finish 期间的设备侧体验。"""
        samples, started = [], time.monotonic()
        while time.monotonic() - started < seconds and not (stop and stop.is_set()):
            began = time.monotonic()
            try:
                response = self.poll()
                samples.append({"ok": response.status == 200,
                                "status": response.status,
                                "seconds": round(time.monotonic() - began, 4)})
            except (NetworkDown, OSError) as error:
                samples.append({"ok": False, "status": None,
                                "seconds": round(time.monotonic() - began, 4),
                                "error": type(error).__name__})
            time.sleep(interval)
        return samples
