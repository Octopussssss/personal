#!/bin/bash
# 设置 / 取消 zf-check 开机自动启动（后台运行，不开终端窗口）。
#
#   ./autostart.sh          安装：生成 ~/Library/zf-check.noindex/zf-check.app 并加到登录项
#   ./autostart.sh remove   取消：从登录项删掉并删除 zf-check.app
#
# 原理：zf-check.app 只做一件事——用 nohup 在后台启动 start.sh 然后自己退出。
# 截图权限会记在 zf-check.app 名下，所以第一次要在「屏幕录制」里把它打开。

DIR="$(cd "$(dirname "$0")" && pwd)"
# 放在 ~/Library 下的 .noindex 目录：不出现在启动台（Launchpad）和 Spotlight 里
APP_DIR="$HOME/Library/zf-check.noindex"
APP="$APP_DIR/zf-check.app"
OLD_APP="$HOME/Applications/zf-check.app"

if [ "$1" = "remove" ]; then
    osascript -e 'tell application "System Events" to delete (every login item whose name is "zf-check")' 2>/dev/null
    rm -rf "$APP" "$OLD_APP"
    echo "已取消开机启动（正在运行的程序不受影响，要停止就运行：./stop.sh）"
    exit 0
fi

chmod +x "$DIR/start.sh" "$DIR/zf-check.command" 2>/dev/null
mkdir -p "$APP_DIR"
rm -rf "$APP" "$OLD_APP"

# 注意用 ; 而不是 &&：& 只作用在 nohup 这一条上，app 才能马上退出（不然会一直卡在后台）
osacompile -o "$APP" -e "do shell script \"cd \" & quoted form of \"$DIR\" & \"; nohup ./start.sh >/dev/null 2>&1 </dev/null &\"" || {
    echo "生成 zf-check.app 失败"; exit 1; }
# 不在 Dock 里显示图标
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$APP/Contents/Info.plist" 2>/dev/null

osascript <<EOF2 || echo "⚠️ 自动加登录项失败：请手动到 系统设置 → 通用 → 登录项 → 点 + 选择 $APP"
tell application "System Events"
    delete (every login item whose name is "zf-check")
    make login item at end with properties {path:"$APP", hidden:true}
end tell
EOF2

cat <<EOF3

✅ 已生成 $APP 并加到登录项。

还差一步（只需要做一次）：
  1. 先停掉现在手动跑的：./stop.sh
  2. 运行：open "$APP"
  3. 系统设置 → 隐私与安全性 → 屏幕与系统录音（屏幕录制）：
     如果列表里出现 zf-check，把它打开；没有的话点 + 添加 $APP
  4. 打开权限后再运行一次：./stop.sh; open "$APP"
  5. 群里发 /shot，能收到截图就说明权限 OK

以后开机登录会自动在后台运行，群里会收到「🤖 zf-check 已启动」。
日志：$DIR/zfcheck.log
EOF3
