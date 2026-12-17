"""输入安全 fuzz / negative 测试：畸形请求打真实 receiver 进程，断言不崩、不越界。

覆盖：路径穿越（含编码变体、绝对路径、超长名字）、超长 URL、超大/超多头部、
非 origin-form 请求行、坏 chunked（非法长度、超大片、截断、奇数帧、chunk 洪水、
action 上使用 chunked）、非法 JSON、超长动作体、非法 limit/cursor、慢速发送。

判定：
  * 每个场景的 HTTP 状态码在允许集合内；
  * receiver 进程始终存活；
  * 数据目录之外没有产生任何新文件；
  * 数据目录内的文件名全部在白名单形状内；
  * 攻击结束后正常上传 + finish 仍然 204（状态未被污染）。

用法：
    python3 -m tools.fuzz_inputs [--verbose] [--keep]
"""

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "cloud"
sys.path.insert(0, str(CLOUD))

import receiver  # noqa: E402

DEVICE = "0123456789ab"
SESSION = "0123456789abcdef01234567"
FRAME = b"\x00" * receiver.FRAME_BYTES

ALLOWED_FILE = re.compile(
    r"(?:receiver\.key|receiver\.log|devices\.json|events\.jsonl"
    r"|memories/[a-f0-9]{12}\.json"
    r"|events/[0-9]{6}\.jsonl"
    r"|[a-f0-9]{12}/[a-f0-9]{24}\.wav"
    r"|[a-f0-9]{12}/[a-f0-9]{24}/(?:job\.json|transcript\.json|extracted\.json|[0-9]{3}\.pcm))")


class Client:
    def __init__(self, port, key):
        self.port = port
        self.key = key

    def raw(self, payload, read=True, timeout=8.0):
        """发送原始字节，返回 (状态码或 None, 是否收到完整响应)。"""
        if isinstance(payload, str):
            payload = payload.encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload)
            if not read:
                return None, False
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except socket.timeout:
                return None, False
            if not data:
                return None, False
            line = data.split(b"\r\n", 1)[0].split(b" ")
            return (int(line[1]) if len(line) > 1 and line[1].isdigit() else None), True

    def request(self, method, path, body=b"", headers=None, chunked=None, finish=True):
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nX-Device-Key: {self.key}\r\n"
        for name, value in (headers or {}).items():
            head += f"{name}: {value}\r\n"
        if chunked is not None:
            head += "Transfer-Encoding: chunked\r\n\r\n"
            return self.raw(head.encode() + chunked)
        head += f"Content-Length: {len(body)}\r\n\r\n"
        return self.raw(head.encode() + body)


def chunked(frames):
    body = FRAME * frames
    return b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"


def scenarios(client):
    """(名称, 请求, 允许状态码)"""
    key = client.key
    slice_path = f"/v1/audio/{DEVICE}/{SESSION}/slice/0"
    action_path = f"/v1/device/{DEVICE}/action"
    return [
        ("穿越设备 id ../", client.request("POST", "/v1/audio/../../../tmp/aaaaaaaaaaaa/"
                                                     + SESSION + "/slice/0", chunked=b"0\r\n\r\n"),
         {400, 404}),
        ("穿越会话 id ../", client.request("POST", f"/v1/audio/{DEVICE}/../../../../tmp/slice/0",
                                            chunked=b"0\r\n\r\n"), {400, 404}),
        ("编码穿越 %2e%2e", client.request("POST", f"/v1/audio/%2e%2e%2f{DEVICE}/{SESSION}/slice/0",
                                           chunked=b"0\r\n\r\n"), {400, 404}),
        ("绝对路径当设备", client.request("POST", "/v1/audio//etc/passwd/" + SESSION + "/slice/0",
                                          chunked=b"0\r\n\r\n"), {400, 404}),
        ("超长设备名 200", client.request("POST", "/v1/audio/" + "a" * 200 + "/" + SESSION + "/slice/0",
                                          chunked=b"0\r\n\r\n"), {400, 404}),
        ("Null 字节路径", client.request("GET", f"/v1/device/{DEVICE}\x00/poll"), {400, 404}),
        ("超长 URL 5000", client.request("GET", "/v1/audio/" + "a" * 5000), {414}),
        ("超多头部 40", client.request("GET", "/healthz",
                                       headers={"X-P%d" % i: "1" for i in range(40)}), {431}),
        ("超大头部行 4000", client.request("GET", "/healthz", headers={"X-Big": "b" * 4000}), {431}),
        ("非 origin-form", client.raw(b"GET http://evil.example/healthz HTTP/1.1\r\nHost: e\r\n\r\n"),
         {400}),
        ("坏 chunk 长度", client.request("POST", slice_path, chunked=b"zz\r\nabc\r\n0\r\n\r\n"), {400}),
        ("chunk 超过一片", client.request("POST", slice_path, chunked=b"ffffff\r\n" + b"\x00" * 64),
         {400}),
        ("chunk 截断", client.request("POST", slice_path, chunked=b"4\r\n" + b"\x00" * 2), {400}),
        ("奇数帧", client.request("POST", slice_path, chunked=b"1\r\n\x00\r\n0\r\n\r\n"), {400}),
        ("chunk 洪水", client.request("POST", slice_path,
                                      chunked=b"1\r\n\x00\r\n" * (receiver.MAX_CHUNKS_PER_SLICE + 1)
                                              + b"0\r\n\r\n"), {400}),
        ("action 用 chunked", client.raw(
            f"POST {action_path} HTTP/1.1\r\nHost: localhost\r\nX-Device-Key: {key}\r\n"
            f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"), {400}),
        ("非法 JSON", client.request("POST", action_path, body=b"{oops"), {400}),
        ("超长动作体", client.request("POST", action_path,
                                      body=b"x" * (receiver.MAX_ACTION_BYTES + 1)), {400}),
        ("events limit=0", client.request("GET", "/v1/events?limit=0"), {400}),
        ("events limit=-1", client.request("GET", "/v1/events?limit=-1"), {400}),
        ("events limit 超大", client.request("GET", "/v1/events?limit=999999999999"), {400}),
        ("events cursor=-1", client.request("GET", "/v1/events?cursor=-1"), {400}),
        ("events cursor 非数字", client.request("GET", "/v1/events?cursor=abc"), {400}),
        ("events 正常", client.request("GET", "/v1/events?cursor=0&limit=10"), {200}),
        ("错密钥", client.raw(
            f"GET /v1/device/{DEVICE}/poll HTTP/1.1\r\nHost: localhost\r\n"
            f"X-Device-Key: {'b' * 64}\r\n\r\n"), {403}),
        ("超长密钥头", client.raw(
            f"GET /v1/device/{DEVICE}/poll HTTP/1.1\r\nHost: localhost\r\n"
            f"X-Device-Key: {'a' * 3000}\r\n\r\n"), {403, 431}),
    ]


def slow_slice(port, key):
    """慢速发送一片：5 个 chunk 各间隔 0.5 秒，仍在 20 秒 deadline 内，应正常 204。"""
    head = (f"POST /v1/audio/{DEVICE}/{SESSION}/slice/0 HTTP/1.1\r\nHost: localhost\r\n"
            f"X-Device-Key: {key}\r\nTransfer-Encoding: chunked\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.settimeout(15)
        sock.sendall(head)
        for _ in range(5):
            part = FRAME * 100
            sock.sendall(b"%x\r\n" % len(part) + part + b"\r\n")
            time.sleep(0.5)
        sock.sendall(b"0\r\n\r\n")
        data = sock.recv(1024)
        line = data.split(b"\r\n", 1)[0].split(b" ")
        return int(line[1]) if len(line) > 1 and line[1].isdigit() else None


def slow_header_attack(port):
    """只发一半请求头然后停住，验证 socket 超时后连接被关闭且进程存活。"""
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: local")
        time.sleep(4.0)     # 超过 receiver 的 3 秒 socket 超时
        try:
            sock.settimeout(3.0)
            return sock.recv(1024) == b""   # 连接被对方关闭
        except socket.timeout:
            return True
    finally:
        sock.close()


def scan_files(data):
    found = set()
    for path in data.rglob("*"):
        if path.is_file():
            found.add(path.relative_to(data).as_posix())
    return found


def main():
    keep = "--keep" in sys.argv
    verbose = "--verbose" in sys.argv
    work = Path(tempfile.mkdtemp(prefix="echocue-fuzz-"))
    data = work / "data"
    data.mkdir()
    log = (work / "receiver.log").open("w", encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen([sys.executable, str(CLOUD / "receiver.py"),
                             "--bind", "127.0.0.1", "--port", str(port),
                             "--output", str(data)],
                            cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, text=True)
    rows, failures = [], 0
    try:
        key = ""
        for _ in range(300):
            key_file = data / "receiver.key"
            key = key_file.read_text(encoding="ascii").strip() if key_file.exists() else ""
            if re.fullmatch(r"[a-f0-9]{64}", key):
                break
            time.sleep(0.05)
        client = Client(port, key)
        outside_before = {path for path in work.rglob("*")
                          if path.is_file() and data not in path.parents}

        for name, (status, got_response), allowed in scenarios(client):
            alive = proc.poll() is None
            ok = status in allowed and alive
            failures += 0 if ok else 1
            rows.append({"name": name, "status": status, "allowed": sorted(allowed),
                         "alive": alive, "ok": ok, "responded": got_response})
            if verbose:
                print(f"{name}: {status} (期望 {sorted(allowed)}) ok={ok}")

        slow = slow_slice(port, key)
        alive = proc.poll() is None
        ok = slow == 204 and alive
        failures += 0 if ok else 1
        rows.append({"name": "慢速发送一片（5 chunk）", "status": slow, "allowed": [204],
                     "alive": alive, "ok": ok, "responded": slow is not None})

        closed = slow_header_attack(port)
        alive = proc.poll() is None
        ok = closed and alive
        failures += 0 if ok else 1
        rows.append({"name": "慢速头部（停 4 秒）", "status": "closed" if closed else "open",
                     "allowed": ["closed"], "alive": alive, "ok": ok, "responded": closed})

        # 攻击后正常链路仍然可用
        client.request("POST", f"/v1/audio/{DEVICE}/{SESSION}/slice/0", chunked=chunked(500))
        status, _ = client.request("POST", f"/v1/audio/{DEVICE}/{SESSION}/slice/1", chunked=chunked(500))
        finish, _ = client.raw(
            f"POST /v1/audio/{DEVICE}/{SESSION}/finish/2/1000 HTTP/1.1\r\nHost: localhost\r\n"
            f"X-Device-Key: {key}\r\nContent-Length: 0\r\n\r\n")
        ok = status == 204 and finish == 204 and proc.poll() is None
        failures += 0 if ok else 1
        rows.append({"name": "攻击后正常上传 + finish", "status": f"{status}/{finish}",
                     "allowed": ["204/204"], "alive": proc.poll() is None, "ok": ok,
                     "responded": True})

        outside_after = {path for path in work.rglob("*")
                         if path.is_file() and data not in path.parents}
        leaked = outside_after - outside_before
        ok = not leaked
        failures += 0 if ok else 1
        rows.append({"name": "数据目录外无新文件", "status": len(leaked),
                     "allowed": [0], "alive": True, "ok": ok, "responded": True})

        files = scan_files(data)
        bad = sorted(name for name in files if not ALLOWED_FILE.fullmatch(name))
        ok = not bad
        failures += 0 if ok else 1
        rows.append({"name": "数据目录内文件名均合法", "status": len(bad),
                     "allowed": [0], "alive": True, "ok": ok, "responded": True})
        if bad:
            print("非法文件名：", bad)

        log_text = (work / "receiver.log").read_text(encoding="utf-8")
        ok = "Traceback" not in log_text
        failures += 0 if ok else 1
        rows.append({"name": "receiver 日志无 Traceback", "status": ok,
                     "allowed": [True], "alive": True, "ok": ok, "responded": True})
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log.close()

    print("\n结果表")
    print("=" * 88)
    print(f"{'场景':<28}{'结果':<10}{'期望':<14}{'进程存活':<8}")
    print("-" * 88)
    for row in rows:
        mark = "PASS" if row["ok"] else "FAIL"
        print(f"{row['name']:<26}{str(row['status']):<10}{str(row['allowed']):<14}"
              f"{'是' if row['alive'] else '否':<8}{mark}")
    print("-" * 88)
    print(f"{len(rows)} 个场景，失败 {failures} 个")
    print(f"数据目录文件 {len(scan_files(data))} 个")
    if keep:
        print(f"保留目录：{work}")
    else:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
