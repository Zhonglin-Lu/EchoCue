"""按真实报文收发的 HTTP 客户端，可注入固定延迟、慢速限流与中途断链。

报文层面刻意贴合固件（firmware/sales_audio/main/upload.c）：
  * 分片上传用 Transfer-Encoding: chunked，每帧一个 chunk（0x280\\r\\n + 640 字节 + \\r\\n），
    末尾发 0\\r\\n\\r\\n；不设 Content-Length。
  * finish 用 Content-Length: 0 且不带 Transfer-Encoding（receiver 会显式检查）。
"""

import json
import socket
import struct
import time
from dataclasses import dataclass

from . import protocol


class NetworkDown(RuntimeError):
    """模拟「完全没网」：连接在建立前就失败，等价于 no route to host。"""


class UploadDropped(RuntimeError):
    """模拟链路在发送途中断开：对端收不到收尾的 0 块。"""


@dataclass
class FaultProfile:
    """网络故障注入参数。

    latency_ms         每个请求建立前固定 sleep 的毫秒数
    throttle_bps       上传限速（字节/秒），0 表示不限速
    drop_after_bytes   本会话累计上传到该字节数时断链一次，并在断链后进入 outage_seconds 的断网
    outage_seconds     断网持续时长；期间所有请求立即失败
    """

    latency_ms: float = 0.0
    throttle_bps: int = 0
    drop_after_bytes: int = 0
    outage_seconds: float = 0.0

    def __post_init__(self):
        self.drop_armed = self.drop_after_bytes > 0
        self.blackout_until = 0.0
        self.total_bytes = 0
        self.dropped_at = None

    def active(self):
        return time.monotonic() < self.blackout_until

    def enter_outage(self, seconds):
        self.blackout_until = time.monotonic() + max(0.0, float(seconds))

    def trip(self):
        """断链：只触发一次，随后按配置进入断网窗口。"""
        self.drop_armed = False
        self.dropped_at = time.monotonic()
        if self.outage_seconds:
            self.enter_outage(self.outage_seconds)


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes
    elapsed: float
    send_error: str = None      # 发送途中被对端关连接时记录原因，响应本身仍可能读到

    def json(self):
        if not self.body:
            return None
        try:
            return json.loads(self.body.decode("utf-8"))
        except ValueError:
            return {"raw": self.body.decode("utf-8", "replace")}


class HttpClient:
    def __init__(self, host, port, key, faults=None):
        self.host = host
        self.port = port
        self.key = key
        self.faults = faults if faults is not None else FaultProfile()

    # ---------- 连接与报文 ----------

    def _connect(self, timeout):
        if self.faults.active():
            raise NetworkDown("simulated blackout: no route")
        if self.faults.latency_ms:
            time.sleep(self.faults.latency_ms / 1000.0)
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(timeout)
        return sock

    def _head(self, method, path, headers):
        lines = [f"{method} {path} HTTP/1.1",
                 f"Host: {self.host}:{self.port}",
                 f"X-Device-Key: {self.key}"]
        lines.extend(f"{name}: {value}" for name, value in headers.items())
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    @staticmethod
    def _read(sock, started):
        stream = sock.makefile("rb")
        try:
            status_line = stream.readline()
            if not status_line:
                raise ConnectionError("empty response (peer closed early)")
            parts = status_line.split(b" ", 2)
            status = int(parts[1])
            headers = {}
            while True:
                line = stream.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            body = stream.read(length) if length else b""
            return Response(status, headers, body, time.monotonic() - started)
        finally:
            stream.close()

    def request(self, method, path, body=None, headers=None, timeout=10.0):
        """普通请求（poll / action / finish）：整包一次发完再读响应。"""
        started = time.monotonic()
        sock = self._connect(timeout)
        try:
            head_headers = dict(headers or {})
            if body is not None:
                head_headers["Content-Length"] = str(len(body))
            sock.sendall(self._head(method, path, head_headers) + (body or b""))
            return self._read(sock, started)
        finally:
            sock.close()

    def upload_chunked(self, path, payload, timeout=30.0, frame_bytes=protocol.FRAME_BYTES):
        """chunked 分片上传：逐帧发送，可限速，可在指定字节处断链。"""
        started = time.monotonic()
        sock = self._connect(timeout)
        sent = 0
        send_error = None
        try:
            head = self._head("POST", path, {"Content-Type": "application/octet-stream",
                                             "Transfer-Encoding": "chunked"})
            sock.sendall(head)
            try:
                for frame in protocol.payload_frames(payload, frame_bytes):
                    if self.faults.active():
                        raise UploadDropped("blackout while sending slice")
                    if self.faults.drop_armed and \
                            self.faults.total_bytes + len(frame) > self.faults.drop_after_bytes:
                        self.faults.trip()
                        raise UploadDropped(
                            f"link dropped after {self.faults.total_bytes} bytes "
                            f"(slice-in-flight had sent {sent} bytes)")
                    sock.sendall(b"%x\r\n" % len(frame) + frame + b"\r\n")
                    sent += len(frame)
                    self.faults.total_bytes += len(frame)
                    self._pace(started, sent)
                sock.sendall(b"0\r\n\r\n")
            except OSError as error:
                # 服务端可能已经回了 4xx 并关连接（例如分片序号越界），先尝试把响应读回来
                send_error = f"{type(error).__name__}: {error}"
            if send_error is not None:
                try:
                    response = self._read(sock, started)
                except OSError:
                    raise OSError(send_error) from None
                response.send_error = send_error
                return response
            return self._read(sock, started)
        finally:
            sock.close()

    def _pace(self, started, sent):
        rate = self.faults.throttle_bps
        if not rate:
            return
        delay = sent / float(rate) - (time.monotonic() - started)
        if delay > 0:
            time.sleep(delay)

    def abandon(self, path, timeout=5.0, settle=0.0):
        """发出请求后立刻 RST 断开：让服务端写响应时真正遇到 BrokenPipe。"""
        sock = self._connect(timeout)
        try:
            sock.sendall(self._head("GET", path, {}))
            if settle:
                time.sleep(settle)
            # SO_LINGER(1,0) 关闭时发 RST，而不是等缓冲区正常 FIN。
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                            struct.pack("ii", 1, 0))
        finally:
            sock.close()
