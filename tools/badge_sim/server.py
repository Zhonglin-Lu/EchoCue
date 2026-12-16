"""启动/停止真实 receiver 进程，并调用 asr_worker（stub 后端）。

被测对象始终是 cloud/receiver.py 与 cloud/asr_worker.py 本体，模拟器只当客户端；
不复制、不改写生产代码，也不使用 unittest 的进程内桩。
"""

import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLOUD = ROOT / "cloud"


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ReceiverProcess:
    """receiver.py 子进程；日志落在 <output>/receiver.log。"""

    def __init__(self, output, port=None, ready_timeout=15.0):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.host = "127.0.0.1"
        self.port = port or free_port()
        self.ready_timeout = ready_timeout
        self.log_path = self.output / "receiver.log"
        self.command = [sys.executable, str(CLOUD / "receiver.py"),
                        "--bind", self.host, "--port", str(self.port),
                        "--output", str(self.output)]
        self.proc = None
        self._log = None

    def __enter__(self):
        self._log = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(self.command, cwd=str(ROOT), stdout=self._log,
                                     stderr=subprocess.STDOUT, text=True)
        self.wait_ready()
        return self

    def wait_ready(self):
        deadline = time.monotonic() + self.ready_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"receiver exited early (rc={self.proc.returncode}): "
                                   f"{self.log_text()}")
            try:
                with socket.create_connection((self.host, self.port), timeout=0.5):
                    return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"receiver did not listen on {self.host}:{self.port} "
                           f"within {self.ready_timeout}s")

    @property
    def key(self):
        return (self.output / "receiver.key").read_text(encoding="ascii").strip()

    def log_text(self):
        return self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""

    def __exit__(self, *_):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log:
            self._log.close()
        return False


def run_asr(output, backend="stub", timeout=300):
    """跑一次 asr_worker；stub 后端只校验流水线，不产生任何转写内容。"""
    command = [sys.executable, str(CLOUD / "asr_worker.py"), "--data", str(output),
               "--backend", backend, "--once"]
    done = subprocess.run(command, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)
    return {"command": command, "returncode": done.returncode,
            "stdout": done.stdout.strip(), "stderr": done.stderr.strip()}
