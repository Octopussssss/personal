#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DUD 抽查提醒（Mac 端）

定时截取 Citrix 窗口 → macOS Vision OCR → 在 Telegram 对话列表里找
“DUD线上测试” 的新抽查消息 → 用 Telegram Bot 推送到指定群：
  - 附云桌面右下角时间截图 + 整个窗口截图
  - 带「✅ 确认」「📸 重新截时间」按钮
  - 一定时间没人点确认 → 群里 @ 人催 + 通过 CallMeBot 打 Telegram 语音电话
只做提醒，不碰值班账号，不在云桌面里运行任何东西。

用法：
  python3 zfcheck.py windows      列出窗口，确认 Citrix 窗口的名字
  python3 zfcheck.py debug        截一次图 + OCR + 时间截图，打印结果（不推送）
  python3 zfcheck.py test-push    往群里发一条测试消息（带 debug 的时间截图）
  python3 zfcheck.py test-call    给 call_users 打一次测试电话
  python3 zfcheck.py run          常驻监控（加 --test-alert 启动时发一条测试告警）

只用 Python 3.9 标准库 + 系统自带的 screencapture / sips / curl / swiftc。
"""

import argparse
import html
import datetime
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from logging.handlers import RotatingFileHandler

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
HELPER_SRC = os.path.join(BASE, "zfhelper.swift")
HELPER_BIN = os.path.join(BASE, "bin", "zfhelper")
STATE_PATH = os.path.join(BASE, "state.json")
SHOTS_DIR = os.path.join(BASE, "shots")
LAST_SHOT = os.path.join(SHOTS_DIR, "last.png")
FRESH_SHOT = os.path.join(SHOTS_DIR, "fresh.png")
DEBUG_SHOT = os.path.join(SHOTS_DIR, "debug.png")
LOG_PATH = os.path.join(BASE, "zfcheck.log")
CHAT_ID_OVERRIDE = os.path.join(BASE, "chat_id.migrated")  # 群升级成超级群后的新 chat_id

DEFAULTS = {
    # Telegram
    "bot_token": "",
    "chat_id": "",
    "proxy": "",
    # 截图 / 识别
    "interval_seconds": 15,
    "window_owners": ["Citrix Viewer"],
    "window_title_contains": "",
    "region": [0, 0, 0.55, 0.95],
    "clock_region": [0.82, 0.95, 0.18, 0.05],
    "ocr_languages": ["zh-Hans", "en-US"],
    "name_keywords": ["DUD线上测试", "DUD线上", "线上测试"],
    "content_keywords": ["ZF-DA", "抽查", "这里是ZF"],
    "alert_on_any_dud_message": True,
    "send_photo": True,
    "send_full_screenshot": True,
    "confirm_scans": 1,
    "require_name_visible": True,
    # 确认 / 催促 / 电话
    "ack_timeout_seconds": 180,
    "call_users": [],
    "mention_users": [],
    "call_lang": "cmn-CN-Standard-A",
    "call_text": "值班抽查提醒，请尽快回复",
    "call_repeat_seconds": 120,
    "call_max_times": 5,
    "alert_expire_minutes": 60,
    "self_reply_window_minutes": 30,
    # 监控异常
    "alert_after_failures": 4,
    "ack_failure_alerts": True,
    # 其他
    "heartbeat_hours": [],
    "seen_expire_hours": 20,
    "keep_alert_shots": 50,
}

TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
# Telegram 列表里自己发的最后一条消息，时间前面有 ✓✓，OCR 常读成 W / VV / ✓ 之类
OWN_MARK_RE = re.compile(r"(W|VV|V|W/|//|✓|✔|√|✓|✔)$", re.I)

log = logging.getLogger("zfcheck")


class Unhealthy(Exception):
    """监控本身出了问题（窗口不见了、截图是黑的……）。"""


class TgError(Exception):
    pass


# ================================================================ 基础工具

def setup_logging(to_file):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    if to_file:
        fh = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = f.read()
        try:
            user = json.loads(raw)
        except ValueError as e:
            lines = raw.splitlines()
            ln = getattr(e, "lineno", 0)
            bad = lines[ln - 1] if 0 < ln <= len(lines) else ""
            sys.exit("config.json 格式不对（第 %s 行第 %s 列）：\n  %s\n  %s^\n"
                     "常见原因：字符串没加英文双引号、用了中文/弯引号、行末少了或多了逗号。"
                     % (ln, getattr(e, "colno", "?"), bad, " " * max(0, getattr(e, "colno", 1) - 1)))
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    try:
        with open(CHAT_ID_OVERRIDE, encoding="utf-8") as f:
            old, new = f.read().split()
        if str(cfg["chat_id"]) == old:
            cfg["chat_id"] = new
    except (OSError, ValueError):
        pass
    return cfg


def norm(s):
    """统一全角符号、去空白、转大写，方便匹配 OCR 结果。"""
    s = s.replace("：", ":").replace("－", "-").replace("—", "-").replace("–", "-")
    s = re.sub(r"\s+", "", s)
    return s.upper()


def find_time(text):
    """返回 (HH:MM, 时间前面的文字)。"""
    t = norm(text)
    last = None
    for m in TIME_RE.finditer(t):
        last = m
    if not last:
        return None, ""
    return "%02d:%s" % (int(last.group(1)), last.group(2)), t[:last.start()]


def hhmm(ts=None):
    return datetime.datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


def ensure_helper():
    if os.path.exists(HELPER_BIN) and os.path.getmtime(HELPER_BIN) >= os.path.getmtime(HELPER_SRC):
        return
    if not shutil.which("swiftc"):
        sys.exit("找不到 swiftc。请先安装 Xcode Command Line Tools：xcode-select --install")
    os.makedirs(os.path.dirname(HELPER_BIN), exist_ok=True)
    log.info("正在编译 zfhelper（大概 10–30 秒）……")
    r = subprocess.run(["swiftc", "-O", HELPER_SRC, "-o", HELPER_BIN],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("编译 zfhelper 失败：\n" + r.stderr)
    log.info("zfhelper 编译完成")


def helper(*args, timeout=60):
    r = subprocess.run([HELPER_BIN] + [str(a) for a in args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("zfhelper %s 失败：%s" % (args[0], r.stderr.strip()))
    return json.loads(r.stdout)


# ================================================================ 截图 + OCR

def list_windows():
    return helper("windows")


def find_window(cfg):
    owners = [o.lower() for o in cfg["window_owners"]]
    title = (cfg["window_title_contains"] or "").lower()
    cands = []
    for w in list_windows():
        if w.get("layer", 0) != 0:
            continue
        if not any(o in (w.get("owner") or "").lower() for o in owners):
            continue
        if title and title not in (w.get("name") or "").lower():
            continue
        if w["w"] < 300 or w["h"] < 200:
            continue
        cands.append(w)
    if not cands:
        return None
    cands.sort(key=lambda w: (bool(w.get("onscreen")), w["w"] * w["h"]), reverse=True)
    return cands[0]


def capture(win, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.remove(path)
    r = subprocess.run(["screencapture", "-x", "-o", "-t", "png", "-l%d" % win["id"], path],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
        raise Unhealthy("截图失败：%s" % (r.stderr.strip() or "没有生成图片，检查一下“屏幕录制”权限"))


def capture_now(cfg, path):
    win = find_window(cfg)
    if not win:
        raise Unhealthy("找不到 Citrix 窗口")
    capture(win, path)
    return path


def crop_clock(cfg, src):
    dst = os.path.splitext(src)[0] + "-clock.png"
    x, y, w, h = cfg["clock_region"]
    helper("crop", src, dst, x, y, w, h)
    return dst


def to_jpeg(png):
    jpg = os.path.splitext(png)[0] + ".jpg"
    r = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "75",
                        "-Z", "2000", png, "--out", jpg], capture_output=True, text=True, timeout=30)
    return jpg if r.returncode == 0 and os.path.exists(jpg) else png


def ocr(path, cfg):
    res = helper("ocr", path, ",".join(cfg["ocr_languages"]))
    x0, y0, rw, rh = cfg["region"]
    lines = []
    for l in res["lines"]:
        l["cx"] = l["x"] + l["w"] / 2
        l["cy"] = l["y"] + l["h"] / 2
        if not (x0 <= l["cx"] <= x0 + rw and y0 <= l["cy"] <= y0 + rh):
            continue
        l["norm"] = norm(l["text"])
        lines.append(l)
    lines.sort(key=lambda l: (round(l["cy"], 3), l["x"]))
    return res, lines


def analyze(lines, cfg):
    """
    在对话列表里找 “DUD线上测试X” 这一行：
      - 同一行右边的 HH:MM 是最后一条消息的时间；前面有 ✓✓ 说明是自己发的
      - 下面一两行是消息预览
    返回 (events, found_name)。
    """
    name_kws = [norm(k) for k in cfg["name_keywords"]]
    content_kws = [norm(k) for k in cfg["content_keywords"]]
    events = []
    for i, l in enumerate(lines):
        if not any(k in l["norm"] for k in name_kws):
            continue
        h = max(l["h"], 0.005)
        same_row = lambda o: abs(o["cy"] - l["cy"]) <= 0.7 * max(h, o["h"])  # noqa: E731

        # 同一行、在名字右边、很短的文字 → 时间
        t, t_x, prefix = None, None, ""
        for j, o in enumerate(lines):
            if j == i or o["x"] <= l["x"] or len(o["norm"]) > 9 or not same_row(o):
                continue
            tt, pre = find_time(o["text"])
            if tt and (t_x is None or o["x"] > t_x):
                t, t_x, prefix = tt, o["x"], pre
        if t is None:
            t, _ = find_time(l["text"])

        # 时间左边紧挨着的小符号（✓✓ 被单独识别的情况）
        own = bool(prefix and OWN_MARK_RE.search(prefix))
        if t_x is not None and not own:
            for o in lines:
                if same_row(o) and o["x"] < t_x and t_x - (o["x"] + o["w"]) < 0.02 \
                        and len(o["norm"]) <= 3 and not re.search(r"\d", o["norm"]) and OWN_MARK_RE.search(o["norm"]):
                    own = True

        # 名字下面一两行 → 预览
        prev = []
        for j, o in enumerate(lines):
            if j == i:
                continue
            dy = o["cy"] - l["cy"]
            if 0.4 * h < dy <= 2.2 * h and o["x"] >= l["x"] - 0.03 and (t_x is None or o["x"] < t_x):
                prev.append(o)
        preview = " ".join(o["text"].strip() for o in prev)
        blob = norm(preview) + l["norm"]
        events.append({
            "name": l["text"].strip(),
            "time": t,
            "own": own,
            "preview": preview,
            # 预览里有抽查关键词就一定是对方发的（自己不会打 ZF-DA），优先于 ✓✓ 判断
            "is_check": any(k in blob for k in content_kws),
            "y": round(l["cy"], 3),
        })
    return events, bool(events)


# ================================================================ Telegram / 电话

def tg_api(cfg, method, fields=None, files=None, timeout=30):
    if not cfg["bot_token"] or not cfg["chat_id"]:
        raise TgError("config.json 里还没填 bot_token / chat_id")
    url = "https://api.telegram.org/bot%s/%s" % (cfg["bot_token"], method)
    cmd = ["curl", "-sS", "--max-time", str(timeout + 15), "-X", "POST", url]
    if cfg.get("proxy"):
        cmd += ["-x", cfg["proxy"]]
    for k, v in (fields or {}).items():
        if v is None:
            continue
        if isinstance(v, bool):
            v = "true" if v else "false"
        elif isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        cmd += ["--form-string", "%s=%s" % (k, v)]
    for k, p in (files or {}).items():
        cmd += ["-F", '%s=@"%s"' % (k, p)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 20)
    try:
        resp = json.loads(r.stdout)
    except ValueError:
        raise TgError("Telegram %s 请求失败：%s" % (method, (r.stderr.strip() or r.stdout.strip())[:300]))
    if not resp.get("ok"):
        new_id = (resp.get("parameters") or {}).get("migrate_to_chat_id")
        if new_id and fields and str(fields.get("chat_id")) == str(cfg["chat_id"]):
            # 群升级成超级群，chat_id 变了：记下新 ID，用新 ID 重发一次
            old_id = str(cfg["chat_id"])
            cfg["chat_id"] = str(new_id)
            try:
                with open(CHAT_ID_OVERRIDE, "w", encoding="utf-8") as f:
                    f.write("%s %s\n" % (old_id, new_id))
            except OSError:
                pass
            log.warning("群已升级为超级群，chat_id %s → %s（已自动切换并记住，也可以把 config.json 里的 chat_id 改成新的）",
                        old_id, new_id)
            fields = dict(fields, chat_id=str(new_id))
            return tg_api(cfg, method, fields, files, timeout)
        raise TgError("Telegram %s 失败：%s" % (method, resp.get("description", "")[:300]))
    return resp["result"]


def phone_call(cfg, user, text, flood_retries=2):
    """
    通过 CallMeBot 打 Telegram 语音电话（对方要先给真正的 @CallMeBot_txtbot 发过 /start）。
    免费线路忙（FLOOD）时隔 20 秒重拨，最多 flood_retries 次。
    """
    # CallMeBot 不认 %2B / %40，+ 和 @ 要原样放在 URL 里
    q = urllib.parse.urlencode({"user": user.strip(), "text": text[:250], "lang": cfg["call_lang"],
                                "rpt": 2, "cc": "missed"}, safe="@+", quote_via=urllib.parse.quote)
    cmd = ["curl", "-sS", "--max-time", "90", "https://api.callmebot.com/start.php?" + q]
    if cfg.get("proxy"):
        cmd[1:1] = ["-x", cfg["proxy"]]
    for attempt in range(flood_retries + 1):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=100)
        body = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", r.stdout)
        body = re.sub(r"<[^>]+>", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
        err = re.search(r"(Error:.*|ERROR.*|Warning!.*)", body)
        bad = re.search(r"ERROR|Error:|not authorized|not found|UserID:\s*-1", body, re.I)
        if r.returncode == 0 and not bad:
            log.info("打电话给 %s：已拨出", user)
            return True
        msg = (err.group(1) if err else (body or r.stderr.strip()))[:300]
        log.warning("打电话给 %s 失败：%s", user, msg)
        if "FLOOD" in body.upper() and attempt < flood_retries:
            log.info("CallMeBot 免费线路忙，20 秒后重拨（%d/%d）", attempt + 1, flood_retries)
            time.sleep(20)
            continue
        return False
    return False


def mention_text(cfg):
    """群里要 @ 的人：mention_users，没配就用 call_users 里的 @用户名（手机号没法 @）。"""
    users = cfg.get("mention_users") or [u for u in cfg["call_users"] if not u.strip().startswith("+")]
    return " ".join(u if u.startswith("@") else "@" + u for u in users)


class Outbox:
    """普通通知（启动、恢复、心跳……）：失败就排队，下一轮再发。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.queue = []

    def put(self, text, reply_to=None, photo=None, markup=None, html_extra=""):
        body = html.escape(text) + (("\n" + html_extra) if html_extra else "") + "\n[Mac %s]" % hhmm()
        self.queue.append({"text": body, "reply_to": reply_to, "photo": photo, "markup": markup})
        self.queue = self.queue[-20:]
        self.flush()

    def flush(self):
        while self.queue:
            item = self.queue[0]
            try:
                fields = {"chat_id": self.cfg["chat_id"], "reply_to_message_id": item["reply_to"],
                          "allow_sending_without_reply": True, "reply_markup": item.get("markup"),
                          "parse_mode": "HTML"}
                if item["photo"] and os.path.exists(item["photo"]):
                    fields["caption"] = item["text"][:1000]
                    tg_api(self.cfg, "sendPhoto", fields, {"photo": item["photo"]})
                else:
                    fields["text"] = item["text"][:4000]
                    tg_api(self.cfg, "sendMessage", fields)
                self.queue.pop(0)
                log.info("已推送：%s", html.unescape(item["text"].splitlines()[0]))
            except Exception as e:  # noqa: BLE001
                log.warning("%s（还有 %d 条待发）", e, len(self.queue))
                return


# ================================================================ 告警（带确认按钮）

MENU = {"inline_keyboard": [
    [{"text": "🟢 开始值班", "callback_data": "cmd:on"}, {"text": "🔴 结束值班", "callback_data": "cmd:off"}],
    [{"text": "📸 截云桌面时间", "callback_data": "cmd:shot"}, {"text": "📋 状态", "callback_data": "cmd:status"}],
    [{"text": "⚙️ 值班人员", "callback_data": "set:view"}, {"text": "🧪 测试告警", "callback_data": "cmd:test"}],
]}

BOT_COMMANDS = [
    {"command": "on", "description": "开始值班（开始监控）"},
    {"command": "off", "description": "结束值班（停止监控和报警）"},
    {"command": "shot", "description": "截一张云桌面右下角时间"},
    {"command": "status", "description": "查看状态"},
    {"command": "menu", "description": "显示按钮菜单"},
    {"command": "duty", "description": "值班人员设置（@ 谁、给谁打电话）"},
    {"command": "add", "description": "添加值班人员，例如 /add @username"},
    {"command": "del", "description": "删除值班人员，例如 /del @username"},
    {"command": "test", "description": "发一条测试告警"},
]

HELP_TEXT = ("命令：/on 开始值班  /off 结束值班  /shot 截时间  /status 状态  /test 测试告警\n"
             "值班人员：/duty 设置  /add @用户名  /del @用户名")

USER_RE = re.compile(r"(\+\d{6,15}|@?[A-Za-z][A-Za-z0-9_]{3,31})")


def norm_user(u):
    u = u.strip()
    return u if u.startswith("+") or u.startswith("@") else "@" + u

KIND_LABEL = {"check": "🚨 DUD 抽查", "msg": "📩 DUD 新消息", "fail": "⚠️ 监控异常", "test": "🧪 测试告警"}


def keyboard(aid, with_ack=True):
    rows = []
    if with_ack:
        rows.append([{"text": "✅ 确认（停止催促）", "callback_data": "ack:" + aid}])
    rows.append([{"text": "📸 重新截云桌面时间", "callback_data": "shot:" + aid}])
    return {"inline_keyboard": rows}


class Monitor:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.args = args
        self.state = load_state()
        self.state.setdefault("seen", {})
        self.state.setdefault("alerts", {})
        self.state.setdefault("update_offset", 0)
        if "duty" not in self.state:
            self.state["duty"] = [{"user": norm_user(u), "call": True} for u in cfg["call_users"]]
        self.outbox = Outbox(cfg)
        self.baseline = not self.state["seen"] and not args.alert_existing
        self.pending = {}
        self.fails = 0
        self.last_reason = ""
        self.fail_alert = None
        self.last_ok = None
        self.caffeinate = None
        self.next_scan = 0.0

    @property
    def alerts(self):
        return self.state["alerts"]

    # ---------- 创建 / 发送告警

    def new_alert(self, kind, text, shot=None, needs_ack=True, silent=False):
        aid = "%x" % int(time.time() * 1000)
        while aid in self.alerts:
            aid += "x"
        a = {"id": aid, "kind": kind, "text": text, "shot": shot, "needs_ack": needs_ack,
             "silent": silent, "created": time.time(), "sent": False, "msg_id": None,
             "photo": False, "acked": False, "closed": False, "calls": 0, "last_call": 0}
        self.alerts[aid] = a
        log.warning("%s", text.replace("\n", " | "))
        self.send_alert(a)
        return a

    def send_alert(self, a):
        cfg = self.cfg
        caption = html.escape(a["text"])
        if not a["silent"] and self.mentions_html():
            caption += "\n" + self.mentions_html()
        if a["needs_ack"]:
            caption += "\n\n%d 分钟内没人点「确认」会打电话催" % max(1, cfg["ack_timeout_seconds"] // 60)
        kb = keyboard(a["id"], a["needs_ack"])
        try:
            clock = None
            if a["shot"] and cfg["send_photo"] and os.path.exists(a["shot"]):
                if cfg["send_full_screenshot"]:
                    try:
                        tg_api(cfg, "sendPhoto", {"chat_id": cfg["chat_id"], "disable_notification": True,
                                                  "caption": "整个窗口（%s）" % hhmm(a["created"])},
                               {"photo": to_jpeg(a["shot"])})
                    except TgError as e:
                        log.warning("整窗截图发送失败：%s", e)
                try:
                    clock = crop_clock(cfg, a["shot"])
                except Exception as e:  # noqa: BLE001
                    log.warning("时间截图失败：%s", e)
            fields = {"chat_id": cfg["chat_id"], "reply_markup": kb, "disable_notification": a["silent"],
                      "parse_mode": "HTML"}
            if clock:
                fields["caption"] = caption[:1000]
                res = tg_api(cfg, "sendPhoto", fields, {"photo": clock})
                a["photo"] = True
            else:
                fields["text"] = caption[:4000]
                res = tg_api(cfg, "sendMessage", fields)
            a["msg_id"] = res["message_id"]
            a["sent"] = True
            a["caption"] = caption
            log.info("告警已推送 id=%s msg=%s", a["id"], a["msg_id"])
        except Exception as e:  # noqa: BLE001
            log.warning("告警推送失败（下一轮重试）：%s", e)

    def close_alert(self, a, note, keep_shot_button=True):
        a["closed"] = True
        if not a["sent"]:
            return
        text = (a.get("caption") or html.escape(a["text"])) + "\n\n" + html.escape(note)
        fields = {"chat_id": self.cfg["chat_id"], "message_id": a["msg_id"], "parse_mode": "HTML",
                  "reply_markup": keyboard(a["id"], False) if keep_shot_button else {"inline_keyboard": []}}
        try:
            if a["photo"]:
                fields["caption"] = text[:1000]
                tg_api(self.cfg, "editMessageCaption", fields)
            else:
                fields["text"] = text[:4000]
                tg_api(self.cfg, "editMessageText", fields)
        except TgError as e:
            log.warning("更新告警消息失败：%s", e)

    # ---------- 催促 / 打电话

    def escalate(self):
        cfg = self.cfg
        now = time.time()
        for a in list(self.alerts.values()):
            if a["closed"]:
                if now - a["created"] > 86400:
                    del self.alerts[a["id"]]
                continue
            if not a["sent"]:
                self.send_alert(a)
                continue
            if not a["needs_ack"] or a["acked"]:
                continue
            age = now - a["created"]
            if age > cfg["alert_expire_minutes"] * 60:
                self.close_alert(a, "⌛ %d 分钟没人确认，停止催促" % cfg["alert_expire_minutes"])
                continue
            if age < cfg["ack_timeout_seconds"]:
                continue
            if a["calls"] >= cfg["call_max_times"]:
                continue
            if a["calls"] and now - a["last_call"] < cfg["call_repeat_seconds"]:
                continue
            a["calls"] += 1
            a["last_call"] = now
            targets = self.call_targets()
            label = KIND_LABEL.get(a["kind"], "告警")
            self.outbox.put("📞 %s 已经 %d 分钟没人确认（第 %d/%d 次催）%s"
                            % (label, int(age // 60), a["calls"], cfg["call_max_times"],
                               "\n📞 正在打电话" if targets else ""),
                            reply_to=a["msg_id"], html_extra=self.mentions_html())
            for u in targets:
                try:
                    phone_call(cfg, u, cfg["call_text"])
                except Exception as e:  # noqa: BLE001
                    log.warning("打电话给 %s 失败：%s", u, e)

    # ---------- 群里的按钮 / 命令

    def poll_updates(self, wait):
        try:
            ups = tg_api(self.cfg, "getUpdates",
                         {"offset": self.state["update_offset"], "timeout": int(wait),
                          "allowed_updates": ["callback_query", "message", "chat_member"]},
                         timeout=int(wait))
        except Exception as e:  # noqa: BLE001
            log.warning("收按钮消息失败：%s", e)
            time.sleep(wait)
            return
        for u in ups:
            self.state["update_offset"] = u["update_id"] + 1
            try:
                self.learn_members(u)
                if "callback_query" in u:
                    self.on_callback(u["callback_query"])
                elif "message" in u:
                    self.on_message(u["message"])
            except Exception:  # noqa: BLE001
                log.exception("处理群消息出错")

    def right_chat(self, chat):
        return str((chat or {}).get("id")) == str(self.cfg["chat_id"])

    def on_callback(self, cq):
        msg = cq.get("message") or {}
        if not self.right_chat(msg.get("chat")):
            self.answer(cq, "不是监控群")
            return
        action, _, arg = (cq.get("data") or "").partition(":")
        frm = cq.get("from") or {}
        who = frm.get("first_name") or frm.get("username") or "有人"
        if action == "ack":
            a = self.alerts.get(arg)
            if not a:
                self.answer(cq, "这条提醒已经过期了")
            elif a["acked"]:
                self.answer(cq, "%s 已经确认过了" % a.get("acked_by", ""))
            else:
                a["acked"], a["acked_by"], a["acked_at"] = True, who, time.time()
                self.answer(cq, "已确认，不再催促")
                self.close_alert(a, "✅ %s 已确认（%s）" % (who, hhmm()))
                log.info("告警 %s 已被 %s 确认", arg, who)
        elif action == "shot":
            self.answer(cq, "正在截图……")
            self.send_fresh_clock(msg.get("message_id"), who)
        elif action == "cmd":
            self.answer(cq, "")
            if arg == "menu":
                self.edit_view(msg.get("message_id"), self.status_text() + "\n\n" + HELP_TEXT, MENU)
            elif arg == "status":
                self.edit_view(msg.get("message_id"), self.status_text(), MENU)
            else:
                self.run_command(arg, who, msg.get("message_id"))
        elif action == "set":
            self.on_settings(cq, arg, frm, msg.get("message_id"))
        else:
            self.answer(cq, "")

    def on_message(self, m):
        if not self.right_chat(m.get("chat")):
            return
        text = (m.get("text") or "").strip()
        who = (m.get("from") or {}).get("first_name", "")
        reply = m.get("reply_to_message") or {}
        if reply and reply.get("message_id") == self.state.get("pending_add") and not text.startswith("/"):
            self.state.pop("pending_add", None)
            self.add_duty(USER_RE.findall(text), who)
            return
        parts = text.split()
        cmd = parts[0].split("@")[0].lower() if parts else ""
        args = " ".join(parts[1:])
        if cmd == "/add":
            if args:
                self.add_duty(USER_RE.findall(args), who)
            else:
                self.ask_add()
        elif cmd == "/del":
            users = [norm_user(u) for u in USER_RE.findall(args)]
            done = [u for u in users if self.del_duty(u)]
            self.send_settings("已删除：%s" % " ".join(done) if done else "用法：/del @用户名（名单里要有这个人）")
        elif cmd == "/duty":
            self.send_settings()
        elif cmd.startswith("/"):
            self.run_command(cmd[1:], who, m.get("message_id"))

    # ---------- 群成员（Bot API 拿不到完整成员列表，只能记住“露过面”的人）

    @property
    def members(self):
        return self.state.setdefault("members", {})

    def remember(self, user):
        if not user or user.get("is_bot"):
            return
        uid = str(user["id"])
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or user.get("username") or uid
        self.members[uid] = {"id": user["id"], "name": name, "username": user.get("username") or "",
                             "seen": time.time()}
        # 手动按用户名加的值班人员，认出来以后补上 id（这样没用户名也能 @）
        un = ("@" + user["username"]).lower() if user.get("username") else None
        for d in self.duty:
            if not d.get("id") and un and (d.get("user") or "").lower() == un:
                d["id"], d["name"] = user["id"], name

    def forget(self, user):
        if user:
            self.members.pop(str(user.get("id")), None)

    def learn_members(self, u):
        m = u.get("message")
        if m and self.right_chat(m.get("chat")):
            self.remember(m.get("from"))
            for x in m.get("new_chat_members") or []:
                self.remember(x)
            if m.get("left_chat_member"):
                self.forget(m["left_chat_member"])
        cq = u.get("callback_query")
        if cq and self.right_chat((cq.get("message") or {}).get("chat")):
            self.remember(cq.get("from"))
        cm = u.get("chat_member")
        if cm and self.right_chat(cm.get("chat")):
            nm = cm.get("new_chat_member") or {}
            if nm.get("status") in ("left", "kicked"):
                self.forget(nm.get("user"))
            else:
                self.remember(nm.get("user"))

    def member_count(self):
        """群里总人数（不含 Bot 自己），缓存 5 分钟。"""
        now = time.time()
        if now - self.state.get("member_count_at", 0) > 300:
            try:
                self.state["member_count"] = tg_api(self.cfg, "getChatMemberCount", {"chat_id": self.cfg["chat_id"]})
                self.state["member_count_at"] = now
            except Exception as e:  # noqa: BLE001
                log.warning("读取群人数失败：%s", e)
        n = self.state.get("member_count")
        return n - 1 if n else None

    def load_admins(self):
        try:
            for adm in tg_api(self.cfg, "getChatAdministrators", {"chat_id": self.cfg["chat_id"]}):
                self.remember(adm.get("user"))
        except Exception as e:  # noqa: BLE001
            log.warning("读取群管理员失败：%s", e)

    # ---------- 值班人员

    @property
    def duty(self):
        return self.state.setdefault("duty", [])

    @staticmethod
    def dkey(d):
        return "i%d" % d["id"] if d.get("id") else d.get("user", "")

    def find_duty(self, key):
        for d in self.duty:
            if self.dkey(d).lower() == key.lower() or (d.get("user") or "").lower() == key.lower():
                return d
        return None

    def label(self, d):
        if d.get("id"):
            m = self.members.get(str(d["id"])) or {}
            name = m.get("name") or d.get("name") or str(d["id"])
            un = m.get("username") or (d.get("user") or "").lstrip("@")
            return name + (" @" + un if un and un != name else "")
        return d.get("user", "?")

    def call_user(self, d):
        """CallMeBot 要用户名或手机号。"""
        if d.get("user", "").startswith("+"):
            return d["user"]
        if d.get("id"):
            un = (self.members.get(str(d["id"])) or {}).get("username")
            if un:
                return "@" + un
        return d.get("user") if (d.get("user") or "").startswith("@") else None

    def mentions_html(self):
        if not self.duty:
            return html.escape(mention_text(self.cfg))
        out = []
        for d in self.duty:
            if d.get("id"):
                m = self.members.get(str(d["id"])) or {}
                text = ("@" + m["username"]) if m.get("username") else (m.get("name") or d.get("name") or "值班")
                out.append('<a href="tg://user?id=%d">%s</a>' % (d["id"], html.escape(text)))
            elif (d.get("user") or "").startswith("@"):
                out.append(html.escape(d["user"]))
        return " ".join(out)

    def mentions(self):
        if not self.duty:
            return mention_text(self.cfg)
        return "、".join(self.label(d) for d in self.duty)

    def call_targets(self):
        if self.duty:
            return [u for u in (self.call_user(d) for d in self.duty if d.get("call")) if u]
        return list(self.cfg["call_users"])

    def add_duty(self, users, who=""):
        added = []
        for u in users:
            u = norm_user(u)
            if self.find_duty(u):
                continue
            entry = {"user": u, "call": True}
            for m in self.members.values():
                if m.get("username") and "@" + m["username"].lower() == u.lower():
                    entry.update(id=m["id"], name=m["name"])
            self.duty.append(entry)
            added.append(u)
        if added:
            log.info("%s 添加值班人员：%s", who, added)
            self.save()
        self.send_settings(("已添加：%s" % " ".join(added)) if added else "没有新加的人（已经在名单里，或者格式不对）")

    def del_duty(self, key):
        d = self.find_duty(key)
        if d:
            self.duty.remove(d)
            self.save()
            return True
        return False

    def settings_view(self, note=""):
        lines = ["⚙️ 值班人员：点名字 ✅ 勾选 / ⬜ 取消，点 📞 切换是否打电话"]
        if note:
            lines.append("（%s）" % note)
        lines.append("当前：%s" % (self.mentions() if self.duty else "没人（告警不会 @，也不会打电话）"))
        rows = []
        for d in self.duty:
            cu = self.call_user(d)
            call_btn = ("📞 打电话" if d.get("call") else "🔕 不打电话") if cu else "🚫 没用户名"
            rows.append([{"text": "✅ " + self.label(d)[:28], "callback_data": "set:t:" + self.dkey(d)},
                         {"text": call_btn, "callback_data": "set:c:" + self.dkey(d)}])
        others = [m for m in self.members.values() if not self.find_duty("i%d" % m["id"])]
        others.sort(key=lambda m: -m.get("seen", 0))
        for m in others[:30]:
            text = m["name"] + (" @" + m["username"] if m.get("username") else "")
            rows.append([{"text": "⬜ " + text[:30], "callback_data": "set:t:i%d" % m["id"]}])
        total = self.member_count()
        known = len(self.members)
        if total:
            lines.append("\nBot 已认识 %d / 群里共 %d 人%s" % (
                known, total, "" if known >= total else "（缺的人点「📣 让大家报到」，或者在群里说句话）"))
        else:
            lines.append("\nBot 已认识 %d 人" % known)
        lines.append("提示：把 Bot 设成群管理员，群里谁说话它就自动认识谁")
        lines.append("打电话需要本人先给真正的 @CallMeBot_txtbot 发 /start")
        rows.append([{"text": "📣 让大家报到", "callback_data": "set:roll"},
                     {"text": "🔄 刷新", "callback_data": "set:refresh"}])
        rows.append([{"text": "➕ 按用户名/手机号添加", "callback_data": "set:add"},
                     {"text": "🗑 清空", "callback_data": "set:clear"}])
        rows.append([{"text": "⬅️ 返回菜单", "callback_data": "cmd:menu"}])
        return "\n".join(lines), {"inline_keyboard": rows}

    def send_settings(self, note=""):
        text, kb = self.settings_view(note)
        self.outbox.put(text, markup=kb)

    def edit_view(self, message_id, text, kb):
        try:
            tg_api(self.cfg, "editMessageText", {"chat_id": self.cfg["chat_id"], "message_id": message_id,
                                                 "text": text[:4000], "reply_markup": kb})
        except TgError as e:
            if "not modified" not in str(e):
                log.warning("更新消息失败：%s", e)
                self.outbox.put(text, markup=kb)

    def edit_settings(self, message_id, note=""):
        text, kb = self.settings_view(note)
        try:
            tg_api(self.cfg, "editMessageText", {"chat_id": self.cfg["chat_id"], "message_id": message_id,
                                                 "text": text, "reply_markup": kb})
        except TgError as e:
            if "not modified" not in str(e):
                log.warning("更新设置菜单失败：%s", e)
                self.send_settings(note)

    def ask_add(self):
        try:
            r = tg_api(self.cfg, "sendMessage", {
                "chat_id": self.cfg["chat_id"],
                "text": "回复这条消息，输入用户名或手机号（多个用空格隔开），例如：@han20211 +84901234567",
                "reply_markup": {"force_reply": True, "input_field_placeholder": "@用户名"}})
            self.state["pending_add"] = r["message_id"]
        except TgError as e:
            log.warning("发送添加提示失败：%s", e)

    ROLL_KB = {"inline_keyboard": [[{"text": "🙋 我在", "callback_data": "set:here"},
                                    {"text": "✅ 我来值班", "callback_data": "set:me"}]]}

    def roll_text(self):
        names = [m["name"] + (" @" + m["username"] if m.get("username") else "")
                 for m in sorted(self.members.values(), key=lambda m: m.get("seen", 0))]
        total = self.member_count()
        return ("📣 报到：请每个人点一下「🙋 我在」，Bot 就认识你了；要值班的直接点「✅ 我来值班」\n\n"
                "已认识（%d%s）：%s\n值班：%s" % (len(names), "/%d" % total if total else "",
                                              "、".join(names) or "还没有", self.mentions() or "没人"))

    def roll_call(self):
        self.outbox.put(self.roll_text(), markup=self.ROLL_KB)

    def on_settings(self, cq, arg, frm, message_id):
        sub, _, key = arg.partition(":")
        note, edit = "", True
        if sub == "view":
            self.answer(cq, "")
            self.load_admins()
            self.edit_settings(message_id)
            return
        if sub == "add":
            self.answer(cq, "")
            self.ask_add()
            return
        if sub == "roll":
            self.answer(cq, "已在群里发了报到按钮")
            self.roll_call()
            self.edit_settings(message_id, "已发报到按钮，大家点完后点「🔄 刷新」")
            return
        if sub == "here":
            self.answer(cq, "Bot 已经认识你了")
            self.save()
            self.edit_view(message_id, self.roll_text(), self.ROLL_KB)
            return
        if sub == "me":
            key = "i%d" % frm["id"]
            if self.find_duty(key):
                self.answer(cq, "你已经在值班名单里了")
            else:
                m = self.members.get(str(frm["id"])) or {}
                d = {"id": frm["id"], "name": m.get("name", frm.get("first_name", "")), "call": True}
                if frm.get("username"):
                    d["user"] = "@" + frm["username"]
                self.duty.append(d)
                self.save()
                self.answer(cq, "已把你加入值班")
                log.info("值班人员设置：%s 自己加入值班", d["name"])
            self.edit_view(message_id, self.roll_text(), self.ROLL_KB)
            return
        if sub == "t":
            d = self.find_duty(key)
            if d:
                self.duty.remove(d)
                note = "已取消 %s" % self.label(d)
            elif key.startswith("i") and key[1:].isdigit():
                m = self.members.get(key[1:]) or {}
                d = {"id": int(key[1:]), "name": m.get("name", ""), "call": True}
                if m.get("username"):
                    d["user"] = "@" + m["username"]
                self.duty.append(d)
                note = "已加入 %s" % self.label(d)
        elif sub == "c":
            d = self.find_duty(key)
            if d and not self.call_user(d):
                self.answer(cq, "这个人没有 Telegram 用户名，CallMeBot 打不了电话，只能 @", alert=True)
                return
            if d:
                d["call"] = not d.get("call")
                note = "%s：%s" % (self.label(d), "打电话" if d["call"] else "不打电话")
        elif sub == "refresh":
            self.load_admins()
            note = "已刷新，Bot 认识 %d 人" % len(self.members)
        elif sub == "clear":
            self.state["duty"] = []
            note = "已清空"
        log.info("值班人员设置（%s）：%s", frm.get("first_name", ""), note)
        self.save()
        self.answer(cq, note)
        if edit:
            self.edit_settings(message_id, note)
        else:
            self.send_settings(note)

    def run_command(self, cmd, who, reply_to):
        if cmd in ("on", "start_duty"):
            self.set_enabled(True, who)
        elif cmd in ("off", "stop_duty"):
            self.set_enabled(False, who)
        elif cmd == "shot":
            self.send_fresh_clock(reply_to, who)
        elif cmd == "status":
            self.outbox.put(self.status_text(), reply_to=reply_to, markup=MENU)
        elif cmd == "test":
            self.test_alert()
        elif cmd in ("menu", "start", "help"):
            self.outbox.put(self.status_text() + "\n\n" + HELP_TEXT, markup=MENU)

    def status_text(self):
        open_ = [a for a in self.alerts.values() if not a["closed"] and a["needs_ack"] and not a["acked"]]
        if not self.enabled:
            head = "🔴 未值班（不监控、不报警）"
        elif self.fails:
            head = "🟠 值班中，但监控异常：" + self.last_reason
        else:
            head = "🟢 值班中，监控正常"
        return "📋 %s\n值班人员：%s\n值班开始：%s\n上次正常扫描：%s\n未确认告警：%d 条" % (
            head, self.mentions() or "（没设置）", hhmm(self.state.get("enabled_at")) if self.enabled else "-",
            hhmm(self.last_ok) if self.last_ok else "-", len(open_))

    @property
    def enabled(self):
        return bool(self.state.get("enabled"))

    def set_enabled(self, on, who=""):
        if on == self.enabled:
            self.outbox.put("已经是%s状态了" % ("值班" if on else "未值班"), markup=MENU)
            return
        self.state["enabled"] = on
        self.state["enabled_at"] = time.time()
        self.fails, self.last_reason, self.pending = 0, "", {}
        if on:
            self.baseline = True      # 开始值班时列表里已有的消息不提醒
            self.next_scan = 0.0
            self.keep_display_on(True)
            self.outbox.put("🟢 开始值班%s\n每 %ss 检查一次；有抽查会推送并 @，%d 分钟不确认会打电话"
                            % ("（%s）" % who if who else "", self.cfg["interval_seconds"],
                               max(1, self.cfg["ack_timeout_seconds"] // 60)), markup=MENU)
        else:
            self.keep_display_on(False)
            for a in self.alerts.values():
                if not a["closed"]:
                    self.close_alert(a, "🔴 已结束值班，停止催促")
            if self.fail_alert:
                self.fail_alert = None
            self.outbox.put("🔴 结束值班%s，停止监控和报警" % ("（%s）" % who if who else ""), markup=MENU)
        log.info("值班状态 → %s（%s）", "开" if on else "关", who)
        self.save()

    def keep_display_on(self, on):
        """值班时额外用 caffeinate -d 保持屏幕常亮（截图要用）；不值班时放开。"""
        if on and not self.caffeinate:
            try:
                self.caffeinate = subprocess.Popen(["caffeinate", "-d", "-w", str(os.getpid())])
            except OSError as e:
                log.warning("caffeinate 启动失败：%s", e)
        elif not on and self.caffeinate:
            self.caffeinate.terminate()
            self.caffeinate = None

    def test_alert(self):
        shot = None
        try:
            shot = keep_alert_shot(capture_now(self.cfg, LAST_SHOT), self.cfg["keep_alert_shots"])
        except Exception as e:  # noqa: BLE001
            log.warning("测试告警截图失败：%s", e)
        self.new_alert("test", "🧪 测试告警（不是真的抽查）\n点「确认」试试；不点的话 %d 秒后会 @ + 打电话"
                       % self.cfg["ack_timeout_seconds"], shot)

    def answer(self, cq, text, alert=False):
        try:
            tg_api(self.cfg, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": text[:190],
                                                     "show_alert": alert})
        except TgError as e:
            log.warning("answerCallbackQuery 失败：%s", e)

    def send_fresh_clock(self, reply_to, who=""):
        try:
            capture_now(self.cfg, FRESH_SHOT)
            clock = crop_clock(self.cfg, FRESH_SHOT)
            self.outbox.put("🕐 云桌面当前时间截图" + ("（%s 要的）" % who if who else ""),
                            reply_to=reply_to, photo=clock)
        except Exception as e:  # noqa: BLE001
            self.outbox.put("📸 截图失败：%s" % e, reply_to=reply_to)

    # ---------- 一次扫描

    def scan(self):
        cfg = self.cfg
        try:
            win = find_window(cfg)
            if not win:
                raise Unhealthy("找不到 Citrix 窗口（Citrix 掉线了、被关了，或者被最小化了？）")
            capture(win, LAST_SHOT)
            _, lines = ocr(LAST_SHOT, cfg)
            if not lines:
                raise Unhealthy("截图里识别不到文字（可能锁屏了、黑屏，或者 Citrix 断开了）")
            events, found = analyze(lines, cfg)
            if cfg["require_name_visible"] and not found:
                raise Unhealthy("对话列表里看不到“DUD线上测试”（Telegram 关了、切到别的界面，或者列表被挡住了？）")
        except Unhealthy as e:
            self.on_failure(str(e))
            return
        except Exception as e:  # noqa: BLE001
            log.exception("扫描出错")
            self.on_failure("程序出错：%s" % e)
            return

        self.last_ok = time.time()
        if self.fails:
            log.info("恢复正常（之前连续失败 %d 次）", self.fails)
        if self.fail_alert:
            if not self.fail_alert["closed"]:
                self.close_alert(self.fail_alert, "✅ 已自动恢复（%s）" % hhmm())
            self.outbox.put("✅ 监控恢复正常")
            self.fail_alert = None
        self.fails = 0
        self.handle_events(events)

    def on_failure(self, reason):
        self.fails += 1
        self.last_reason = reason
        log.warning("[%d] %s", self.fails, reason)
        if self.fails >= self.cfg["alert_after_failures"] and not self.fail_alert:
            self.fail_alert = self.new_alert(
                "fail", "⚠️ 监控异常（连续 %d 次）\n%s\n\n抽查来了可能收不到提醒，尽快看一下 Mac / Citrix" % (self.fails, reason),
                needs_ack=self.cfg["ack_failure_alerts"])

    def handle_events(self, events):
        cfg = self.cfg
        now = time.time()
        seen = self.state["seen"]
        for k in [k for k, ts in seen.items() if now - ts > cfg["seen_expire_hours"] * 3600]:
            del seen[k]

        this_scan = set()
        for e in events:
            if not e["time"]:
                continue
            if e["own"] and not e["is_check"]:
                key = "own|%s|%s" % (norm(e["name"]), e["time"])
                if key not in seen:
                    seen[key] = now
                    log.info("自己发的消息，不提醒：%s %s %s", e["name"], e["time"], e["preview"])
                continue
            if e["is_check"]:
                key = "check|" + e["time"]
            elif cfg["alert_on_any_dud_message"]:
                key = "msg|%s|%s" % (norm(e["name"]), e["time"])
            else:
                continue
            if key in seen or key in this_scan:
                continue
            this_scan.add(key)
            if self.baseline:
                seen[key] = now
                log.info("启动时已经存在，不提醒：%s %s", e["name"], e["time"])
                continue
            self.pending[key] = self.pending.get(key, 0) + 1
            if self.pending[key] < cfg["confirm_scans"]:
                continue
            seen[key] = now
            self.pending.pop(key, None)
            shot = keep_alert_shot(LAST_SHOT, cfg["keep_alert_shots"])
            preview = e["preview"][:200] or "（没认出来，可能是图片或很短的消息）"
            if e["is_check"]:
                self.new_alert("check", "🚨 DUD 抽查！\n对话：%s\n时间：%s\n预览：%s\n\n"
                                        "远程连 Mac → 把时间截图发给他 + 回复 1" % (e["name"], e["time"], preview), shot)
            else:
                recent = [a for a in self.alerts.values() if a["kind"] == "check"
                          and now - a["created"] < cfg["self_reply_window_minutes"] * 60]
                if recent:
                    self.new_alert("msg", "📩 DUD 对话有新消息（离上次抽查不久，可能是自己刚回的）\n对话：%s\n时间：%s\n预览：%s"
                                   % (e["name"], e["time"], preview), shot, needs_ack=False, silent=True)
                else:
                    self.new_alert("msg", "📩 DUD 对话有新消息（没认出是不是抽查，看一眼截图）\n对话：%s\n时间：%s\n预览：%s"
                                   % (e["name"], e["time"], preview), shot)
        for k in list(self.pending):
            if k not in this_scan:
                del self.pending[k]
        self.baseline = False

    def heartbeat(self):
        hours = self.cfg["heartbeat_hours"] or []
        now = datetime.datetime.now()
        key = now.strftime("%Y-%m-%d-%H")
        if self.enabled and now.hour in hours and self.state.get("heartbeat") != key:
            self.state["heartbeat"] = key
            self.outbox.put("💓 值班监控运行中，" + (("当前异常：" + self.last_reason) if self.fails else "一切正常"))

    def save(self):
        try:
            save_state(self.state)
        except OSError as e:
            log.warning("保存 state.json 失败：%s", e)

    # ---------- 主循环

    def run(self):
        cfg = self.cfg
        log.info("zf-check 启动，值班状态=%s，窗口=%s，电话=%s", "开" if self.enabled else "关",
                 cfg["window_owners"], self.call_targets() or "未配置")
        try:
            tg_api(cfg, "setMyCommands", {"commands": BOT_COMMANDS})
        except Exception as e:  # noqa: BLE001
            log.warning("设置命令菜单失败：%s", e)
        self.load_admins()
        if self.enabled:
            self.keep_display_on(True)
        self.outbox.put("🤖 zf-check 已启动（%s）\n%s" % (socket.gethostname(), self.status_text()), markup=MENU)
        if self.args.on and not self.enabled:
            self.set_enabled(True, "启动参数")
        if self.args.test_alert:
            self.test_alert()
        self.next_scan = 0.0
        while True:
            if time.time() >= self.next_scan:
                self.next_scan = time.time() + cfg["interval_seconds"]
                if self.enabled:
                    self.scan()
                    self.escalate()
                    self.heartbeat()
                self.outbox.flush()
                self.save()
            # 等下一次扫描的这段时间，用来长轮询群里的按钮/命令
            self.poll_updates(max(1, min(25, self.next_scan - time.time())))


# ================================================================ 状态

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def keep_alert_shot(src, keep):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(SHOTS_DIR, "alert-%s.png" % stamp)
    shutil.copyfile(src, dst)
    olds = sorted(f for f in os.listdir(SHOTS_DIR)
                  if f.startswith("alert-") and f.endswith(".png") and not f.endswith("-clock.png"))
    for f in (olds[:-keep] if keep > 0 else []):
        for p in (f, f[:-4] + "-clock.png", f[:-4] + ".jpg"):
            try:
                os.remove(os.path.join(SHOTS_DIR, p))
            except OSError:
                pass
    return dst


# ================================================================ 命令

def cmd_windows(cfg, args):
    ensure_helper()
    wins = [w for w in list_windows() if w.get("layer", 0) == 0 and w["w"] >= 100 and w["h"] >= 100]
    wins.sort(key=lambda w: w["w"] * w["h"], reverse=True)
    print("%-8s %-28s %-6s %-12s %s" % ("id", "owner", "屏幕上", "大小", "标题"))
    for w in wins:
        print("%-8d %-28s %-6s %-12s %s" % (w["id"], w["owner"][:28], "是" if w.get("onscreen") else "否",
                                           "%dx%d" % (w["w"], w["h"]), w.get("name") or ""))
    print("\n标题都是空的话，说明终端还没有“屏幕录制”权限（不影响 owner 匹配）。")
    win = find_window(cfg)
    print("按 config 匹配到的窗口：%s" % (("id=%d %s %dx%d" % (win["id"], win["owner"], win["w"], win["h"])) if win else "没有"))


def cmd_debug(cfg, args):
    ensure_helper()
    win = find_window(cfg)
    if not win:
        print("没找到 Citrix 窗口（window_owners=%s）。先运行 python3 zfcheck.py windows 看看窗口叫什么。"
              % cfg["window_owners"])
        sys.exit(1)
    print("窗口：id=%d owner=%s 标题=%s 大小=%dx%d 屏幕上=%s"
          % (win["id"], win["owner"], win.get("name"), win["w"], win["h"], win.get("onscreen")))
    t0 = time.time()
    capture(win, DEBUG_SHOT)
    t1 = time.time()
    res, lines = ocr(DEBUG_SHOT, cfg)
    t2 = time.time()
    print("截图 %s（%dx%d，%.1fs），OCR %.1fs，共 %d 行，region 内 %d 行\n"
          % (DEBUG_SHOT, res["width"], res["height"], t1 - t0, t2 - t1, len(res["lines"]), len(lines)))
    print("   x      y      w      h    置信度  文字")
    for l in lines:
        print("%.3f  %.3f  %.3f  %.3f  %.2f   %s" % (l["x"], l["y"], l["w"], l["h"], l["conf"], l["text"]))
    events, found = analyze(lines, cfg)
    print("\n—— 找到 %d 个 DUD 对话 ——" % len(events))
    for e in events:
        print("名字=%s | 时间=%s | 自己发的=%s | 抽查=%s\n  预览=%s" % (
            e["name"], e["time"], "是" if e["own"] else "否", "是" if e["is_check"] else "否", e["preview"]))
    if not found:
        print("没认出 DUD 对话：看上面的文字里有没有 “DUD线上测试”，没有的话把输出发给我。")
    clock = crop_clock(cfg, DEBUG_SHOT)
    print("\n时间截图：%s（打开看看是不是右下角的时间和日期，不对就调 clock_region）" % clock)


def cmd_test_push(cfg, args):
    ensure_helper()
    clock = os.path.splitext(DEBUG_SHOT)[0] + "-clock.png"
    fields = {"chat_id": cfg["chat_id"], "reply_markup": keyboard("test", True)}
    text = "✅ zf-check 测试推送（%s）\n能看到这条说明 Bot 和群都配好了。按钮在这里点不会有反应（run 起来才会）。" % socket.gethostname()
    if os.path.exists(clock):
        fields["caption"] = text
        tg_api(cfg, "sendPhoto", fields, {"photo": clock})
    else:
        fields["text"] = text
        tg_api(cfg, "sendMessage", fields)
    print("发送成功" + ("（附带了 debug 的时间截图）" if os.path.exists(clock) else "（先跑 debug 就会带上时间截图）"))


def cmd_test_call(cfg, args):
    duty = load_state().get("duty")
    targets = [d["user"] for d in duty if d.get("call")] if duty else cfg["call_users"]
    if not targets:
        sys.exit("没有要打电话的人：在群里 /duty 添加值班人员，或者在 config.json 的 call_users 里填")
    for u in targets:
        print("打给 %s ……" % u)
        print("  结果：%s" % ("CallMeBot 已接受" if phone_call(cfg, u, "这是测试电话。" + cfg["call_text"]) else "失败，看上面的报错"))
    print("如果没接到：确认这个账号给 @CallMeBot_txtbot 发过 /start；免费服务有时会排队几十秒。")


_LOCK = None


def single_instance():
    """同一个目录只允许一个 run 在跑（手动启动 + 开机启动时避免重复告警）。"""
    global _LOCK
    import fcntl
    _LOCK = open(os.path.join(BASE, ".zfcheck.lock"), "w")
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("zf-check 已经在运行了，这次不再启动。要重启的话先运行 ./stop.sh")
        sys.exit(0)
    _LOCK.write(str(os.getpid()))
    _LOCK.flush()


def cmd_run(cfg, args):
    single_instance()
    ensure_helper()
    if not cfg["bot_token"] or not cfg["chat_id"]:
        sys.exit("先在 config.json 里填好 bot_token 和 chat_id")
    os.makedirs(SHOTS_DIR, exist_ok=True)
    Monitor(cfg, args).run()


def main():
    p = argparse.ArgumentParser(description="DUD 抽查提醒（Mac 端）")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("windows", help="列出窗口")
    sub.add_parser("debug", help="截一次图并打印 OCR 结果")
    sub.add_parser("test-push", help="发一条测试推送")
    sub.add_parser("test-call", help="打一次测试电话")
    r = sub.add_parser("run", help="常驻监控")
    r.add_argument("--alert-existing", action="store_true",
                   help="第一次启动时，列表里已经有的抽查也推送（默认只记下来不推）")
    r.add_argument("--test-alert", action="store_true", help="启动时发一条测试告警，用来试确认按钮和打电话")
    r.add_argument("--on", action="store_true", help="启动后直接进入值班状态（默认保持上次的状态）")
    args = p.parse_args()
    if not args.cmd:
        p.print_help()
        return
    if sys.platform != "darwin":
        sys.exit("这个脚本只能在 macOS 上运行")
    setup_logging(args.cmd == "run")
    cfg = load_config()
    {"windows": cmd_windows, "debug": cmd_debug, "test-push": cmd_test_push,
     "test-call": cmd_test_call, "run": cmd_run}[args.cmd](cfg, args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止")
