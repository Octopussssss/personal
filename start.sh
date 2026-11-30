#!/bin/bash
# 常驻运行 zf-check：程序一直挂着等 Telegram 指令（/on 开始值班，/off 结束值班）。
# caffeinate -ims 防止 Mac 空闲睡眠（不然收不到 /on）；值班时程序自己再保持屏幕常亮。
# 程序意外退出会在 10 秒后自动重启；Ctrl+C 停止。
cd "$(dirname "$0")" || exit 1
while true; do
    caffeinate -ims python3 zfcheck.py run "$@"
    code=$?
    # 正常退出（0）或 Ctrl+C（130）就不再重启
    if [ $code -eq 0 ] || [ $code -eq 130 ]; then
        break
    fi
    echo "$(date '+%F %T') zf-check 退出（code=$code），10 秒后重启……"
    sleep 10
    set --   # 重启时不再带 --test-alert 之类的一次性参数
done
