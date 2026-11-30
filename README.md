# zf-check：DUD 抽查提醒（Mac 端）

每 15 秒截一次 Citrix 窗口，用 macOS 自带的 Vision 识别 Telegram 对话列表。
“DUD线上测试X” 发来新消息时，Telegram Bot 往指定群推一条告警：

- 附 **云桌面右下角时间截图** + 整个窗口截图
- 带按钮：**✅ 确认** / **📸 重新截云桌面时间**
- **3 分钟没人点确认** → 群里 @ 人催，并通过 CallMeBot 打 Telegram 语音电话；之后每 2 分钟再催，最多 5 次
- 自己回复的消息（列表里时间前有 ✓✓）自动跳过，不提醒

只提醒，不自动回复；不碰值班账号；云桌面里不装任何东西。

## 需要
- macOS 自带的 `python3`（3.9 即可，不用 pip 装任何包）
- Xcode Command Line Tools（提供 `swiftc`）：`xcode-select -p` 检查，没装就 `xcode-select --install`
- 一个 Telegram Bot，已经拉进接收群（值班账号**不要**进这个群）
- 要接电话的人：在 Telegram 里给 **@CallMeBot_txtbot** 发一次 `/start` 授权

## 第一次使用

```bash
git clone -b zfcheck https://github.com/Octopussssss/personal.git ~/zf-check
cd ~/zf-check
cp config.example.json config.json     # 填 bot_token、chat_id、call_users
```

1. **屏幕录制权限**：系统设置 → 隐私与安全性 → 屏幕与系统录音（屏幕录制），打开「终端」，然后完全退出终端再打开。
2. `python3 zfcheck.py windows`：确认能看到 Citrix 窗口。
3. `python3 zfcheck.py debug`：打印识别结果，并生成 `shots/debug-clock.png`，打开看看时间截得对不对，不对就调 `clock_region`。
4. `python3 zfcheck.py test-push`：群里收到测试消息（带时间截图）。
5. `python3 zfcheck.py test-call`：试一下电话能不能打通。
6. `./start.sh --test-alert`：启动监控并发一条测试告警，点「确认」试试；不点的话 3 分钟后会催 + 打电话。
7. 以后正常启动：`./start.sh`（终端别关，可以最小化）。

## 群里能用的命令
- `/shot`：马上截一张云桌面时间
- `/status`：看监控状态、未确认的告警数

## 告警类型
| 消息 | 什么时候 | 要确认 |
|---|---|---|
| 🚨 DUD 抽查 | 预览里有 `ZF-DA` / `抽查` | 是 |
| 📩 DUD 新消息 | DUD 对话有别人发的新消息，但没认出是抽查 | 是（30 分钟内刚抽查过的除外） |
| ⚠️ 监控异常 | 连续 4 次截不到窗口 / 识别不到文字 / 看不到 DUD 对话 | 是；恢复后自动关闭 |
| ✅ / 💓 | 恢复正常、定时心跳 | 否 |

## 注意
- Bot 不能直接打电话，电话由第三方免费服务 CallMeBot 拨出，偶尔会排队几十秒。
- Mac 断电或断网时，脚本自己没法报警。可以设 `heartbeat_hours`，到点没收到心跳就说明有问题。
- 第一次启动（`state.json` 为空）时，列表里已经有的消息只记下来，不推；要推就用 `--alert-existing`。

## 文件
| 文件 | 作用 |
|---|---|
| `zfcheck.py` | 主程序 |
| `zfhelper.swift` | 列窗口 / OCR / 裁剪的小工具，第一次运行时自动编译到 `bin/zfhelper` |
| `config.json` | 配置（从 example 复制，不会提交到 git） |
| `state.json` | 已提醒记录、未确认告警 |
| `shots/` | 最近一次截图、debug 截图、每次告警的截图（保留 50 张） |
| `zfcheck.log` | 日志（自动轮转） |
