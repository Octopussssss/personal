#!/bin/bash
# 双击运行：在终端里启动 zf-check。
# 加到「系统设置 → 通用 → 登录项」里就能开机自动启动。
cd "$(dirname "$0")" || exit 1
exec ./start.sh
