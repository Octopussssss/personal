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
3. `python3 zfcheck.py debug`：打印识别结果，并生成 `shots/debug-clock.png`，看时间截得对不对，不对就调 `clock_region`。
4. `python3 zfcheck.py test-push` / `python3 zfcheck.py test-call`：测推送和电话。
5. `./start.sh`：启动。群里会收到「🤖 zf-check 已启动」和按钮菜单。

## 日常使用：从 Telegram 开关

程序一直挂着，**默认不监控**，只等群里的指令：

| 命令 / 按钮 | 作用 |
|---|---|
| `/on` 🟢 开始值班 | 开始截图识别、报警、打电话；同时保持屏幕常亮 |
| `/off` 🔴 结束值班 | 停止监控，未确认的告警也停止催促 |
| `/shot` 📸 | 截一张云桌面右下角时间 |
| `/status` 📋 | 看是否在值班、监控是否正常 |
| `/test` 🧪 | 发一条测试告警（试确认按钮和打电话） |
| `/menu` | 显示按钮菜单 |
| `/duty` ⚙️ 值班人员 | 勾选列表：Bot 认识的群成员都列出来，点名字 ✅/⬜ 选谁值班，点 📞 切换是否打电话 |
| 📣 让大家报到 | 发一个「🙋 我在 / ✅ 我来值班」按钮，没说过话的人点一下 Bot 就认识了 |
| `/add @a +84…` / `/del @a` | 按用户名 / 手机号手动增删（Bot 不认识的人、只打电话的号码） |

值班状态和值班人员名单都会记住（存在 `state.json`），重启后不变。名单第一次会从 config 的 `call_users` 导入，之后以群里设置为准。
- Telegram 不允许 Bot 直接读取群成员列表。Bot 只认识：群管理员、在群里说过话 / 点过按钮的人、新进群的人。
- **建议把 Bot 设成群管理员**（不用给任何权限）：这样它能看到所有消息和进出群，认识的人最全。
- @ 是按用户 ID 发的，**没设用户名的人也能 @ 到**；但打电话需要用户名或手机号，并且本人先给真正的 @CallMeBot_txtbot 发 /start。

## 后台运行 / 开机自动启动

```bash
./autostart.sh          # 生成 ~/Library/zf-check.noindex/zf-check.app（不出现在启动台）并加到登录项，按提示给它开「屏幕录制」权限
./autostart.sh remove   # 取消开机启动
./stop.sh               # 停止正在运行的 zf-check
```

- 开机登录后在后台运行，不开终端窗口；程序意外退出会自动重启。
- 同一时间只会有一个 zf-check 在跑（重复启动会自动退出），不会重复告警。
- 临时手动后台运行：`nohup ./start.sh >/dev/null 2>&1 &`，日志看 `zfcheck.log`。

注意：Mac 合盖会睡眠，收不到 `/on`，也没法截图。值班时屏幕要开着，Citrix 窗口在前面。

## 告警类型
| 消息 | 什么时候 | 要确认 |
|---|---|---|
| 🚨 DUD 抽查 | 预览里有 `ZF-DA` / `抽查` | 是 |
| 📩 DUD 新消息 | DUD 对话有别人发的新消息，但没认出是抽查 | 是（30 分钟内刚抽查过的除外） |
| ⚠️ 监控异常 | 值班中连续 4 次截不到窗口 / 识别不到文字 / 看不到 DUD 对话 | 是；恢复后自动关闭 |
| ✅ / 💓 | 恢复正常、定时心跳 | 否 |

## 注意
- Bot 不能直接打电话，电话由第三方免费服务 CallMeBot 拨出，偶尔会排队几十秒。
- Mac 断电或断网时，脚本自己没法报警。可以设 `heartbeat_hours`，到点没收到心跳就说明有问题。
- 第一次启动（`state.json` 为空）时，列表里已经有的消息只记下来，不推；要推就用 `--alert-existing`。

## 文件
| 文件 | 作用 |
|---|---|
| `zfcheck.py` | 主程序 |
| `start.sh` / `stop.sh` | 常驻启动（自动重启）/ 停止 |
| `autostart.sh` | 设置 / 取消开机自动启动 |
| `zf-check.command` | 双击在终端里启动 |
| `zfhelper.swift` | 列窗口 / OCR / 裁剪的小工具，第一次运行时自动编译到 `bin/zfhelper` |
| `config.json` | 配置（从 example 复制，不会提交到 git） |
| `state.json` | 已提醒记录、未确认告警 |
| `shots/` | 最近一次截图、debug 截图、每次告警的截图（保留 50 张） |
| `zfcheck.log` | 日志（自动轮转） |
