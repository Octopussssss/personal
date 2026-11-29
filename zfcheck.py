#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DUD 抽查提醒（Mac 端）

定时截取 Citrix 窗口 → macOS Vision OCR → 在 Telegram 对话列表里找
“DUD线上测试” 的新抽查消息 → 用 Telegram Bot 推送到指定群。
只做提醒，不碰值班账号，不在云桌面里运行任何东西。

用法：
  python3 zfcheck.py windows     列出窗口，确认 Citrix 窗口的名字
  python3 zfcheck.py debug       截一次图 + OCR + 打印识别结果（不推送）
  python3 zfcheck.py test-push   往群里发一条测试消息（带上次 debug 的截图）
  python3 zfcheck.py run         常驻监控

只用 Python 3.9 标准库 + 系统自带的 screencapture / sips / curl / swiftc。
"""

import argparse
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
from logging.handlers import RotatingFileHandler

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
HELPER_SRC = os.path.join(BASE, "zfhelper.swift")
HELPER_BIN = os.path.join(BASE, "bin", "zfhelper")
STATE_PATH = os.path.join(BASE, "state.json")
SHOTS_DIR = os.path.join(BASE, "shots")
LAST_SHOT = os.path.join(SHOTS_DIR, "last.png")
DEBUG_SHOT = os.path.join(SHOTS_DIR, "debug.png")
LOG_PATH = os.path.join(BASE, "zfcheck.log")

DEFAULTS = {
    "bot_token": "",
    "chat_id": "",
    "proxy": "",
    "interval_seconds": 15,
    "window_owners": ["Citrix Viewer"],
    "window_title_contains": "",
    "region": [0, 0, 0.55, 0.95],
    "ocr_languages": ["zh-Hans", "en-US"],
    "name_keywords": ["DUD线上测试", "DUD线上", "线上测试"],
    "content_keywords": ["ZF-DA", "抽查", "这里是ZF"],
    "alert_on_any_dud_message": True,
    "send_photo": True,
    "confirm_scans": 1,
    "alert_after_failures": 4,
    "require_name_visible": True,
    "heartbeat_hours": [],
    "seen_expire_hours": 20,
    "keep_alert_shots": 50,
}

TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")

log = logging.getLogger("zfcheck")


class Unhealthy(Exception):
    """监控本身出了问题（窗口不见了、截图是黑的……）。"""


# ---------------------------------------------------------------- 基础工具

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
            user = json.load(f)
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    return cfg


def norm(s):
    """统一全角符号、去空白、转大写，方便匹配 OCR 结果。"""
    s = s.replace("：", ":").replace("－", "-").replace("—", "-").replace("–", "-")
    s = re.sub(r"\s+", "", s)
    return s.upper()


def find_time(text):
    last = None
    for m in TIME_RE.finditer(norm(text)):
        last = m
    if not last:
        return None
    return "%02d:%s" % (int(last.group(1)), last.group(2))


def ensure_helper():
    if os.path.exists(HELPER_BIN) and os.path.getmtime(HELPER_BIN) >= os.path.getmtime(HELPER_SRC):
        return
    if not shutil.which("swiftc"):
        sys.exit("找不到 swiftc。请先安装 Xcode Command Line Tools：xcode-select --install")
    os.makedirs(os.path.dirname(HELPER_BIN), exist_ok=True)
    log.info("第一次运行，正在编译 zfhelper（大概 10–30 秒）……")
    r = subprocess.run(["swiftc", "-O", HELPER_SRC, "-o", HELPER_BIN],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("编译 zfhelper 失败：\n" + r.stderr)
    log.info("zfhelper 编译完成")


def helper(*args, timeout=60):
    r = subprocess.run([HELPER_BIN] + list(args), capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("zfhelper %s 失败：%s" % (args[0], r.stderr.strip()))
    return json.loads(r.stdout)


# ---------------------------------------------------------------- 截图 + OCR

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
      - 同一行右边的 HH:MM 是最后一条消息的时间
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

        # 同一行、在名字右边、很短的文字 → 时间
        t, t_x = None, None
        for j, o in enumerate(lines):
            if j == i or o["x"] <= l["x"] or len(o["norm"]) > 8:
                continue
            if abs(o["cy"] - l["cy"]) <= 0.7 * max(h, o["h"]):
                tt = find_time(o["text"])
                if tt and (t_x is None or o["x"] > t_x):
                    t, t_x = tt, o["x"]
        if t is None:
            t = find_time(l["text"])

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
            "preview": preview,
            "is_check": any(k in blob for k in content_kws),
            "y": round(l["cy"], 3),
        })
    return events, bool(events)


# ---------------------------------------------------------------- 推送

def to_jpeg(png):
    jpg = os.path.splitext(png)[0] + ".jpg"
    r = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "75",
                        "-Z", "2000", png, "--out", jpg], capture_output=True, text=True, timeout=30)
    return jpg if r.returncode == 0 and os.path.exists(jpg) else png


def tg_send(cfg, text, photo=None):
    if not cfg["bot_token"] or not cfg["chat_id"]:
        raise RuntimeError("config.json 里还没填 bot_token / chat_id")
    method = "sendPhoto" if photo else "sendMessage"
    url = "https://api.telegram.org/bot%s/%s" % (cfg["bot_token"], method)
    cmd = ["curl", "-sS", "--max-time", "30", "-X", "POST", url,
           "--form-string", "chat_id=%s" % cfg["chat_id"]]
    if cfg.get("proxy"):
        cmd += ["-x", cfg["proxy"]]
    if photo:
        cmd += ["-F", "photo=@%s" % photo, "--form-string", "caption=" + text[:1000]]
    else:
        cmd += ["--form-string", "text=" + text[:4000]]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    try:
        resp = json.loads(r.stdout)
    except ValueError:
        resp = {}
    if not resp.get("ok"):
        detail = resp.get("description") or r.stderr.strip() or r.stdout.strip()
        raise RuntimeError("推送失败：%s" % detail[:300])


class Outbox:
    """推送失败就排队，下一轮再发；照片发不出去 3 次就只发文字。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.queue = []

    def put(self, text, photo=None):
        stamp = datetime.datetime.now().strftime("%m-%d %H:%M:%S")
        self.queue.append({"text": "%s\n[Mac %s]" % (text, stamp), "photo": photo, "tries": 0})
        self.queue = self.queue[-20:]
        self.flush()

    def flush(self):
        while self.queue:
            item = self.queue[0]
            photo = item["photo"] if item["photo"] and item["tries"] < 3 and os.path.exists(item["photo"]) else None
            try:
                tg_send(self.cfg, item["text"], photo)
                self.queue.pop(0)
                log.info("已推送：%s", item["text"].splitlines()[0])
            except Exception as e:
                item["tries"] += 1
                log.warning("%s（还有 %d 条待发）", e, len(self.queue))
                return


# ---------------------------------------------------------------- 状态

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
    olds = sorted(f for f in os.listdir(SHOTS_DIR) if f.startswith("alert-") and f.endswith(".png"))
    for f in olds[:-keep] if keep > 0 else []:
        try:
            os.remove(os.path.join(SHOTS_DIR, f))
        except OSError:
            pass
    return dst


# ---------------------------------------------------------------- 命令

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
        print("名字=%s | 时间=%s | 抽查=%s\n  预览=%s" % (e["name"], e["time"], "是" if e["is_check"] else "否", e["preview"]))
    if not found:
        print("没认出 DUD 对话：看上面的文字里有没有 “DUD线上测试”，没有的话把输出发给我。")


def cmd_test_push(cfg, args):
    photo = None
    if cfg["send_photo"] and os.path.exists(DEBUG_SHOT):
        photo = to_jpeg(DEBUG_SHOT)
    tg_send(cfg, "✅ zf-check 测试推送（%s）\n能看到这条说明 Bot 和群都配好了。" % socket.gethostname(), photo)
    print("发送成功" + ("（附带了 debug 截图）" if photo else ""))


def cmd_run(cfg, args):
    ensure_helper()
    if not cfg["bot_token"] or not cfg["chat_id"]:
        sys.exit("先在 config.json 里填好 bot_token 和 chat_id")
    os.makedirs(SHOTS_DIR, exist_ok=True)

    state = load_state()
    seen = state.get("seen", {})
    baseline = not seen and not args.alert_existing
    outbox = Outbox(cfg)
    fails, fail_alerted, last_reason = 0, False, ""
    pending = {}  # key -> 连续看到的次数（confirm_scans 用）
    expire = cfg["seen_expire_hours"] * 3600

    log.info("开始监控，每 %ss 一次，窗口=%s", cfg["interval_seconds"], cfg["window_owners"])
    outbox.put("🟢 DUD 抽查监控已启动（%s）" % socket.gethostname())

    while True:
        started = time.time()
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

            if fail_alerted:
                outbox.put("✅ 监控恢复正常")
            fails, fail_alerted = 0, False

            now = time.time()
            for k in [k for k, ts in seen.items() if now - ts > expire]:
                del seen[k]

            this_scan = set()
            for e in events:
                if not e["time"]:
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
                if baseline:
                    seen[key] = now
                    log.info("启动时已经存在，不提醒：%s %s", e["name"], e["time"])
                    continue
                pending[key] = pending.get(key, 0) + 1
                if pending[key] < cfg["confirm_scans"]:
                    continue
                seen[key] = now
                pending.pop(key, None)
                if e["is_check"]:
                    text = ("🚨 DUD 抽查！\n对话：%s\n时间：%s\n预览：%s\n\n"
                            "尽快远程连 Mac：截云桌面右下角时间 + 回复 1") % (e["name"], e["time"], e["preview"][:200])
                else:
                    text = ("📩 DUD 对话有新消息（不确定是不是抽查，看一眼截图）\n对话：%s\n时间：%s\n预览：%s\n"
                            "如果是自己刚回的 1，可以忽略") % (e["name"], e["time"], e["preview"][:200] or "（没认出来，可能是图片或很短的消息）")
                log.warning(text.replace("\n", " | "))
                shot = keep_alert_shot(LAST_SHOT, cfg["keep_alert_shots"])
                outbox.put(text, to_jpeg(shot) if cfg["send_photo"] else None)
            for k in list(pending):
                if k not in this_scan:
                    del pending[k]
            baseline = False

        except Unhealthy as e:
            fails += 1
            last_reason = str(e)
            log.warning("[%d] %s", fails, last_reason)
        except Exception as e:  # noqa: BLE001
            fails += 1
            last_reason = "程序出错：%s" % e
            log.exception("扫描出错")

        if fails >= cfg["alert_after_failures"] and not fail_alerted:
            outbox.put("⚠️ 监控异常（连续 %d 次）：%s" % (fails, last_reason))
            fail_alerted = True

        outbox.flush()

        hb_hours = cfg["heartbeat_hours"] or []
        nowdt = datetime.datetime.now()
        hb_key = nowdt.strftime("%Y-%m-%d-%H")
        if nowdt.hour in hb_hours and state.get("heartbeat") != hb_key:
            outbox.put("💓 监控运行中" + ("（当前异常：%s）" % last_reason if fail_alerted else "，一切正常"))
            state["heartbeat"] = hb_key

        state["seen"] = seen
        try:
            save_state(state)
        except OSError as e:
            log.warning("保存 state.json 失败：%s", e)

        time.sleep(max(1.0, cfg["interval_seconds"] - (time.time() - started)))


def main():
    p = argparse.ArgumentParser(description="DUD 抽查提醒（Mac 端）")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("windows", help="列出窗口")
    sub.add_parser("debug", help="截一次图并打印 OCR 结果")
    sub.add_parser("test-push", help="发一条测试推送")
    r = sub.add_parser("run", help="常驻监控")
    r.add_argument("--alert-existing", action="store_true",
                   help="第一次启动时，列表里已经有的抽查也推送（默认只记下来不推）")
    args = p.parse_args()
    if not args.cmd:
        p.print_help()
        return
    if sys.platform != "darwin":
        sys.exit("这个脚本只能在 macOS 上运行")
    setup_logging(args.cmd == "run")
    cfg = load_config()
    {"windows": cmd_windows, "debug": cmd_debug, "test-push": cmd_test_push, "run": cmd_run}[args.cmd](cfg, args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止")
