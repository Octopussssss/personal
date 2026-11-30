#!/bin/bash
# 停止 zf-check（先停 start.sh 的自动重启循环，再停程序本身，最后停可能卡住的 zf-check.app）
pkill -f "start.sh" 2>/dev/null
pkill -f "zfcheck.py run" 2>/dev/null
pkill -f "zf-check.app/Contents/MacOS/applet" 2>/dev/null
sleep 1
if pgrep -f "zfcheck.py run" >/dev/null; then
    pkill -9 -f "zfcheck.py run"
fi
echo "zf-check 已停止"
