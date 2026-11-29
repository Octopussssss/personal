# zf-check：DUD 抽查提醒（Mac 端）

每 15 秒截一次 Citrix 窗口，用 macOS 自带的 Vision 识别 Telegram 对话列表。
发现 “DUD线上测试X” 发来带 `ZF-DA` / `抽查` 的新消息，就用 Telegram Bot 推到指定群（附截图）。
只提醒，不自动回复；不碰值班账号；云桌面里不装任何东西。

## 需要
- macOS 自带的 `python3`（3.9 即可，不用 pip 装任何包）
- Xcode Command Line Tools（提供 `swiftc`）：终端运行 `xcode-select -p`，没装就 `xcode-select --install`
- 一个 Telegram Bot，已经拉进接收群（值班账号**不要**进这个群）

## 第一次使用

```bash
cd ~/zf-check                          # 拷到 Mac 上的位置
cp config.example.json config.json     # 填 bot_token、chat_id
chmod +x start.sh
```

1. **屏幕录制权限**：系统设置 → 隐私与安全性 → 屏幕与系统录音（屏幕录制），把「终端」打开，然后完全退出终端再重新打开。
2. `python3 zfcheck.py windows`：确认能看到 Citrix 窗口（owner 一般是 `Citrix Viewer`）。名字不一样就改 `window_owners`。
3. `python3 zfcheck.py debug`：截一次图并打印识别出的文字，确认里面有 `DUD线上测试4`、时间和预览。截图在 `shots/debug.png`。
4. `python3 zfcheck.py test-push`：群里能收到一条测试消息（带 debug 截图）。
5. `./start.sh`：开始常驻监控。终端窗口别关，可以最小化。

## 推送的消息
- 🚨 **DUD 抽查**：对话名、时间、预览，附当时的截图
- ⚠️ **监控异常**：连续几次截不到 Citrix 窗口 / 识别不到文字 / 看不到 DUD 对话（Citrix 掉线、锁屏、Telegram 被关……）
- ✅ **监控恢复正常**
- 💓 **定时心跳**（可选，`heartbeat_hours`）。Mac 断电或断网时脚本没法自己报警，这时只能靠“到点没收到心跳”来发现。

## 去重逻辑
- 用「抽查 + 时间(HH:MM)」做 key，同一条只推一次，记录在 `state.json`，20 小时后过期。
- 第一次启动（`state.json` 为空）时，列表里已经有的抽查只记下来，不推送；要推的话用 `./start.sh --alert-existing`。

## 文件
| 文件 | 作用 |
|---|---|
| `zfcheck.py` | 主程序 |
| `zfhelper.swift` | 列窗口 + OCR 的小工具，第一次运行时自动编译到 `bin/zfhelper` |
| `config.json` | 配置（自己从 example 复制） |
| `state.json` | 已推送记录 |
| `shots/` | `last.png` 最近一次截图，`debug.png`，`alert-*.png` 每次报警的截图（保留 50 张） |
| `zfcheck.log` | 日志（自动轮转） |
