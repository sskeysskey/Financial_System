#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Firstrade 全自动（Ctrl+3）：
  拉起 bridge → 建任务 → 把 Chrome 导航到 Firstrade → 监控进度
  遇到图形验证 / 短信邮件验证 → macOS 通知 + Chrome 置前，等你手动完成后自动继续
用法：python3 Firstrade_auto.py [--force]     (--force：无视进行中的旧任务，强制重来)
退出码：0 成功｜1 流程失败｜2 环境问题｜3 插件未接管｜4 被新任务取代｜5 监控超时
"""
import os
import sys
import json
import time
import tempfile
import subprocess
import urllib.request
import urllib.error

BRIDGE = "http://127.0.0.1:18888"
BRIDGE_PY = os.path.expanduser("~/Coding/Financial_System/Modules/bridge_server.py")
BRIDGE_LOG = os.path.join(tempfile.gettempdir(), "ft_bridge.log")
START_URL = "https://invest.firstrade.com/app/positions?tab=positions&category=assets"
CLAIM_TIMEOUT = 90            # 插件多久没接管就判失败(秒)
TOTAL_TIMEOUT = 45 * 60       # 监控总时长上限
RENOTIFY_SEC = 120            # 一直卡在人工验证时，每隔多久再提醒一次

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机请求不走系统代理


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def api(method, path, body=None, timeout=6):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BRIDGE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return None
    except Exception:
        return None


def osa(script, timeout=15):
    try:
        return subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def notify(msg, sound=True):
    esc = str(msg).replace("\\", "\\\\").replace('"', '\\"')
    osa(f'display notification "{esc}" with title "Firstrade 自动化"' + (' sound name "Glass"' if sound else ""))


def activate_chrome():
    osa('tell application "Google Chrome" to activate')


def ensure_bridge():
    p = api("GET", "/ping", timeout=2)
    if p is None:
        log("桥接服务未运行，正在启动 bridge_server.py …")
        if not os.path.exists(BRIDGE_PY):
            log(f"❌ 找不到 {BRIDGE_PY}")
            sys.exit(2)
        logf = open(BRIDGE_LOG, "ab")
        subprocess.Popen([os.environ.get("FT_PYTHON") or sys.executable, BRIDGE_PY],
                         stdout=logf, stderr=logf, start_new_session=True)
        for _ in range(30):
            time.sleep(0.5)
            p = api("GET", "/ping", timeout=2)
            if p is not None:
                break
    if p is None:
        log(f"❌ 桥接服务启动失败，请看日志：{BRIDGE_LOG}")
        sys.exit(2)
    if not p.get("auto_api"):
        log("❌ 正在运行的 bridge_server.py 是旧版本（没有 /auto_* 接口）。")
        log("   请关掉旧的 bridge_server.py 进程，再重新按 Ctrl+3（脚本会自动拉起新版）。")
        sys.exit(2)


_OPEN_SCRIPT = '''
on run argv
	set targetURL to item 1 of argv
	tell application "Google Chrome"
		activate
		if (count of windows) is 0 then
			make new window
			set URL of active tab of window 1 to targetURL
			return "opened_new_window"
		end if
		repeat with w in windows
			set i to 1
			repeat with t in tabs of w
				if (URL of t) contains "invest.firstrade.com" then
					set URL of t to targetURL
					set active tab index of w to i
					set index of w to 1
					return "navigated_existing_tab"
				end if
				set i to i + 1
			end repeat
		end repeat
		tell window 1 to make new tab with properties {URL:targetURL}
		return "opened_new_tab"
	end tell
end run
'''


def open_chrome():
    running = subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True).returncode == 0
    if not running:
        subprocess.run(["open", "-a", "Google Chrome", START_URL])
        return "launched_chrome"
    path = os.path.join(tempfile.gettempdir(), "ft_auto_open_tab.applescript")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_OPEN_SCRIPT)
    r = subprocess.run(["osascript", path, START_URL], capture_output=True, text=True, timeout=25)
    if r.returncode != 0:
        log("⚠ AppleScript 控制 Chrome 失败：" + (r.stderr or "").strip()[:200])
        log("   请到 系统设置 → 隐私与安全性 → 自动化，允许 终端/你的快捷键应用 控制 Google Chrome")
        subprocess.run(["open", "-a", "Google Chrome", START_URL])
        return "fallback_open"
    return (r.stdout or "").strip() or "ok"


def monitor(job_id):
    t0 = time.time()
    last_key = None
    shown_steps = 0
    manual_since = 0.0
    last_notify = 0.0
    bridge_fail = 0

    while True:
        time.sleep(1)
        j = api("GET", "/auto_status", timeout=4)
        if j is None:
            bridge_fail += 1
            if bridge_fail >= 15:
                log("❌ 与桥接服务失联")
                return 2
            continue
        bridge_fail = 0
        if j.get("id") != job_id:
            log("ℹ 任务已被新的任务取代，退出监控")
            return 4

        state = j.get("state", "")
        detail = j.get("detail", "") or ""
        steps = j.get("steps") or []

        if state == "pending" and time.time() - t0 > CLAIM_TIMEOUT:
            msg = "插件 90 秒内没有接管任务"
            log(f"❌ {msg}。请检查：① 插件已在 chrome://extensions 重新加载 ② Chrome 里确实打开了 Firstrade 页面 ③ 插件版本含 ft_auto.js")
            api("POST", "/auto_state", {"id": job_id, "state": "failed", "detail": msg})
            notify(msg + "，请查看终端")
            return 3

        key = (state, detail.split("｜")[0] if state == "running" else detail)
        if key != last_key:
            last_key = key
            icon = {"pending": "⏳", "login": "🔐", "need_manual": "✋", "running": "⚙️",
                    "done": "✅", "failed": "❌"}.get(state, "•")
            log(f"{icon} [{state}] {detail}")

        while shown_steps < len(steps):
            print("      " + steps[shown_steps], flush=True)
            shown_steps += 1

        if state == "need_manual":
            now = time.time()
            if not manual_since:
                manual_since = now
            if now - last_notify >= RENOTIFY_SEC or last_notify == 0:
                last_notify = now
                notify("需要手动处理：" + (detail[:60] or "验证"))
                activate_chrome()
        elif manual_since:
            manual_since = 0.0
            last_notify = 0.0
            log("▶ 手动步骤已完成，自动化继续")

        if state == "done":
            notify("一键全流程已完成 ✅", sound=True)
            log("🎉 全部完成")
            return 0
        if state == "failed":
            notify("自动流程失败：" + detail[:60])
            log("💥 失败：" + detail)
            return 1
        if time.time() - t0 > TOTAL_TIMEOUT:
            log("⌛ 监控超时（浏览器端任务可能仍在继续）")
            return 5


def main():
    force = "--force" in sys.argv
    ensure_bridge()
    r = api("POST", "/auto_run", {"force": force})
    if not r or "job" not in r:
        log("❌ 创建任务失败：" + json.dumps(r, ensure_ascii=False))
        return 2
    job = r["job"]
    if r.get("status") == "busy":
        log(f"ℹ 已有自动任务在运行（{job.get('state')}），只监控，不重复启动。需要重来请加 --force")
    else:
        log(f"任务 {job['id']} 已创建，正在打开 Chrome → Firstrade …")
        log("Chrome：" + open_chrome())
    try:
        return monitor(job["id"])
    except KeyboardInterrupt:
        log("监控已退出（浏览器端任务仍在继续）")
        return 0


if __name__ == "__main__":
    sys.exit(main())