"""按设备的内存令牌桶限流：slice / finish / poll 各自一个上限。

工程默认（**待产品确认**，可用环境变量覆盖，单位：次/秒）：
  * slice ：2.0/秒，突发 240 片
    实时 32 KB/s 的上传只需 0.1 片/秒（10 秒/片），2/秒 已是 20 倍余量；
    突发 240 片约等于一次最长会话（MAX_SLICES=180）再加一段缓冲，
    因此正常的「一口气把一个会话传完」不会触发限流。
  * finish：1.0/秒，突发 20 次
  * poll  ：2.0/秒，突发 20 次（设备通常几秒轮询一次）

超限返回 429 + Retry-After（整数秒），设备按该秒数退避后重试即可。
桶只存在内存里，按设备惰性创建；设备空闲 IDLE_SECONDS 后连同三个桶一起回收。
进程重启后计数清零，这是可接受的：限流保护的是服务端当下不被压垮，
不需要跨重启的精确配额。
"""

import math
import os
import threading
import time

SLICE_RATE = 2.0
SLICE_BURST = 240
FINISH_RATE = 1.0
FINISH_BURST = 20
POLL_RATE = 2.0
POLL_BURST = 20

BUCKETS = ("slice", "finish", "poll")
IDLE_SECONDS = 600.0
ENV_PREFIX = "ECHOCUE_RL_"


def default_limits():
    return {"slice": (SLICE_RATE, SLICE_BURST),
            "finish": (FINISH_RATE, FINISH_BURST),
            "poll": (POLL_RATE, POLL_BURST)}


class TokenBucket:
    """经典令牌桶：按经过时间补充令牌，取不到时给出建议等待秒数。"""

    def __init__(self, rate, burst, now=None):
        self.rate = float(rate)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.stamp = time.monotonic() if now is None else float(now)

    def take(self, now=None):
        moment = time.monotonic() if now is None else float(now)
        self.tokens = min(self.burst,
                          self.tokens + max(0.0, moment - self.stamp) * self.rate)
        self.stamp = moment
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True, 0
        wait = math.ceil((1.0 - self.tokens) / self.rate)
        return False, max(1, wait)


class Limiter:
    """按 (设备, 桶名) 维护令牌桶；线程安全。"""

    def __init__(self, limits=None):
        self.limits = dict(limits or default_limits())
        self.lock = threading.Lock()
        self.buckets = {}
        self.seen = {}

    def take(self, device, name, now=None):
        """取一个令牌，返回 (是否放行, Retry-After 秒数)。"""
        if name not in self.limits:
            return True, 0
        moment = time.monotonic() if now is None else float(now)
        with self.lock:
            self._prune(moment)
            key = (device, name)
            bucket = self.buckets.get(key)
            if bucket is None:
                rate, burst = self.limits[name]
                bucket = TokenBucket(rate, burst, now=moment)
                self.buckets[key] = bucket
            self.seen[device] = moment
            return bucket.take(now=moment)

    def _prune(self, moment):
        """回收长时间没有请求的设备，避免设备数增长时内存只增不减。"""
        stale = [device for device, stamp in self.seen.items()
                 if moment - stamp > IDLE_SECONDS]
        for device in stale:
            self.seen.pop(device, None)
            for name in self.limits:
                self.buckets.pop((device, name), None)


def _env_number(name, default, cast, minimum):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = cast(raw)
    except ValueError:
        print(f"WARNING invalid {name}={raw!r}; using {default}", flush=True)
        return default
    if value < minimum:
        print(f"WARNING {name}={raw!r} below {minimum}; using {default}", flush=True)
        return default
    return value


def limits_from_env():
    """默认值可被 ECHOCUE_RL_<桶>_RATE / _BURST 覆盖；非法值回退并告警。"""
    limits = default_limits()
    for name, (rate, burst) in list(limits.items()):
        prefix = f"{ENV_PREFIX}{name.upper()}_"
        rate = _env_number(prefix + "RATE", rate, float, 0.001)
        burst = _env_number(prefix + "BURST", burst, int, 1)
        limits[name] = (rate, burst)
    return limits
