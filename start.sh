#!/bin/bash
# 常驻运行，并用 caffeinate 防止 Mac 睡眠 / 关屏。Ctrl+C 停止。
cd "$(dirname "$0")" || exit 1
exec caffeinate -dims python3 zfcheck.py run "$@"
