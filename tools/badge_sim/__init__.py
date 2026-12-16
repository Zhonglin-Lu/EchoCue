"""模拟工卡（Badge Simulator）：在没有真机的情况下跑通 EchoCue 端到端链路。

只依赖 Python 标准库，全部报文与 firmware/sales_audio/main/upload.c、remind.c 一致：
  * 音频：POST /v1/audio/<device>/<session>/slice/<n>，chunked，每帧 640 字节一个 chunk，
    收尾 0\\r\\n\\r\\n；POST /v1/audio/<device>/<session>/finish/<count>/<frames>（Content-Length: 0）。
  * 设备：GET /v1/device/<device>/poll、POST /v1/device/<device>/action（confirm / choose /
    dismiss_request / ack_reminder），请求头统一带 X-Device-Key。

用法（在仓库根目录执行）：
    python3 -m tools.badge_sim.cli smoke             # 一条命令的端到端冒烟
    python3 -m tools.badge_sim.cli long-session      # 30 分钟完整会话
    python3 -m tools.badge_sim.cli disconnect        # 上传中途断网 60 秒
    python3 -m tools.badge_sim.cli concurrent        # 两台设备并发
    python3 -m tools.badge_sim.cli throttle          # 慢速限流（20 秒切片硬超时）
    python3 -m tools.badge_sim.cli all               # 以上全部

运行期文件只写在 data/sim/<场景>/ 下；不修改 cloud/ 与 firmware/ 的任何文件。
"""
