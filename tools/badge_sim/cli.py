"""命令行入口：一条命令跑完一个验收场景。

在仓库根目录执行：
    python3 -m tools.badge_sim.cli smoke
    python3 -m tools.badge_sim.cli long-session
    python3 -m tools.badge_sim.cli disconnect
    python3 -m tools.badge_sim.cli concurrent
    python3 -m tools.badge_sim.cli throttle
    python3 -m tools.badge_sim.cli all

stdout 只输出结构化 JSON（可直接交给 jq / 归档比对），进度写 stderr。
退出码 0 = 所有 check 通过，1 = 有失败项，2 = 参数或环境错误。
"""

import argparse
import json
import sys
from pathlib import Path

from . import scenarios


def build_parser():
    parser = argparse.ArgumentParser(prog="python3 -m tools.badge_sim.cli", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenario", choices=sorted(scenarios.SCENARIOS) + ["all"])
    parser.add_argument("--run-dir", default=None,
                        help="数据目录（必须位于仓库 data/ 下，默认 data/sim/<场景>）")
    parser.add_argument("--duration", type=float, default=None,
                        help="会话时长（秒）；smoke 默认 60，long-session 默认 1800，"
                             "disconnect 默认 120，concurrent 默认 180")
    parser.add_argument("--devices", type=int, default=2, help="并发设备数，默认 2")
    parser.add_argument("--sessions", type=int, default=1,
                        help="每台设备同时上传的会话数，默认 1")
    parser.add_argument("--outage", type=float, default=60.0, help="断网时长（秒），默认 60")
    parser.add_argument("--retry-window", type=float, default=90.0,
                        help="断网场景的重传时间窗（秒），默认 90")
    parser.add_argument("--fast-bps", type=int, default=20000, help="限流场景第一片速率 B/s")
    parser.add_argument("--slow-bps", type=int, default=8000,
                        help="限流场景第二片速率 B/s（320 KB 约 40 s，应在预算内成功）")
    parser.add_argument("--over-budget-bps", type=int, default=1000,
                        help="限流场景第三片速率 B/s（320 KB 需 320 s，必须被切断）")
    parser.add_argument("--slice-timeout", type=float, default=300.0,
                        help="客户端单请求 socket 超时，默认 300 s")
    parser.add_argument("--max-wait", type=float, default=150.0,
                        help="超预算分片允许的最长等待，默认 150 s（deadline 上限 120 s）")
    parser.add_argument("--poll-budget-ms", type=float, default=5.0,
                        help="finish 期间 poll 最大延迟预算（毫秒），默认 5")
    parser.add_argument("--keep-pcm", action="store_true",
                        help="校验后保留 *.pcm 分片（默认删除以省空间）")
    parser.add_argument("--json-out", default=None, help="额外把结果写到该文件")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.scenario == "all":
            result = scenarios.run_all(args)
        else:
            result = scenarios.SCENARIOS[args.scenario](args)
    except (RuntimeError, OSError, ValueError) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
