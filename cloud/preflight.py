"""上线前自检：Python/依赖、data 目录、端口、凭据、部署模板一致性、TLS。

逐项输出 PASS / WARN / FAIL；退出码 0 表示没有 FAIL（WARN 不阻塞上线），
1 表示至少一项 FAIL，2 表示参数错误。加 --json 输出机器可读结果。

用法：
    python3 cloud/preflight.py
    python3 cloud/preflight.py --data /opt/ai-passport-audio/data --port 18766 \
        --deploy-dir cloud/deploy --cert /etc/letsencrypt/live/example.com/fullchain.pem --json
"""

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
MIN_PYTHON = (3, 9)
DEFAULT_PORT = 18766
DEFAULT_MIN_FREE_MB = 500
# nginx 侧的最小余量：chunked 分片是 0x280 头 + 640 字节 + 尾，单请求远小于 64 KB。
MIN_CLIENT_BODY = 64 * 1024
LOCATION_PORT = re.compile(r"proxy_pass\s+https?://[^/\s:]+:(\d+)")
CERT_WARN_DAYS = 14


def item(ident, status, detail, hint=""):
    return {"id": ident, "status": status, "detail": detail, "hint": hint}


def add(results, ident, status, detail, hint=""):
    results.append(item(ident, status, detail, hint))


# ---------------------------------------------------------------- Python 与依赖

def check_python(results):
    version = sys.version_info
    text = f"{version.major}.{version.minor}.{version.micro}"
    if (version.major, version.minor) < MIN_PYTHON:
        add(results, "python.version", FAIL, f"Python {text}",
            f"需要 >= {'/'.join(map(str, MIN_PYTHON))}（用到 pathlib、zoneinfo 前的标准库特性）")
    else:
        add(results, "python.version", PASS, f"Python {text}")


def requirement_names(path):
    """requirements.txt 里的导入名：faster-whisper -> faster_whisper。"""
    names = []
    if not path.exists():
        return names
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        name = re.split(r"[<>=!\[; ]", line, maxsplit=1)[0].strip()
        if name:
            names.append(name.replace("-", "_"))
    return names


def check_dependencies(results, source_dir):
    requirements = source_dir / "requirements.txt"
    names = requirement_names(requirements)
    if not requirements.exists():
        add(results, "deps.declared", FAIL, "缺少 cloud/requirements.txt",
            "第三方依赖必须有清单，否则换机后 asr_worker 起不来")
        return
    if not names:
        add(results, "deps.declared", PASS, "requirements.txt 未声明第三方包（纯标准库）")
        return
    missing = [name for name in names if importlib.util.find_spec(name) is None]
    if missing:
        add(results, "deps.installed", WARN, f"未安装：{', '.join(missing)}",
            "仅在 asr_worker --backend whisper 时需要；规则抽取与 stub 不受影响")
    else:
        add(results, "deps.installed", PASS, f"已安装：{', '.join(names)}")


# ---------------------------------------------------------------- data 与磁盘

def check_data(results, data, min_free_mb):
    if not data.exists():
        add(results, "data.exists", FAIL, f"{data} 不存在",
            "mkdir -p 该目录并对服务用户 chown，receiver 启动时会创建子目录")
        return
    if not data.is_dir():
        add(results, "data.exists", FAIL, f"{data} 不是目录")
        return
    writable = os.access(data, os.W_OK | os.X_OK)
    add(results, "data.writable", PASS if writable else FAIL,
        f"{data} {'可写' if writable else '不可写'}",
        "" if writable else "chown -R www-data:www-data 该目录")
    mode = data.stat().st_mode & 0o777
    if mode & 0o007:
        add(results, "data.permissions", WARN, f"权限 {oct(mode)} 允许其他用户访问",
            "音频与转写属敏感数据，建议 chmod 750 且属主为服务用户")
    else:
        add(results, "data.permissions", PASS, f"权限 {oct(mode)}")
    free = shutil.disk_usage(data).free
    free_mb = free // (1024 * 1024)
    raw = os.environ.get("ECHOCUE_MIN_FREE_BYTES")
    try:
        floor_mb = int(raw) // (1024 * 1024) if raw else min_free_mb
    except ValueError:
        floor_mb = min_free_mb
    if free_mb < floor_mb:
        add(results, "data.space", FAIL, f"剩余 {free_mb} MB < {floor_mb} MB",
            "低于水位时新会话 slice/finish 返回 503；先清理或扩容")
    elif free_mb < floor_mb * 3:
        add(results, "data.space", WARN, f"剩余 {free_mb} MB，水位 {floor_mb} MB",
            "按 32 KB/s、每天 8 小时估算约 900 MB/天，建议至少留 3 天余量")
    else:
        add(results, "data.space", PASS, f"剩余 {free_mb} MB（水位 {floor_mb} MB）")


def check_port(results, bind, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((bind, port))
        sock.listen(1)
        add(results, "port.free", PASS, f"{bind}:{port} 可绑定")
        return
    except OSError as error:
        reason = str(error)
    finally:
        sock.close()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1.0) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if "uptime_seconds" in payload:
            add(results, "port.free", WARN, f"{bind}:{port} 已被本服务实例占用",
                "若这是正在运行的 receiver，跳过端口检查即可；重启前先 systemctl stop")
            return
    except (OSError, ValueError, urllib.error.URLError):
        pass
    add(results, "port.free", FAIL, f"{bind}:{port} 被占用（{reason}）",
        "ss -lntp | grep :{0} 找到进程，或改 --port 并同步 nginx".format(port))


# ---------------------------------------------------------------- 凭据

def check_credentials(results, data):
    key_file = data / "receiver.key"
    if not key_file.exists():
        add(results, "key.exists", WARN, "receiver.key 不存在",
            "首次启动自动生成；多实例部署时必须共享同一份，否则设备会 403")
    else:
        text = key_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", text):
            add(results, "key.format", FAIL, "receiver.key 不是 64 位十六进制",
                "删除后重启会重新生成，但所有设备需要重新烧录密钥")
        else:
            add(results, "key.format", PASS, "receiver.key 格式正确")
        mode = key_file.stat().st_mode & 0o777
        add(results, "key.permissions", PASS if mode & 0o077 == 0 else WARN,
            f"receiver.key 权限 {oct(mode)}",
            "" if mode & 0o077 == 0 else "chmod 600 receiver.key")

    devices = data / "devices.json"
    mode_flags = os.environ.get("ECHOCUE_AUTH_MODE", "shared").strip().lower()
    if not devices.exists():
        add(results, "devices.state", PASS, "无 devices.json：共享密钥模式（默认）")
    else:
        file_mode = devices.stat().st_mode & 0o777
        if file_mode & 0o077:
            add(results, "devices.permissions", WARN, f"devices.json 权限 {oct(file_mode)}",
                "chmod 600；该文件含逐设备密钥")
        else:
            add(results, "devices.permissions", PASS, f"devices.json 权限 {oct(file_mode)}")
        try:
            payload = json.loads(devices.read_text(encoding="utf-8"))
            entries = payload.get("devices") or {}
            bad = [name for name, entry in entries.items()
                   if not re.fullmatch(r"[0-9a-f]{12}", name)
                   or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("key") or ""))]
            if bad:
                add(results, "devices.state", FAIL, f"{len(bad)} 条记录格式错误：{', '.join(bad[:3])}",
                    "设备 id 为 12 位十六进制，key 为 64 位；用 auth.py --add-device 重新登记")
            elif mode_flags != "device":
                add(results, "devices.state", WARN,
                    f"{len(entries)} 台已登记，但 ECHOCUE_AUTH_MODE={mode_flags}",
                    "登记后不切模式不生效；切 device 前先确认所有设备都已登记")
            else:
                disabled = [name for name, entry in entries.items() if not entry.get("enabled", True)]
                add(results, "devices.state", PASS,
                    f"device 模式，已登记 {len(entries)} 台"
                    + (f"，停用 {len(disabled)} 台" if disabled else ""))
        except (OSError, ValueError) as error:
            add(results, "devices.state", FAIL, f"devices.json 无法解析：{error}",
                "receiver 会沿用上一份有效表；修好 JSON 再重启")


# ---------------------------------------------------------------- 部署模板

def script_spec(source):
    """从脚本源码里取出 argparse 支持的长选项，并标出是否接受取值。

    返回 {flag: 是否需要一个值}；位置参数（例如历史上误加的 serve）不在表中。
    """
    text = Path(source).read_text(encoding="utf-8")
    spec = {}
    for part in text.split("add_argument(")[1:]:
        chunk = part.split("add_argument(")[0]
        flags = [left or right for left, right in
                 re.findall(r"'(--[a-z0-9-]+)'|\"(--[a-z0-9-]+)\"", chunk)]
        takes_value = "store_true" not in chunk and "store_false" not in chunk
        for flag in flags:
            spec[flag] = takes_value
    return spec


def unknown_arguments(tokens, spec):
    """ExecStart 里在脚本之后出现的未知选项或位置参数。"""
    start = next(index for index, token in enumerate(tokens) if token.endswith(".py"))
    unknown, expect_value = [], False
    for token in tokens[start + 1:]:
        if expect_value:
            expect_value = False
            continue
        if token.startswith("-"):
            if token not in spec:
                unknown.append(token)
            else:
                expect_value = spec[token]
        else:
            unknown.append(token)
    return unknown


def parse_unit(path):
    sections, current = {}, None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections[current] = {}
        elif "=" in line and current:
            name, _, value = line.partition("=")
            sections[current][name.strip()] = value.strip()
    return sections


def check_systemd(results, deploy_dir, source_dir, port):
    units = sorted(deploy_dir.glob("*.service*")) if deploy_dir.exists() else []
    if not units:
        add(results, "systemd.template", FAIL, f"{deploy_dir} 下没有 systemd 模板",
            "部署需要 ai-passport-audio.service 与 ai-passport-asr.service")
        return
    for path in units:
        try:
            sections = parse_unit(path)
        except OSError as error:
            add(results, f"systemd.{path.name}", FAIL, f"无法读取：{error}")
            continue
        service = sections.get("Service", {})
        exec_start = service.get("ExecStart", "")
        tokens = shlex.split(exec_start) if exec_start else []
        scripts = [token for token in tokens if token.endswith(".py")]
        if not scripts:
            add(results, f"systemd.{path.name}", FAIL, "ExecStart 里没有 .py 脚本")
            continue
        script = Path(scripts[0]).name
        local = source_dir / script
        if not local.exists():
            add(results, f"systemd.{path.name}", FAIL, f"ExecStart 指向的 {script} 不在 cloud/",
                "参数拼错或脚本被改名")
            continue
        unknown = unknown_arguments(tokens, script_spec(local))
        if unknown:
            add(results, f"systemd.{path.name}", FAIL,
                f"ExecStart 有 {script} 不认识的参数：{', '.join(unknown)}",
                "对照 python3 cloud/%s --help 修正" % script)
        else:
            add(results, f"systemd.{path.name}", PASS,
                f"ExecStart 参数与 {script} 一致（{len(tokens) - 1} 个）")

        working = service.get("WorkingDirectory", "")
        unit_root = Path(scripts[0]).parent
        if working and Path(working) != unit_root:
            add(results, f"systemd.{path.name}.paths", FAIL,
                f"WorkingDirectory {working} 与 ExecStart 脚本目录 {unit_root} 不一致",
                "脚本用相对路径 import 同目录模块，working dir 必须是脚本目录")
        data_flag = "--data" if script == "asr_worker.py" else "--output"
        unit_data = None
        for index, token in enumerate(tokens[:-1]):
            if token == data_flag:
                unit_data = tokens[index + 1]
        readwrite = {part for part in service.get("ReadWritePaths", "").split() if part}
        if not unit_data:
            add(results, f"systemd.{path.name}.paths", WARN, f"ExecStart 未显式给 {data_flag}",
                "缺省会落到 WorkingDirectory 下的 data，protect 模式下通常不可写")
        elif unit_data not in readwrite:
            add(results, f"systemd.{path.name}.paths", FAIL,
                f"ReadWritePaths 未包含 {unit_data}",
                "ProtectSystem=strict 下 data 目录不可写会直接 500")
        else:
            add(results, f"systemd.{path.name}.paths", PASS,
                f"WorkingDirectory 与 {unit_data} 自洽")
        umask = service.get("UMask")
        if umask and umask != "0077":
            add(results, f"systemd.{path.name}.umask", WARN, f"UMask={umask}",
                "音频与密钥属敏感数据，建议 0077")
        elif umask:
            add(results, f"systemd.{path.name}.umask", PASS, "UMask=0077")
        if script == "receiver.py":
            unit_port = None
            for index, token in enumerate(tokens[:-1]):
                if token == "--port":
                    unit_port = tokens[index + 1]
            if unit_port and unit_port != str(port):
                add(results, f"systemd.{path.name}.port", FAIL,
                    f"ExecStart --port {unit_port}，nginx 指向 {port}",
                    "两处必须一致，否则设备请求打到空端口")
            elif unit_port:
                add(results, f"systemd.{path.name}.port", PASS, f"--port {unit_port} 与 nginx 一致")


def nginx_locations(text):
    blocks = {}
    for match in re.finditer(r"location\s+(?:\^~|~|=\s*)?\s*(/[^\s{]*)\s*\{", text):
        depth, index = 1, match.end()
        while index < len(text) and depth:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        blocks.setdefault(match.group(1), text[match.end():index - 1])
    return blocks


def check_nginx(results, deploy_dir, port):
    templates = sorted(deploy_dir.glob("nginx*.conf*")) if deploy_dir.exists() else []
    if not templates:
        add(results, "nginx.template", FAIL, f"{deploy_dir} 下没有 nginx 模板",
            "设备链路需要 /v1/audio/ 与 /v1/device/ 两个 location")
        return
    text = "\n".join(path.read_text(encoding="utf-8") for path in templates)
    blocks = nginx_locations(text)
    for prefix, label, required in (("/v1/audio/", "音频", True),
                                    ("/v1/device/", "轮询/动作", True),
                                    ("/v1/events", "事件拉取", False)):
        block = next((body for path, body in blocks.items()
                      if path.startswith(prefix.rstrip("/"))), None)
        if block is None:
            add(results, f"nginx.location{prefix}",
                FAIL if required else WARN, f"缺少 {prefix} location",
                f"{label}请求会落到默认路由，可能 404 或超时"
                + ("；仅本机消费事件时可忽略" if not required else ""))
            continue
        ports = LOCATION_PORT.findall(block)
        if ports and ports[0] != str(port):
            add(results, f"nginx.location{prefix}", FAIL,
                f"proxy_pass 端口 {ports[0]}，receiver 端口 {port}", "两处必须一致")
        elif not ports:
            add(results, f"nginx.location{prefix}", WARN, "proxy_pass 未写端口（走 upstream 块）",
                "确认 upstream 指向 receiver 端口")
        else:
            add(results, f"nginx.location{prefix}", PASS, f"proxy_pass 端口 {ports[0]}")
        if prefix == "/v1/audio/":
            if "proxy_request_buffering off" not in block:
                add(results, "nginx.audio.buffering", WARN, "未关闭 proxy_request_buffering",
                    "chunked 上传被整体缓冲会放大延迟与内存占用")
            else:
                add(results, "nginx.audio.buffering", PASS, "proxy_request_buffering off")
            size = re.search(r"client_max_body_size\s+(\d+)([kKmM]?)", block)
            if size:
                value = int(size.group(1)) * (1024 if size.group(2) else 1)
                value *= 1024 if size.group(2).lower() == "m" else 1
                add(results, "nginx.audio.body", PASS if value >= MIN_CLIENT_BODY else WARN,
                    f"client_max_body_size {size.group(0).split()[-1]}",
                    "" if value >= MIN_CLIENT_BODY else "单请求至少留 64 KB 余量")
        read_timeout = re.search(r"proxy_read_timeout\s+(\d+)s", block)
        timeout_id = "nginx.audio.timeout" if prefix == "/v1/audio/" else f"nginx{prefix}.timeout"
        if read_timeout and int(read_timeout.group(1)) < 20:
            add(results, timeout_id, FAIL,
                f"proxy_read_timeout {read_timeout.group(1)}s < receiver 20s 分片 deadline",
                "至少 35s，否则长会话会被 nginx 先断开")
        elif read_timeout:
            add(results, timeout_id, PASS, f"proxy_read_timeout {read_timeout.group(1)}s")


# ---------------------------------------------------------------- TLS

def certificate_expiry(path):
    """用标准库解析 PEM 证书的到期时间；失败返回 None。"""
    try:
        decoded = ssl._ssl._test_decode_cert(str(path))  # noqa: SLF001 标准库无公开替代
        return decoded.get("notAfter")
    except (ssl.SSLError, OSError, AttributeError):
        pass
    try:
        out = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", str(path)],
                             capture_output=True, text=True, timeout=10)
        match = re.search(r"notAfter=(.+)", out.stdout)
        return match.group(1).strip() if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def check_tls(results, cert):
    if cert is None:
        candidates = sorted(Path("/etc/letsencrypt/live").glob("*/fullchain.pem"))
        if not candidates:
            add(results, "tls.certificate", WARN, "未找到证书：设备链路目前是明文 HTTP",
                "比赛演示可自签；正式环境用 Let's Encrypt，见 docs/部署手册.md")
            return
        cert = candidates[0]
    cert = Path(cert)
    if not cert.exists():
        add(results, "tls.certificate", FAIL, f"证书不存在：{cert}", "检查 --cert 路径与挂载")
        return
    expiry_text = certificate_expiry(cert)
    if not expiry_text:
        add(results, "tls.certificate", WARN, f"{cert} 无法解析到期时间",
            "确认它是 PEM 证书链而不是私钥或 CSR")
        return
    try:
        expiry = ssl.cert_time_to_seconds(expiry_text)
    except ValueError:
        add(results, "tls.certificate", WARN, f"到期时间格式异常：{expiry_text}")
        return
    days = (expiry - time.time()) / 86400
    if days < 0:
        add(results, "tls.expiry", FAIL, f"证书已过期 {-days:.0f} 天（{expiry_text}）",
            "续期后 nginx -s reload")
    elif days < CERT_WARN_DAYS:
        add(results, "tls.expiry", WARN, f"证书 {days:.0f} 天后过期（{expiry_text}）",
            "配置自动续期并在到期前 reload")
    else:
        add(results, "tls.expiry", PASS, f"证书 {days:.0f} 天后过期")


# ---------------------------------------------------------------- 入口

def run(args):
    results = []
    check_python(results)
    check_dependencies(results, args.source_dir)
    check_data(results, args.data, args.min_free_mb)
    check_port(results, args.bind, args.port)
    check_credentials(results, args.data)
    check_systemd(results, args.deploy_dir, args.source_dir, args.port)
    check_nginx(results, args.deploy_dir, args.port)
    check_tls(results, args.cert)
    return results


def summarize(results):
    counts = {PASS: 0, WARN: 0, FAIL: 0}
    for entry in results:
        counts[entry["status"]] += 1
    return {"pass": counts[PASS], "warn": counts[WARN], "fail": counts[FAIL],
            "total": len(results)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="EchoCue 上线前自检")
    parser.add_argument("--data", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data",
                        help="receiver 数据目录")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--deploy-dir", type=Path, default=Path(__file__).resolve().parent / "deploy")
    parser.add_argument("--source-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--cert", type=Path, default=None, help="TLS 证书链路径")
    parser.add_argument("--min-free-mb", type=int, default=DEFAULT_MIN_FREE_MB)
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    results = run(args)
    summary = summarize(results)
    if args.json:
        print(json.dumps({"ok": summary["fail"] == 0, "summary": summary,
                          "items": results}, ensure_ascii=False, indent=2))
    else:
        for entry in results:
            line = f"{entry['status']:<4} {entry['id']:<28} {entry['detail']}"
            print(line)
            if entry["hint"]:
                print(f"     ↳ {entry['hint']}")
        print(f"\n汇总：PASS {summary['pass']} / WARN {summary['warn']} / FAIL {summary['fail']}")
        if summary["fail"]:
            print("存在 FAIL，修好后再上线。")
        elif summary["warn"]:
            print("没有 FAIL；WARN 项确认可接受即可上线。")
        else:
            print("全部通过。")
    return 1 if summary["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
