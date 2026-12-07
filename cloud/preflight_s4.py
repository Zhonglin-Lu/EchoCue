#!/usr/bin/env python3
"""S4 开工前置检查：ESP-IDF v5.5.3 工具链、分区表与构建脚本是否就绪。

只读检查：不安装任何东西、不修改任何现有文件、不联网。
逐项输出 PASS <名称> 或 FAIL <名称>: <原因>；退出码 0 表示可以开工，非 0 表示阻塞。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EXPORT_PS1 = REPO / ".toolchain" / "esp-idf-v5.5.3" / "export.ps1"
PARTITIONS = REPO / "firmware" / "shopfloor_partitions.csv"
BUILD_PS1 = REPO / "firmware" / "sales_audio" / "build.ps1"
APP_IMAGE = REPO / "firmware" / "build" / "sales-audio" / "FoloToy-AI-Passport.bin"

# 与 firmware/sales_audio/build.ps1 第 22 行的校验保持一致。
IDF_VERSION = re.compile(r"ESP-IDF v5\.5\.3(?:$|[-+])")


def result(name, passed, reason="", details=()):
    return {"name": name, "passed": passed, "reason": reason, "details": list(details)}


def check_idf_version():
    name = "idf.py 版本为 v5.5.3"
    path = shutil.which("idf.py") or shutil.which("idf.py.exe")
    if not path:
        return result(
            name,
            False,
            "PATH 中找不到 idf.py（也没有 idf.py.exe）；缺少已激活的 ESP-IDF 环境，"
            f"需要先在当前会话执行 . '{EXPORT_PS1}'（本脚本不安装任何东西）",
        )
    attempts = [[path, "--version"]]
    if path.lower().endswith(".py"):
        attempts.append([sys.executable, path, "--version"])
    errors = []
    for argv in attempts:
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(f"{' '.join(argv)}: {error}")
            continue
        output = (done.stdout + done.stderr).strip()
        if done.returncode != 0:
            errors.append(f"{' '.join(argv)} 退出码 {done.returncode}: {output or '无输出'}")
            continue
        if IDF_VERSION.search(output):
            return result(name, True, details=[f"路径: {path}", f"输出: {output.splitlines()[0]}"])
        return result(name, False, f"版本不匹配，需要 ESP-IDF v5.5.3，实际输出: {output}")
    return result(name, False, "无法执行 idf.py --version: " + " | ".join(errors))


def check_export_script():
    name = "工具链 export.ps1 存在"
    if EXPORT_PS1.is_file():
        return result(name, True, details=[f"文件: {EXPORT_PS1}"])
    reason = f"缺少 {EXPORT_PS1}"
    if not EXPORT_PS1.parent.parent.is_dir():
        reason += "（.toolchain 目录不存在，ESP-IDF v5.5.3 尚未按 build.ps1 期望的路径安装）"
    return result(name, False, reason)


def parse_factory():
    """返回 factory 分区的 (offset, size, 原始字段)，失败抛 ValueError。"""
    if not PARTITIONS.is_file():
        raise ValueError(f"缺少分区表文件 {PARTITIONS}")
    for line in PARTITIONS.read_text(encoding="utf-8").splitlines():
        row = line.split("#", 1)[0].strip()
        if not row:
            continue
        fields = [item.strip() for item in row.split(",")]
        if len(fields) < 5 or fields[0] != "factory":
            continue
        try:
            return int(fields[3], 0), int(fields[4], 0), fields
        except ValueError as error:
            raise ValueError(
                f"factory 行的 offset/size 无法解析为整数: {fields[3]} / {fields[4]} ({error})"
            ) from error
    raise ValueError(f"{PARTITIONS} 中没有 factory 行")


def check_partition():
    name = "factory 分区大小可解析"
    try:
        offset, size, fields = parse_factory()
    except (OSError, ValueError) as error:
        return result(name, False, str(error))
    return result(
        name,
        True,
        details=[
            f"文件: {PARTITIONS}",
            f"factory 行: {', '.join(fields[:5])}",
            f"offset {fields[3]} = {offset} 字节",
            f"size {fields[4]} = {size} 字节 ({size // 1024} KiB, {size / 1048576:.2f} MiB)",
            f"应用镜像上限: {size} 字节",
        ],
    )


def check_build_script():
    name = "基线构建脚本存在"
    if BUILD_PS1.is_file():
        return result(name, True, details=[f"文件: {BUILD_PS1}"])
    return result(name, False, f"缺少 {BUILD_PS1}；S4 需要用它构建并校验基线固件")


def report_app_image():
    """基线应用镜像不在仓库内（02_verified_firmware 未 vendor），仅作存在性报告。"""
    if not APP_IMAGE.is_file():
        print(f"INFO 未找到基线应用镜像 {APP_IMAGE}；02_verified_firmware 不在仓库内，"
              "应用体积需在 build.ps1 跑通后由 firmware/tools/verify_firmware.py 判定")
        return
    size = APP_IMAGE.stat().st_size
    print(f"INFO 发现应用镜像 {APP_IMAGE} ({size} 字节)")
    try:
        _, limit, _ = parse_factory()
    except (OSError, ValueError):
        return
    verdict = "未超限" if size <= limit else "超出 factory 分区"
    print(f"INFO 应用镜像 {size} 字节 vs factory {limit} 字节: {verdict}")


def main():
    print(f"仓库根: {REPO}")
    print("只读检查：不安装任何东西、不修改任何现有文件、不联网")
    print()
    checks = [check_idf_version(), check_export_script(), check_partition(), check_build_script()]
    for item in checks:
        if item["passed"]:
            print(f"PASS {item['name']}")
        else:
            print(f"FAIL {item['name']}: {item['reason']}")
        for detail in item["details"]:
            print(f"  - {detail}")
    print()
    report_app_image()
    print()
    failed = [item["name"] for item in checks if not item["passed"]]
    print(f"汇总: {len(checks) - len(failed)} 项通过, {len(failed)} 项失败")
    if failed:
        print("阻塞项: " + "; ".join(failed))
        print("结论: 阻塞，S4 暂不可开工（退出码 1）")
        return 1
    print("结论: 可以开工（退出码 0）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
