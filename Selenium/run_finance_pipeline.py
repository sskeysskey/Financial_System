#!/usr/bin/env python3
import os
import sys
import json
import time
import fcntl
import argparse
import subprocess
from datetime import date

FIN = "/Users/yanzhang/Coding/Financial_System"
FILTER_PY   = f"{FIN}/JavaScript/Screener/Filter.py"
COMPARE_PY  = f"{FIN}/JavaScript/TopETFs/Compare_Insert.py"
EARNINGS_PY = f"{FIN}/Selenium/YF_Earnings_Combined.py"
DUP_PY      = f"{FIN}/Query/Check_Earning_dup.py"
INSERT_PY   = f"{FIN}/Operations/Insert_Earning_auto.py"
ANALYSE_CMP_PY = f"{FIN}/Query/Analyse_Compare.py"
RUN_ANALYSE_SH = f"{FIN}/Selenium/run_analyse.sh"
BACKUP_PY   = f"{FIN}/Operations/Backup_Syncing.py"
SYNC_SH     = "/Users/yanzhang/Coding/sh/sync_to_server.sh"
FIRSTRADE_PY = f"{FIN}/Modules/Firstrade_auto.py"
# 与原 Firstrade_auto_pipeline.sh 保持同一个解释器，避免 bridge_server.py 依赖缺失
FIRSTRADE_PYTHON = "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"

SCREENER_LOG = "/Users/yanzhang/Coding/News/screener_sectors.txt"
STATE_FILE   = f"{FIN}/Selenium/pipeline_state.json"
LOCK_FILE    = f"{FIN}/Selenium/.pipeline.lock"

NO_CHANGE_MSG = "Sectors_All文件没有需要更新的内容"
COMPARE_RC_SYNCED = 0
COMPARE_RC_NEW_ETF = 2

STAGES = [
    "filter",           # 1. 筛选器
    "compare",          # 2. Compare_Insert
    "earnings",         # 3. YF 财报抓取
    "dup",              # 4. 财报重复检查
    "insert",           # 5. Insert_Earning_auto --headless
    "analyse_compare",  # 6. Analyse_Compare
    "analyse_sh",       # 7. run_analyse.sh
    "firstrade",        # 8. Firstrade 自动化（原 Firstrade_auto.py）
    "backup",           # 9. Backup_Syncing
    "sync",             # 10. 同步 LocalServer 到云服务器并重启服务
]
SKIP_STAGES = {"sync"}  # 暂时屏蔽的步骤；要恢复时改成 set() 即可
# SKIP_STAGES = set()
PYTHON = sys.executable  # 用当前解释器运行所有 Python 子程序


# ================= 进度记录 =================
def today_str():
    return date.today().isoformat()

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    if state.get("date") != today_str():  # 不是今天的记录，视为新的一天
        state = {"date": today_str(), "done": []}
    return state

def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)  # 原子写入，避免中途崩溃损坏文件

def mark_done(state, stage):
    if stage not in state["done"]:
        state["done"].append(stage)
        save_state(state)


# ================= 通用工具 =================
def activate_terminal_app():
    """流水线结束后把 Terminal 拉回前台，并尽量选中运行时所在的标签页"""
    if sys.platform != "darwin":
        return

    # 找到当前进程所在的终端 tty（在 Terminal 里直接运行时可用）
    tty = ""
    for stream in (sys.stdout, sys.stdin, sys.stderr):
        try:
            if stream.isatty():
                tty = os.ttyname(stream.fileno())
                break
        except Exception:
            pass

    if tty:
        script = f'''
tell application "Terminal"
    activate
    repeat with w in windows
        repeat with t in tabs of w
            if tty of t is "{tty}" then
                set selected tab of w to t
                set index of w to 1
                return
            end if
        end repeat
    end repeat
end tell
'''
    else:
        # 无 tty（如快捷键、launchd 触发）时只激活 Terminal 应用
        script = 'tell application "Terminal" to activate'

    try:
        subprocess.run(["osascript", "-e", script],
                       check=False, capture_output=True, timeout=5)
    except Exception as e:
        print(f"激活终端失败: {e}")

def py(script, *args):
    """拼出用当前解释器运行 Python 脚本的命令"""
    return [PYTHON, script, *args]

def run(cmd, label):
    """运行子命令并返回退出码（阻塞，直到子进程彻底结束）"""
    env = {**os.environ, "PIPELINE_AUTO": "1"}
    print(f"\n========== [{time.strftime('%H:%M:%S')}] 运行 {label} ==========", flush=True)
    rc = subprocess.run(cmd, env=env).returncode
    print(f"========== {label} 退出码: {rc} ==========", flush=True)
    return rc

def read_filter_result(since_ts):
    """
    返回 True：有新增 symbol；False：无新增；None：结果无效（文件缺失/旧文件/格式错误）
    """
    if not os.path.exists(SCREENER_LOG):
        print("未找到 screener_sectors.txt")
        return None
    if os.path.getmtime(SCREENER_LOG) < since_ts:
        print("screener_sectors.txt 不是本次运行生成的（旧文件）")
        return None

    with open(SCREENER_LOG, "r", encoding="utf-8") as f:
        text = f.read()

    marker = "--- 新增的 Symbols ---"
    if marker not in text:
        print("日志中没有'新增的 Symbols'段")
        return None

    section = text.split(marker, 1)[1].strip("\n").split("\n\n", 1)[0]
    items = [ln.strip()[2:] for ln in section.splitlines() if ln.strip().startswith("- ")]
    if not items:
        return None
    print(f"新增的 Symbols 段内容: {items}")
    return items != [NO_CHANGE_MSG]


# ================= 各步骤 =================
# 返回 True 表示继续下一步，False 表示暂停/出错，停止流水线

def stage_filter(state):
    start_ts = time.time()
    rc = run(py(FILTER_PY), "Filter.py")
    if rc != 0:
        print("❌ Filter 异常退出，流程停止")
        return False
    has_new = read_filter_result(start_ts)
    if has_new is None:
        print("❌ Filter 结果无效，流程停止")
        return False
    # Filter 本身已经跑完并写好了数据，无论是否有新 symbol 都记为完成
    mark_done(state, "filter")
    if has_new:
        print("⏸ Filter 发现新 symbol，请手动处理。处理完后重新运行本脚本，将从 compare 继续")
        return False
    return True

def stage_compare(state):
    rc = run(py(COMPARE_PY), "Compare_Insert.py")
    if rc == COMPARE_RC_SYNCED:
        mark_done(state, "compare")
        return True
    if rc == COMPARE_RC_NEW_ETF:
        mark_done(state, "compare")  # 文件已写入 ETFs_new.txt，本步已完成
        print("⏸ Compare_Insert 发现新 ETF，请手动处理。处理完后重新运行本脚本，将从 earnings 继续")
        return False
    print(f"❌ Compare_Insert 出错（退出码 {rc}），流程停止，下次运行会重跑本步")
    return False

def stage_earnings(state):
    rc = run(py(EARNINGS_PY), "YF_Earnings_Combined.py")
    if rc == 0:
        mark_done(state, "earnings")
    else:
        print("⚠️ YF_Earnings_Combined 退出码非 0，本步不记为完成，下次会重跑")
    return True  # 保持原行为：earnings 失败也继续后面的步骤

def stage_dup(state):
    rc = run(py(DUP_PY), "Check_Earning_dup.py")
    if rc == 0:
        mark_done(state, "dup")
    return True  # 保持原行为

def stage_cmd(state, stage, cmd, label):
    """
    新增步骤的通用执行器：失败即停止（与原来手动用 && 串联的行为一致）。
    失败时不记为完成，下次运行会从本步重跑。
    """
    rc = run(cmd, label)
    if rc != 0:
        print(f"❌ {label} 失败（退出码 {rc}），流程停止，修复后重新运行将从本步继续")
        return False
    mark_done(state, stage)
    return True

_terminal_activated = False  # 标记本次运行是否已经激活过终端

def stage_firstrade(state):
    global _terminal_activated
    ok = stage_cmd(state, "firstrade", [FIRSTRADE_PYTHON, FIRSTRADE_PY], "Firstrade_auto.py")
    time.sleep(1)  # 等待 Firstrade 相关进程（如 Chrome）释放焦点
    activate_terminal_app()
    _terminal_activated = True
    return ok

STAGE_FUNCS = {
    "filter":   stage_filter,
    "compare":  stage_compare,
    "earnings": stage_earnings,
    "dup":      stage_dup,
    "insert": lambda st: stage_cmd(
        st, "insert", py(INSERT_PY, "--headless"), "Insert_Earning_auto.py --headless"),
    "analyse_compare": lambda st: stage_cmd(
        st, "analyse_compare", py(ANALYSE_CMP_PY), "Analyse_Compare.py"),
    "analyse_sh": lambda st: stage_cmd(
        st, "analyse_sh", ["/bin/bash", RUN_ANALYSE_SH], "run_analyse.sh"),
    "firstrade": stage_firstrade,          # 改成这一行
    "backup": lambda st: stage_cmd(
        st, "backup", py(BACKUP_PY), "Backup_Syncing.py"),
    "sync": lambda st: stage_cmd(
        st, "sync", ["/bin/bash", SYNC_SH], "sync_to_server.sh"),
}


# ================= 主流程 =================
def parse_args():
    parser = argparse.ArgumentParser(description="金融数据流水线（支持断点续跑）")
    parser.add_argument("--start", choices=STAGES,
                        help="手动指定从哪一步开始，之前的步骤会被标记为已完成")
    parser.add_argument("--reset", action="store_true",
                        help="清空今天的进度，从头开始")
    return parser.parse_args()

def acquire_lock():
    """防止连按快捷键导致两条流水线同时运行；返回的文件对象需保持存活"""
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("⚠️ 已有流水线在运行中，本次触发忽略")
        sys.exit(1)
    return lock

def _main(args):
    state = load_state()

    if args.reset:
        state = {"date": today_str(), "done": []}
        save_state(state)
        print("已清空今天的进度")

    if args.start:
        for s in STAGES[:STAGES.index(args.start)]:
            if s not in state["done"]:
                state["done"].append(s)
        save_state(state)
        print(f"从 {args.start} 开始，之前的步骤已标记为完成")

    print(f"当前进度（{today_str()}）: {state['done'] or '无'}")

    for stage in STAGES:
        if stage in SKIP_STAGES:
            print(f"🚫 {stage} 已被屏蔽，跳过")
            continue
        if stage in state["done"]:
            print(f"⏭ {stage} 今天已完成，跳过")
            continue
        if not STAGE_FUNCS[stage](state):
            return  # 暂停或出错：停止整条流水线，下次从断点继续

    print("\n🎉 全部流程结束")

def main():
    args = parse_args()
    _lock = acquire_lock()   # 锁必须在最外层获取，保持原有行为
    try:
        _main(args)
    finally:
        if not _terminal_activated:   # firstrade 已激活过则不再重复
            time.sleep(1)
            activate_terminal_app()


if __name__ == "__main__":
    main()