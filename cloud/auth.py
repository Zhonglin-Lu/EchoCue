"""设备凭据：共享密钥 / 逐设备密钥两种模式 + 可选请求签名。

默认（什么都不配置，与升级前完全一致）：
  ECHOCUE_AUTH_MODE=shared       所有设备共用 receiver.key；
  ECHOCUE_REQUIRE_SIGNATURE=0    不校验签名，未签名请求照常放行。

逐设备模式：
  ECHOCUE_AUTH_MODE=device       按 <output>/devices.json 校验 X-Device-Key；
                                 未登记或 enabled=false 的设备一律 403。
                                 共享密钥在该模式下不再能访问设备接口。

签名（可选，默认关；开启后未签名请求 401）：
  ECHOCUE_REQUIRE_SIGNATURE=1
  请求头：
    X-Device-Key:        <共享密钥或该设备密钥>
    X-Device-Timestamp:  <epoch 秒，十进制整数>
    X-Device-Signature:  <HMAC-SHA256 十六进制>
  待签字符串（UTF-8，换行分隔，行尾不加换行）：
    METHOD \n PATH \n BODY_SHA256 \n TIMESTAMP
    BODY_SHA256 是请求体原始字节的 SHA-256 十六进制；GET/空体用空字节的 SHA-256。
    PATH 是 URL 路径，不含查询串。
    HMAC key：逐设备模式用该设备密钥，共享模式用共享密钥。
  ECHOCUE_SIGNATURE_WINDOW_SECONDS=300   时间窗（双向，防重放）
  ECHOCUE_REPLAY_CACHE_SIZE=2048         每设备签名缓存上限（FIFO 淘汰）
  ECHOCUE_DEVICES_FILE=<path>            覆盖 devices.json 位置

401 错误码（响应体 {"error": ..., "code": ...}）：
  auth.signature_required  缺 X-Device-Timestamp / X-Device-Signature
  auth.bad_timestamp       时间戳不是整数
  auth.stale_timestamp     超出时间窗（含时钟过快）
  auth.bad_signature       签名不匹配
  auth.replay              同一签名重复出现

devices.json 格式（权限 0600，严禁入库）：
  {"devices": {"0123456789ab": {"key": "<64 位十六进制>", "enabled": true,
                                "created": 1796000000.0}}}
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path

KEY_PATTERN = re.compile(r"[a-f0-9]{64}")
DEVICE_PATTERN = re.compile(r"[a-f0-9]{12}")
SIGNATURE_PATTERN = re.compile(r"[a-f0-9]{64}")
MODES = ("shared", "device")

MODE_ENV = "ECHOCUE_AUTH_MODE"
SIGNATURE_ENV = "ECHOCUE_REQUIRE_SIGNATURE"
WINDOW_ENV = "ECHOCUE_SIGNATURE_WINDOW_SECONDS"
CACHE_ENV = "ECHOCUE_REPLAY_CACHE_SIZE"
DEVICES_ENV = "ECHOCUE_DEVICES_FILE"

DEFAULT_MODE = "shared"
DEFAULT_WINDOW_SECONDS = 300
DEFAULT_REPLAY_CAPACITY = 2048

CODE_REQUIRED = "auth.signature_required"
CODE_BAD_TIMESTAMP = "auth.bad_timestamp"
CODE_STALE = "auth.stale_timestamp"
CODE_BAD_SIGNATURE = "auth.bad_signature"
CODE_REPLAY = "auth.replay"


def canonical(method, path, body, timestamp):
    """待签字符串：METHOD \\n PATH \\n BODY_SHA256 \\n TIMESTAMP。"""
    digest = hashlib.sha256(body or b"").hexdigest()
    return f"{method.upper()}\n{path}\n{digest}\n{timestamp}".encode("utf-8")


def sign(secret, method, path, body, timestamp):
    """给文档与测试用的签名实现；服务端校验用同一套字符串。"""
    return hmac.new(secret.encode("utf-8"), canonical(method, path, body, timestamp),
                    hashlib.sha256).hexdigest()


class DeviceTable:
    """devices.json 的只读视图；文件变化时按 mtime 重新加载。"""

    def __init__(self, path):
        self.path = Path(path)
        self._devices = {}
        self._stamp = None

    def load(self):
        try:
            stat = self.path.stat()
        except OSError:
            self._devices, self._stamp = {}, None
            return self._devices
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return self._devices
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            # 坏文件不覆盖上一份有效表，避免手误把全部设备锁在门外
            print(f"WARNING invalid devices file {self.path}", flush=True)
            return self._devices
        devices = payload.get("devices") if isinstance(payload, dict) else None
        self._devices = ({str(device): entry for device, entry in devices.items()
                          if isinstance(entry, dict)} if isinstance(devices, dict) else {})
        self._stamp = stamp
        return self._devices

    def key_for(self, device):
        entry = self.load().get(device or "")
        if not entry or entry.get("enabled") is False:
            return None
        key = entry.get("key")
        return key if isinstance(key, str) and KEY_PATTERN.fullmatch(key) else None


class ReplayCache:
    """按设备隔离的签名缓存；超过上限 FIFO 淘汰，防止内存无限增长。"""

    def __init__(self, capacity=DEFAULT_REPLAY_CAPACITY):
        self.capacity = max(1, int(capacity))
        self.lock = threading.Lock()
        self.seen = {}

    def add(self, device, signature, now, window):
        """首次出现返回 True；重复（时间窗内）返回 False。"""
        moment = float(now)
        with self.lock:
            entries = self.seen.setdefault(device, OrderedDict())
            for key, expiry in list(entries.items()):
                if expiry < moment:
                    del entries[key]
            if signature in entries:
                return False
            entries[signature] = moment + float(window)
            while len(entries) > self.capacity:
                entries.popitem(last=False)
            return True

    def size(self, device):
        with self.lock:
            return len(self.seen.get(device) or {})


class Credentials:
    """一次鉴权所需的全部配置与状态。"""

    def __init__(self, shared_key, devices_path, mode=DEFAULT_MODE,
                 require_signature=False, window_seconds=DEFAULT_WINDOW_SECONDS,
                 replay_capacity=DEFAULT_REPLAY_CAPACITY, now=None):
        self.shared_key = shared_key
        self.mode = mode if mode in MODES else DEFAULT_MODE
        self.require_signature = bool(require_signature)
        self.window_seconds = max(1.0, float(window_seconds))
        self.devices = DeviceTable(devices_path)
        self.replays = ReplayCache(replay_capacity)
        self.clock = now or time.time

    def secret_for(self, device):
        if self.mode == "device":
            return self.devices.key_for(device) if device else None
        return self.shared_key

    def verify_key(self, device, presented):
        secret = self.secret_for(device)
        if not secret or not isinstance(presented, str):
            return False
        return bool(KEY_PATTERN.fullmatch(presented)) and hmac.compare_digest(presented, secret)

    def verify_signature(self, device, method, path, body, timestamp, signature, now=None):
        """返回 (是否通过, 错误码)。"""
        if not self.require_signature:
            return True, ""
        if not timestamp or not signature:
            return False, CODE_REQUIRED
        try:
            stamp = int(str(timestamp).strip())
        except (TypeError, ValueError):
            return False, CODE_BAD_TIMESTAMP
        moment = self.clock() if now is None else float(now)
        if abs(moment - stamp) > self.window_seconds:
            return False, CODE_STALE
        secret = self.secret_for(device)
        if not secret:
            return False, CODE_BAD_SIGNATURE
        presented = str(signature).strip().lower()
        if not SIGNATURE_PATTERN.fullmatch(presented):
            return False, CODE_BAD_SIGNATURE
        expected = sign(secret, method, path, body or b"", stamp)
        if not hmac.compare_digest(expected, presented):
            return False, CODE_BAD_SIGNATURE
        if not self.replays.add(device or "-", presented, moment, self.window_seconds):
            return False, CODE_REPLAY
        return True, ""


def _env_int(name, default, minimum=1):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"WARNING invalid {name}={raw!r}; using {default}", flush=True)
        return default
    if value < minimum:
        print(f"WARNING {name}={raw!r} below {minimum}; using {default}", flush=True)
        return default
    return value


def _env_flag(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def credentials_from_env(shared_key, output):
    mode = (os.environ.get(MODE_ENV) or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        print(f"WARNING invalid {MODE_ENV}={mode!r}; using {DEFAULT_MODE}", flush=True)
        mode = DEFAULT_MODE
    path = os.environ.get(DEVICES_ENV) or (Path(output) / "devices.json")
    return Credentials(shared_key, path, mode=mode,
                       require_signature=_env_flag(SIGNATURE_ENV, False),
                       window_seconds=_env_int(WINDOW_ENV, DEFAULT_WINDOW_SECONDS),
                       replay_capacity=_env_int(CACHE_ENV, DEFAULT_REPLAY_CAPACITY))


def load_devices(path):
    table = DeviceTable(path)
    return table.load()


def save_devices(path, devices):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated": time.time(), "devices": devices}
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(pending, 0o600)
    except OSError:
        pass
    pending.replace(path)


def add_device(path, device, key=None, force=False):
    """登记一个设备密钥；已存在且非 force 时报错，返回写入的密钥。"""
    if not DEVICE_PATTERN.fullmatch(device):
        raise ValueError("device id must be 12 lowercase hex characters")
    devices = dict(load_devices(path))
    if device in devices and not force:
        raise ValueError(f"device already registered: {device}")
    secret = key or secrets.token_hex(32)
    if not KEY_PATTERN.fullmatch(secret):
        raise ValueError("key must be 64 lowercase hex characters")
    devices[device] = {"key": secret, "enabled": True, "created": time.time()}
    save_devices(path, devices)
    return secret


def build_parser():
    parser = argparse.ArgumentParser(description="设备密钥表管理（devices.json 不入库）")
    parser.add_argument("--data", type=Path, required=True, help="receiver data directory")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--add-device", metavar="DEVICE", help="登记设备并打印密钥（只显示一次）")
    group.add_argument("--disable-device", metavar="DEVICE", help="停用设备")
    group.add_argument("--list", action="store_true", help="列出已登记设备（不含密钥）")
    parser.add_argument("--key", default=None, help="指定密钥（64 位十六进制，默认随机生成）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的设备")
    return parser


def main():
    args = build_parser().parse_args()
    path = Path(args.data) / "devices.json"
    if args.add_device:
        secret = add_device(path, args.add_device, key=args.key, force=args.force)
        print(f"DEVICE_ADDED device={args.add_device} key={secret}", flush=True)
        return 0
    if args.disable_device:
        devices = dict(load_devices(path))
        entry = devices.get(args.disable_device)
        if entry is None:
            raise SystemExit(f"unknown device: {args.disable_device}")
        entry["enabled"] = False
        devices[args.disable_device] = entry
        save_devices(path, devices)
        print(f"DEVICE_DISABLED device={args.disable_device}", flush=True)
        return 0
    for device, entry in sorted(load_devices(path).items()):
        print(f"DEVICE {device} enabled={entry.get('enabled', True)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
